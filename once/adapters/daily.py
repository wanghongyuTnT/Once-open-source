"""原宿主普通回合的有界经验观察与能力提示。"""

from datetime import timedelta
import json
from pathlib import Path

from once.adapters.daily_intent import explicit_teaching, flag_related_prompt, flag_request, memory_question
from once.bridge.flag_write import read_snapshot
from once.bridge.reuse import ReuseService
from once.domain.flags import INTENT, WORKFLOW, capability_id
from once.learning.extract import LearningService, compile_candidate
from once.procedures.service import ProcedureService
from once.procedures.workflows import WorkflowService
from once.registry.capabilities import CapabilityRegistry, capability_row, version_row
from once.registry.publication import PublicationService
from once.store.database import StoreUnavailable
from once.store.events import workspace_policy
from once.store.evidence import EvidenceStore, timestamp, utc_time
from once.store.queue import EventQueue
from once.store.scheduled import reference


WATCH_TTL = timedelta(hours=2)
MAX_AUTO_EVENTS = 1000
MAX_AUTO_EVIDENCE = 1000
RECALL_CONTEXT_BYTES = 2048


def _check_context(hint, policy, recalled):
    prefix = ("Once procedure context. Consider relevant past checks under normal host permissions. "
              "Verify this task separately. Use once:once-procedures for more. Data: ")
    compact = {"project_id": policy.project_id, "match": recalled["match"], "procedures": []}
    result = hint
    for item in recalled["procedures"]:
        compact["procedures"].append({name: item[name] for name in ("kind", "source", "steps")})
        check_hint = prefix + json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        combined = check_hint if hint is None else hint + "\n" + check_hint
        if len(combined.encode("utf-8")) > RECALL_CONTEXT_BYTES:
            break
        result = combined
    return result


def _native_turn(payload, event, key):
    turn = payload.get("turn_id")
    if (event["host"] == "codex" and type(turn) is str and 0 < len(turn) <= 256
            and turn.strip()):
        return reference(key, "once-daily-turn-v1", event["session_ref"], turn)
    return None


def _registry_digest(key, registry):
    return reference(key, "once-daily-registry-v1", registry)


def _key_ref(key, flag_key):
    return reference(key, "once-daily-key-v1", flag_key)


def _turn(connection, project_id):
    return connection.execute("SELECT * FROM daily_turns WHERE project_id = ?", (project_id,)).fetchone()


def _forget_turn(connection, project_id):
    connection.execute("DELETE FROM daily_turns WHERE project_id = ?", (project_id,))


def _scope(policy, workspace):
    return {"project_id": policy.project_id, "workspace": workspace}


def _matched_context(policy, event, request, discovery):
    packet = {"project_id": policy.project_id, "request_id": event["event_id"], "request": request,
              "state": discovery["state"], "match": discovery["match"]}
    if discovery["state"] == "needs_input":
        packet["reason"] = discovery["preview"]["reason"]
    return ("Once daily capability context. For the current request, use the installed "
            "once:once-add-boolean-flag Skill if the user's intent still matches. "
            "Use the packaged Once CLI, exact project, request ID and version; recheck discovery/plan-run. "
            "Ask only for unresolved inputs. File writes require the existing write grant, user confirmation, "
            "confirm-run and apply-run under the host's permissions. Continue normal work if inapplicable. Data: "
            + json.dumps(packet, ensure_ascii=False, separators=(",", ":")))


def _candidate_context(policy, spec):
    return ("Once daily candidate context. A previous independently checked task produced a candidate "
            "for a new boolean flag. Continue the current task; if the user wants to enable the reusable "
            "capability, use once:once-project to review, validate if needed, and explicitly activate it. "
            "Offer the review at most once and keep business write permissions separate. Candidate: "
            + json.dumps({"project_id": policy.project_id} | spec, separators=(",", ":")))


class DailyService:
    def __init__(self, store):
        self.store = store
        self.queue = EventQueue(store)
        self.procedures = ProcedureService(store)
        self.workflows = WorkflowService(store)

    def handle(self, *, context, payload, event_id, workspace, now=None):
        """投递完成后仅在已开启日常模式的请求和检查点推进本地工作。"""
        name = payload.get("hook_event_name")
        if name not in ("UserPromptSubmit", "Stop", "PostToolUse", "PostToolUseFailure"):
            return None
        current = utc_time(now)
        draft = hint = None
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = workspace_policy(connection, workspace)
                if policy != context.policy or not policy.can_collect:
                    return None
                project = policy.project_id
                enrolled = connection.execute("SELECT * FROM daily_projects WHERE project_id = ?", (project,)).fetchone()
                if enrolled is None:
                    return None
                if name in ("PostToolUse", "PostToolUseFailure"):
                    if policy.can_learn:
                        queued = connection.execute("SELECT normalized FROM pending_events WHERE project_id = ? AND event_id = ?",
                                                    (project, event_id)).fetchone()
                        event = json.loads(queued["normalized"]) if queued else connection.execute(
                            "SELECT * FROM events WHERE project_id = ? AND event_id = ?", (project, event_id)).fetchone()
                        if event is not None:
                            turn_ref = _native_turn(payload, event, context.key)
                            self.procedures.observe_in_transaction(connection, policy, context.key, event, payload,
                                turn_ref, workspace, current)
                            return self.workflows.observe(connection, policy, context.key, event, turn_ref, payload, workspace, current)
                    return None
                self.queue.drain_project_in_transaction(connection, project)
                event = connection.execute("SELECT * FROM events WHERE project_id = ? AND event_id = ?",
                                           (project, event_id)).fetchone()
                if event is None or self.queue._pending_count(connection, project):
                    _forget_turn(connection, project)
                    return None
                if not policy.can_learn:
                    return None
                if event["kind"] == "request":
                    if connection.execute("""SELECT 1 FROM events WHERE project_id = ? AND session_ref = ?
                                             AND sequence > ? LIMIT 1""",
                                          (project, event["session_ref"], event["sequence"])).fetchone():
                        return None
                    connection.execute("DELETE FROM workflow_turns WHERE project_id = ? AND session_ref = ? AND request_id != ?",
                                       (project, event["session_ref"], event["event_id"]))
                    if memory_question(payload.get("prompt")):
                        _forget_turn(connection, project)
                        return ("Once memory context. Use once:once-workflows to inspect saved workflows and explain "
                                "their source, scope, eligibility and expiration. This is a management request. "
                                "Use read-only inspection first; require the user's explicit choice for mutations.")
                    hint = self._prompt(connection, policy, context.key, event, payload, workspace, enrolled, current)
                    if hint is None and not flag_related_prompt(payload.get("prompt")):
                        hint = self.workflows.prompt(connection, policy, context.key, event,
                            _native_turn(payload, event, context.key), payload.get("prompt"), workspace, current)
                    if hint is None or hint.startswith("Once workflow context."):
                        recalled = self.procedures.recall_in_transaction(connection, policy, context.key, payload.get("prompt"), current)
                        if recalled["state"] == "matched":
                            hint = _check_context(hint, policy, recalled)
                elif event["kind"] == "checkpoint":
                    self.workflows.finish(connection, policy, context.key, event,
                        _native_turn(payload, event, context.key), payload, current)
                    self.procedures.finish_in_transaction(connection, policy, context.key, event,
                        _native_turn(payload, event, context.key), payload, current)
                    draft = self._checkpoint(connection, policy, context.key, event, payload, workspace, current)
            if draft is not None:
                PublicationService(self.store).validate(**_scope(policy, workspace),
                    capability_id=draft["capability_id"], version=draft["version"], now=current)
        except (StoreUnavailable, OSError, ValueError, TypeError, RecursionError):
            return None
        return hint

    def _recent_unfinished(self, connection, event, now):
        return connection.execute("""SELECT 1 FROM events e WHERE e.project_id = ?
            AND e.sequence < ? AND e.received_at >= ? AND e.kind != 'checkpoint'
            AND e.sequence = (SELECT max(p.sequence) FROM events p WHERE p.project_id = e.project_id
                              AND p.session_ref = e.session_ref AND p.sequence < ?) LIMIT 1""",
            (event["project_id"], event["sequence"], timestamp(now - WATCH_TTL), event["sequence"])).fetchone() is not None

    def _prompt(self, connection, policy, key, event, payload, workspace, enrolled, now):
        previous = _turn(connection, policy.project_id)
        if previous is not None and previous["request_event_id"] == event["event_id"]:
            return None
        if previous is not None:
            _forget_turn(connection, policy.project_id)
        request = flag_request(payload.get("prompt"))
        if request is None:
            if explicit_teaching(payload.get("prompt")):
                return ("Once daily teaching context. If the user's current instruction is a lasting experiment default "
                        "or correction, use once:once-learn with project " + policy.project_id
                        + " and current request event " + event["event_id"]
                        + ". Only record the explicitly confirmed rule and scope.")
            return None
        discovery = ReuseService(self.store).discover_in_transaction(
            connection, **_scope(policy, workspace), request=request, now=now)
        if discovery.get("state") in ("matched", "needs_input"):
            return _matched_context(policy, event, request, discovery)

        try:
            before = read_snapshot(Path(policy.scope)).document
        except ValueError:
            return None
        if request["key"] in before["flags"]:
            return None
        if previous is None and not self._recent_unfinished(connection, event, now):
            connection.execute("""INSERT INTO daily_turns VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (policy.project_id, event["session_ref"], event["event_id"], _native_turn(payload, event, key),
                 policy.consent_version, _key_ref(key, request["key"]), request["key"].split(".", 1)[0],
                 request.get("default"), _registry_digest(key, before), timestamp(now)))

        cap = capability_row(connection, policy.project_id, capability_id(policy.project_id))
        if cap is None or cap["state"] != "draft":
            return None
        latest = connection.execute("SELECT max(version) FROM versions WHERE project_id = ? AND capability_id = ?",
                                    (policy.project_id, cap["capability_id"])).fetchone()[0]
        candidate = version_row(connection, policy.project_id, cap["capability_id"], latest) if latest else None
        if candidate is None or candidate["status"] not in ("draft", "validated") or latest <= enrolled["offered_version"]:
            return None
        connection.execute("UPDATE daily_projects SET offered_version = ? WHERE project_id = ?",
                           (latest, policy.project_id))
        spec = {"capability_id": cap["capability_id"], "version": latest, "state": candidate["status"],
                "manifest_digest": candidate["manifest_digest"], "revision": cap["revision"]}
        return _candidate_context(policy, spec)

    def _checkpoint(self, connection, policy, key, event, payload, workspace, now):
        project = policy.project_id
        watch = _turn(connection, project)
        if watch is None or watch["session_ref"] != event["session_ref"]:
            return None
        _forget_turn(connection, project)
        if (watch["consent_version"] != policy.consent_version or watch["turn_ref"] != _native_turn(payload, event, key)
                or watch["started_at"] < timestamp(now - WATCH_TTL) or payload.get("stop_hook_active") is True):
            return None
        start = connection.execute("SELECT sequence FROM events WHERE project_id = ? AND event_id = ?",
                                   (project, watch["request_event_id"])).fetchone()
        if start is None or start["sequence"] >= event["sequence"]:
            return None
        intervening = list(connection.execute("""SELECT session_ref, kind, tool FROM events
                        WHERE project_id = ? AND sequence > ? AND sequence < ? ORDER BY sequence""",
                        (project, start["sequence"], event["sequence"])))
        if (any(row["kind"] == "request" or row["session_ref"] != watch["session_ref"] for row in intervening)
                or not any(row["kind"] == "tool_finished" and row["tool"] in ("shell", "patch") for row in intervening)):
            return None
        if (connection.execute("SELECT 1 FROM capture_gaps WHERE project_id = ? AND session_ref = ? LIMIT 1",
                               (project, watch["session_ref"])).fetchone()
                or self.queue.unattributed_losses(project, key_ref=policy.key_ref)):
            return None
        try:
            after = read_snapshot(Path(policy.scope)).document
        except ValueError:
            return None
        added = next((name for name in after["flags"] if _key_ref(key, name) == watch["requested_key_ref"]), None)
        if added is None or added.split(".", 1)[0] != watch["module"]:
            return None
        value = after["flags"][added]
        if watch["declared_default"] is not None and value != bool(watch["declared_default"]):
            return None
        baseline = {"layout": after["layout"], "flags": {name: item for name, item in after["flags"].items() if name != added}}
        if _registry_digest(key, baseline) != watch["baseline_digest"]:
            return None

        evidence = EvidenceStore(self.store)
        common = {"project_id": project, "consent_version": policy.consent_version, "now": now}
        records = [
            evidence.record_in_transaction(connection, **common, event_id=watch["request_event_id"], kind="goal_summary",
                    provenance="user", value={"intent": INTENT, "task": watch["request_event_id"]}),
            evidence.record_in_transaction(connection, **common, event_id=event["event_id"], kind="structural_change",
                    provenance="project_check", value={"operation": "add", "resource": "registry", "count": 1,
                    "module": watch["module"], "value_type": "boolean", "observed_value": value}),
            evidence.record_in_transaction(connection, **common, event_id=event["event_id"], kind="check_result",
                    provenance="project_check", value={"outcome": "passed", "checks": 3, "independent": True}),
        ]
        if any("error" in result for result in records):
            return None
        if capability_row(connection, project, capability_id(project)) is not None:
            return None
        return self._freeze_first(connection, policy, watch, workspace, records, now)

    def _freeze_first(self, connection, policy, watch, workspace, records, now):
        for table, limit in (("events", MAX_AUTO_EVENTS), ("evidence", MAX_AUTO_EVIDENCE)):
            count = connection.execute(f"SELECT count(*) FROM {table} WHERE project_id = ?", (policy.project_id,)).fetchone()[0]
            if count > limit:
                return None
        packet = LearningService(self.store).snapshot_in_transaction(connection, **_scope(policy, workspace),
                        task_id=watch["request_event_id"], now=now)
        if packet.get("state") != "ready":
            return None
        proof = dict(zip(("goal_ref", "change_ref", "check_ref"), (result["evidence_id"] for result in records)))
        candidate = compile_candidate(packet, {"request_id": packet["request_id"], "workflow": WORKFLOW,
                                              "proof": proof, "defaults": []})
        if candidate.get("state") != "candidate":
            return None
        return CapabilityRegistry(self.store)._freeze(connection, candidate["candidate"], now=now)

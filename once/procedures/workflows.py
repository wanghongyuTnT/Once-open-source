"""Host-summarized, evidence-bound development workflows; advisory only."""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import unicodedata

from once.domain.events import valid_reference
from once.procedures.commands import BY_CODE
from once.procedures.matching import compound_topic_match, explicit_paths, path_rank, topic_rank, topic_text
from once.procedures import reuse
from once.procedures.service import _fingerprint, tool_workdir
from once.store.database import StoreUnavailable
from once.store.events import workspace_policy
from once.store.evidence import timestamp, utc_time
from once.store.queue import EventQueue
from once.store.scheduled import reference


TURN_TTL = timedelta(hours=2)
MEMORY_TTL = timedelta(days=30)
MAX_TURNS = 16
MAX_OBSERVATIONS = 128
MAX_WORKFLOWS = 64
WORKFLOW_CONTEXT_BYTES = 1536
SUCCESS = ("host_success", "reported_success")
ACTIONS = {"inspect": ("shell", "read"), "edit": ("shell", "patch"),
           "verify": ("shell",)}
RESOURCES = ("source", "tests", "configuration", "documentation", "dependencies", "project")
PRECONDITIONS = ("existing_tests", "review_current_changes", "confirm_requirements",
                 "preserve_public_interfaces", "check_dependency_versions", "review_configuration")
_INTENTS = (
    ("bugfix", r"\b(?:fix|repair|debug|resolve|correct|diagnose|broken|fails|failing)\b|修复|排查|纠正|解决|不生效|异常|报错|失败"),
    ("refactor", r"\b(?:refactor|restructure|simplify|optimize|optimise)\b|重构|整理代码|简化|优化"),
    ("feature", r"\b(?:add|implement|create|extend|support|introduce)\b|新增|实现|添加|增加|扩展|支持"),
    ("change", r"\b(?:update|modify|change|migrate|upgrade|adjust|rename)\b|修改|改成|调整|更新|迁移|升级|重命名"),
)
_NEGATIVE = re.compile(
    r"\b(?:do not|don't|don’t|never|skip|without|another project|another repo(?:sitory)?)\b"
    r"|不要|禁止|别(?:执行|修复|改|重构|新增)|不用|无需|其他(?:项目|仓库)|另一个(?:项目|仓库)"
)
_INFORMATIONAL = re.compile(
    r"^(?:(?:please|could you|can you)\s+)*(?:explain|describe|show me how|tell me how|how (?:do|can|to)|what (?:is|would))\b"
    r"|^(?:请|帮我|请帮我)?(?:解释|说明|讲解|介绍|如何|怎么|为什么)"
)
_CORRECTION = re.compile(r"\b(?:correct|revise|update) (?:the )?(?:remembered|saved) workflow\b"
                         r"|(?:纠正|修正)(?:已?记住的?|已有|已?保存的?)?(?:经验|流程)")
_TOPIC = re.compile(r"[a-z][a-z0-9-]{1,23}|[\u3400-\u9fff]{2,12}")
_GENERIC = {"fix", "code", "task", "project", "test", "tests", "feature", "change", "update", "source",
            "修复", "代码", "项目", "测试", "修改", "开发", "功能"}
_SENSITIVE = re.compile(r"secret|token|password|credential|private[-_]?key|api[-_]?key|github[-_]?pat", re.I)
_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")


def classify(query):
    if type(query) is not str or not 0 < len(query) <= 2048:
        return None, False, ""
    normalized = unicodedata.normalize("NFKC", query).casefold()
    if _NEGATIVE.search(normalized):
        return None, False, ""
    correction = bool(_CORRECTION.search(normalized))
    if not correction and _INFORMATIONAL.search(normalized.strip()):
        return None, False, ""
    for intent, pattern in _INTENTS:
        if re.search(pattern, normalized):
            return intent, correction, normalized
    return None, correction, normalized


def _workflow_hint(packet, matches):
    if packet["correction"]:
        prefix = ("Once workflow context. Use once:once-workflows to correct the saved workflow after the requested "
                  "edit and a fresh successful check. Submit the replacement with the existing ID and revision. Data: ")
    else:
        prefix = ("Once workflow context. Use once:once-workflows before editing with a match or to learn after a "
                  "successful check. Follow user authorization and host permissions. Data: ")
    packet["workflows"] = []
    if matches:
        item = matches[0]
        compact = {name: item[name] for name in ("workflow_id", "revision", "topics", "preconditions")}
        compact["steps"] = [{name: value for name, value in step.items() if name not in ("event_id", "check_fingerprint")}
                            for step in item["steps"]]
        packet["workflows"].append(compact)
    if "reuse_ticket" in packet:
        prepared_prefix = ("Once workflow context. Use once:once-workflows. A plan is ready. After checking scope, approval "
                           "and each precondition, use workflow-reuse confirm with reuse_ticket before editing. Data: ")
        hint = prepared_prefix + json.dumps(packet, ensure_ascii=False, separators=(",", ":"))
        if len(hint.encode("utf-8")) <= WORKFLOW_CONTEXT_BYTES:
            return hint
        del packet["reuse_ticket"]
    hint = prefix + json.dumps(packet, ensure_ascii=False, separators=(",", ":"))
    if len(hint.encode("utf-8")) <= WORKFLOW_CONTEXT_BYTES:
        return hint
    # Keep the proposal whole in the CLI when the native context cannot fit it.
    if matches:
        packet["workflows"] = []
        packet["workflow_ref"] = {name: matches[0][name] for name in ("workflow_id", "revision")}
    return prefix + json.dumps(packet, ensure_ascii=False, separators=(",", ":"))


def _safe_anchor(scope, anchor):
    if type(anchor) is not str or not 0 < len(anchor) <= 160 or _SENSITIVE.search(anchor):
        return False
    pieces = anchor.split("/")
    if any(not _SEGMENT.fullmatch(part) or part in ("node_modules", "vendor", "dist") for part in pieces):
        return False
    try:
        path = Path(scope) / anchor
        return path.resolve(strict=True) == path and path.is_file()
    except (OSError, RuntimeError, ValueError):
        return False


def _eligible_policy(connection, workspace):
    policy = workspace_policy(connection, workspace)
    if (policy is None or not policy.can_learn or Path(workspace).resolve() != Path(policy.scope)
            or connection.execute("SELECT 1 FROM daily_projects WHERE project_id = ?", (policy.project_id,)).fetchone() is None):
        return None
    return policy


def _turn(connection, project, session):
    return connection.execute("SELECT * FROM workflow_turns WHERE project_id = ? AND session_ref = ?",
                              (project, session)).fetchone()


def _event_rows(connection, watch):
    return list(connection.execute("""SELECT o.*, e.sequence, p.step_id, p.outcome, p.fingerprint, p.workdir
        FROM workflow_observations o JOIN events e ON e.project_id = o.project_id AND e.event_id = o.event_id
        LEFT JOIN procedure_observations p ON p.project_id = o.project_id AND p.event_id = o.event_id
        WHERE o.project_id = ? AND o.request_id = ? AND e.source = 'live'
        ORDER BY e.sequence""", (watch["project_id"], watch["request_id"])))


def _shape(document):
    return (document["intent"], document["topics"], document["preconditions"],
            [{name: value for name, value in step.items() if name not in ("event_id", "result", "check_fingerprint")}
             for step in document["steps"]])


def _workflow_id(key, document):
    return reference(key, "once-workflow-v1", document["intent"], document["topics"])


def _staged(connection, project):
    return connection.execute("SELECT request_id, proposal_json, started_at, consent_version FROM workflow_turns WHERE project_id = ? AND proposal_json IS NOT NULL",
                              (project,))


def _valid_topics(topics):
    return (type(topics) is list and 1 <= len(topics) <= 4
            and all(type(word) is str and _TOPIC.fullmatch(word) and word not in _GENERIC
                    and not _SENSITIVE.search(word) for word in topics)
            and len(set(topics)) == len(topics))


def _valid_conditions(conditions):
    return (type(conditions) is list and 1 <= len(conditions) <= 4
            and all(type(value) is str and value in PRECONDITIONS for value in conditions)
            and len(set(conditions)) == len(conditions))


def _portable(item):
    return {"intent": item["intent"], "topics": sorted(item["topics"]),
            "preconditions": sorted(item["preconditions"]),
            "steps": [{name: step[name] for name in ("action", "resource")} for step in item["steps"]]}


def _valid_portable(item):
    if (type(item) is not dict or set(item) != {"intent", "topics", "preconditions", "steps"}
            or item["intent"] not in tuple(intent for intent, _ in _INTENTS)
            or not _valid_topics(item["topics"]) or not _valid_conditions(item["preconditions"])):
        return False
    steps = item["steps"]
    return (type(steps) is list and 2 <= len(steps) <= 6
            and all(type(step) is dict and set(step) == {"action", "resource"}
                    and type(step["action"]) is str and step["action"] in ACTIONS
                    and step["resource"] in RESOURCES for step in steps)
            and steps[-1]["action"] == "verify" and any(step["action"] == "edit" for step in steps))


def _view(row):
    document = json.loads(row["proposal_json"])
    return {"workflow_id": row["workflow_id"], "intent": document["intent"], "topics": document["topics"],
            "preconditions": document["preconditions"], "steps": document["steps"], "source": "host_summary",
            "source_host": row["source_host"], "request_id": row["request_id"], "checkpoint_ref": row["checkpoint_ref"],
            "supersedes": row["supersedes"], "revision": row["revision"], "state": row["state"],
            "last_seen": row["last_seen"]}


def _unavailable_reason(connection, policy, row, fingerprint, now, key):
    if row["fingerprint"] != fingerprint:
        return "configuration_changed"
    if row["last_seen"] < timestamp(now - MEMORY_TTL):
        return "expired"
    item = _view(row)
    for step in item["steps"]:
        if "anchor" in step and (not _safe_anchor(policy.scope, step["anchor"])
                or workspace_policy(connection, (Path(policy.scope) / step["anchor"]).parent) != policy):
            return "anchor_unavailable"
        if "cwd" in step:
            cwd = step["cwd"]
            try:
                if (tool_workdir(connection, policy, policy.scope, {"workdir": cwd}) != cwd
                        or _fingerprint(policy, key, cwd) != step.get("check_fingerprint")):
                    return "module_configuration_changed"
            except (OSError, ValueError):
                return "module_unavailable"
    refs = [item["request_id"], item["checkpoint_ref"]] + [step["event_id"] for step in item["steps"]]
    complete = all(valid_reference(ref) and connection.execute(
        "SELECT 1 FROM events WHERE project_id = ? AND event_id = ? AND source = 'live'",
        (policy.project_id, ref)).fetchone() is not None for ref in refs)
    return None if complete else "source_missing"


def _available(connection, policy, row, fingerprint, now, key):
    return _unavailable_reason(connection, policy, row, fingerprint, now, key) is None


class WorkflowService:
    def __init__(self, store):
        self.store = store
        self.queue = EventQueue(store)

    def inspect(self, *, workspace, workflow_id, now=None):
        if not valid_reference(workflow_id):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction() as connection:
                policy = _eligible_policy(connection, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                row = connection.execute("SELECT * FROM workflows WHERE project_id = ? AND workflow_id = ?",
                                         (policy.project_id, workflow_id)).fetchone()
                if row is None:
                    return {"error": "unknown_workflow"}
                key = self.store.keys.read(policy.key_ref)
                reason = "paused" if row["state"] == "paused" else _unavailable_reason(
                    connection, policy, row, _fingerprint(policy, key), utc_time(now), key)
                return {"state": "inspected", "eligibility": reason or "available", "workflow": _view(row),
                        "expires_at": timestamp(datetime.fromisoformat(row["last_seen"]) + MEMORY_TTL)}
        except (StoreUnavailable, OSError, ValueError):
            return {"error": "unavailable"}

    def prompt(self, connection, policy, key, event, turn_ref, query, workspace, now):
        if Path(workspace).resolve() != Path(policy.scope):
            return None
        project, session = policy.project_id, event["session_ref"]
        intent, correction, _ = classify(query)
        semantic = os.environ.get("ONCE_LOCAL_SEMANTIC_RECALL", "1") == "1"
        existing = _turn(connection, project, session)
        if existing is not None and existing["request_id"] == event["event_id"]:
            # DailyService has already rejected requests followed by later events.
            # A duplicate can deliver the original prepared plan without reopening it.
            if (correction or intent != existing["intent"] or existing["consent_version"] != policy.consent_version
                    or existing["started_at"] < timestamp(now - TURN_TTL)):
                return None
            selected, workflow = reuse.selected_reuse(connection, existing)
            if workflow is None:
                return None
            recall = self.recall_in_transaction(connection, policy, key, query, now, semantic=semantic)
            if recall["state"] != "matched" or recall["workflows"][0]["workflow_id"] != selected["workflow_id"]:
                return None
            packet = {"request_id": event["event_id"], "intent": existing["intent"], "correction": False}
            plan = json.loads(selected["plan_json"]) if selected["plan_json"] else None
            if plan is not None:
                if plan["state"] != "planned":
                    return None
                if self._complete_source(connection, policy, existing):
                    packet["reuse_ticket"] = plan["ticket"]
            return _workflow_hint(packet, recall["workflows"])
        connection.execute("DELETE FROM workflow_turns WHERE project_id = ? AND (session_ref = ? OR started_at < ?)",
                           (project, session, timestamp(now - TURN_TTL)))
        if intent is None or (event["host"] == "codex" and turn_ref is None):
            return None
        count = connection.execute("SELECT count(*) FROM workflow_turns WHERE project_id = ?", (project,)).fetchone()[0]
        if count >= MAX_TURNS:
            return None
        connection.execute("""INSERT INTO workflow_turns VALUES (?,?,?,?,?,?,?,?,NULL,NULL)""",
                           (project, event["event_id"], session, turn_ref, policy.consent_version, intent,
                            int(correction), timestamp(now)))
        recall = self.recall_in_transaction(connection, policy, key, query, now, semantic=semantic)
        matches = recall["workflows"] if recall["state"] == "matched" else []
        packet = {"request_id": event["event_id"], "intent": intent, "correction": correction}
        if matches and not correction:
            choice = matches[0]
            connection.execute("INSERT INTO workflow_reuse VALUES (?,?,?,?,NULL)",
                               (project, event["event_id"], choice["workflow_id"], choice["revision"]))
            if self._complete_source(connection, policy, _turn(connection, project, session)):
                selected = {"project_id": project, "request_id": event["event_id"], "plan_json": None,
                            "workflow_id": choice["workflow_id"], "revision": choice["revision"]}
                plan = reuse.act(connection, policy, key, selected, choice, "plan", None, ())
                if plan.get("state") == "planned":
                    packet["reuse_ticket"] = plan["ticket"]
        return _workflow_hint(packet, matches)

    def observe(self, connection, policy, key, event, turn_ref, payload, workspace, now):
        watch = _turn(connection, policy.project_id, event["session_ref"])
        if watch is None:
            return
        if (watch["turn_ref"] != turn_ref or watch["consent_version"] != policy.consent_version
                or watch["started_at"] < timestamp(now - TURN_TTL)):
            return
        tool_id, tool_input = payload.get("tool_use_id"), payload.get("tool_input")
        workdir = tool_workdir(connection, policy, workspace, tool_input)
        if type(tool_id) is not str or not 0 < len(tool_id) <= 256 or workdir is None:
            connection.execute("DELETE FROM workflow_turns WHERE project_id = ? AND request_id = ?",
                               (policy.project_id, watch["request_id"]))
            return
        count = connection.execute("SELECT count(*) FROM workflow_observations WHERE project_id = ? AND request_id = ?",
                                   (policy.project_id, watch["request_id"])).fetchone()[0]
        if count >= MAX_OBSERVATIONS:
            connection.execute("DELETE FROM workflow_turns WHERE project_id = ? AND request_id = ?",
                               (policy.project_id, watch["request_id"]))
            return
        for field in ("file_path", "notebook_path"):
            if field in tool_input:
                try:
                    target = Path(tool_input[field])
                    target = target if target.is_absolute() else Path(policy.scope) / workdir / target
                    if (not target.resolve().is_relative_to(Path(policy.scope))
                            or workspace_policy(connection, target.resolve().parent) != policy):
                        raise ValueError("outside_project")
                except (TypeError, OSError, ValueError, RuntimeError):
                    connection.execute("DELETE FROM workflow_turns WHERE project_id = ? AND request_id = ?",
                                       (policy.project_id, watch["request_id"]))
                    return
        tool = event["tool"]
        if payload.get("tool_name") in ("Read", "Glob", "Grep"):
            tool = "read"
        tool_ref = reference(key, "once-workflow-tool-v1", event["session_ref"], turn_ref, tool_id)
        inserted = connection.execute("INSERT INTO workflow_observations VALUES (?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                           (policy.project_id, watch["request_id"], event["event_id"], tool_ref, tool,
                            int(payload["hook_event_name"] == "PostToolUseFailure")))
        if inserted.rowcount and tool == "shell":
            reuse.observe_check(connection, policy, key, watch, event["event_id"], _view)
            return self._learning_reminder(connection, policy, watch, event["event_id"])
        return None

    def _learning_reminder(self, connection, policy, watch, event_id):
        if watch["proposal_json"] is not None:
            return None
        project, request = policy.project_id, watch["request_id"]
        if not connection.execute("""SELECT 1 FROM procedure_observations
                WHERE project_id = ? AND event_id = ? AND outcome IN ('host_success','reported_success')""",
                                  (project, event_id)).fetchone():
            return None
        if not connection.execute("""SELECT 1 FROM workflow_observations
                WHERE project_id = ? AND request_id = ? AND tool_kind = 'patch' AND failed = 0""",
                                  (project, request)).fetchone():
            return None
        if connection.execute("SELECT 1 FROM workflow_reuse WHERE project_id = ? AND request_id = ?",
                              (project, request)).fetchone():
            return None
        self.queue.drain_project_in_transaction(connection, project)
        if self.queue._pending_count(connection, project) or not self._complete_source(connection, policy, watch):
            return None
        edited = None
        for row in _event_rows(connection, watch):
            if row["tool_kind"] == "patch" and not row["failed"]:
                edited = row["event_id"]
            if edited is not None and row["outcome"] in SUCCESS:
                if row["event_id"] != event_id:
                    return None
                packet = {
                    "request_id": request,
                    "steps": [{"action": "edit", "event_id": edited}, {"action": "verify", "event_id": event_id}],
                }
                message = ("Once recorded a completed edit and a successful project check. For reusable work, "
                           "use once:once-workflows before replying. Submit with workflow-submit after checking "
                           "the references and adding topics, file anchors and conditions. Use workflow-evidence "
                           "only if you need more evidence. Data: ")
                return message + json.dumps(packet, ensure_ascii=False, separators=(",", ":"))
        return None

    def _open(self, connection, policy, request_id, now):
        if not valid_reference(request_id):
            return None
        watch = connection.execute("SELECT * FROM workflow_turns WHERE project_id = ? AND request_id = ?",
                                   (policy.project_id, request_id)).fetchone()
        if (watch is None or watch["consent_version"] != policy.consent_version
                or watch["started_at"] < timestamp(now - TURN_TTL)):
            return None
        self.queue.drain_project_in_transaction(connection, policy.project_id)
        if self.queue._pending_count(connection, policy.project_id) or not self._complete_source(connection, policy, watch):
            return None
        return watch

    def _complete_source(self, connection, policy, watch, *, checkpoint=None):
        start = connection.execute("SELECT sequence, received_at FROM events WHERE project_id = ? AND event_id = ? AND source = 'live'",
                                   (policy.project_id, watch["request_id"])).fetchone()
        if start is None or checkpoint is not None and start["sequence"] >= checkpoint:
            return False
        # Every live tool event in this session must have a turn-bound observation.
        # Missing hooks, duplicate native delivery, or out-of-order events prevent publication.
        intervening = list(connection.execute("""SELECT event_id, kind, sequence FROM events WHERE project_id = ?
                      AND session_ref = ? AND sequence > ? ORDER BY sequence LIMIT ?""",
                      (policy.project_id, watch["session_ref"], start["sequence"], MAX_OBSERVATIONS + 2)))
        if checkpoint is not None:
            if not intervening or intervening[-1]["sequence"] != checkpoint or intervening[-1]["kind"] != "checkpoint":
                return False
            intervening.pop()
        rows = _event_rows(connection, watch)
        return (all(row["kind"] == "tool_finished" for row in intervening)
                and [row["event_id"] for row in intervening] == [row["event_id"] for row in rows]
                and not connection.execute("SELECT 1 FROM capture_gaps WHERE project_id = ? AND session_ref = ?",
                                           (policy.project_id, watch["session_ref"])).fetchone()
                and not self.queue.capture_loss(policy.project_id, key_ref=policy.key_ref).blocks(start["received_at"]))

    def reuse(self, *, workspace, request_id, action, body=None, now=None):
        if action not in ("plan", "confirm", "verify", "cancel", "status"):
            return {"error": "invalid_context"}
        current = utc_time(now)
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = _eligible_policy(connection, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                watch = self._open(connection, policy, request_id, current)
                if watch is None:
                    return {"error": "unavailable_request"}
                selected, workflow = reuse.selected_reuse(connection, watch)
                if selected is None:
                    return {"error": "no_selected_workflow"}
                key = self.store.keys.read(policy.key_ref)
                if action != "cancel" and (workflow is None or not _available(
                        connection, policy, workflow, _fingerprint(policy, key), current, key)):
                    return {"error": "stale_workflow"}
                item = _view(workflow) if workflow is not None else None
                return reuse.act(connection, policy, key, selected, item, action, body, _event_rows(connection, watch))
        except (StoreUnavailable, OSError, ValueError):
            return {"error": "unavailable"}

    def evidence(self, *, workspace, request_id, now=None):
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = _eligible_policy(connection, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                watch = self._open(connection, policy, request_id, utc_time(now))
                if watch is None:
                    return {"error": "unavailable_request"}
                rows = _event_rows(connection, watch)
                return {"state": "observed", "request_id": request_id, "intent": watch["intent"],
                        "correction": bool(watch["correction"]),
                        "observations": [{"event_id": row["event_id"], "tool": row["tool_kind"],
                                          "failed": bool(row["failed"])}
                                         | ({"check": BY_CODE[row["step_id"]][1], "result": row["outcome"],
                                             "argv": list(BY_CODE[row["step_id"]][0]), "cwd": row["workdir"]}
                                            if row["step_id"] in BY_CODE else {}) for row in rows]}
        except (StoreUnavailable, OSError, ValueError):
            return {"error": "unavailable"}

    def _normalize(self, connection, policy, key, watch, proposal):
        if type(proposal) is not dict or not {"topics", "preconditions", "steps"} <= set(proposal) <= {
                "topics", "preconditions", "steps", "replaces"}:
            raise ValueError("invalid_proposal")
        topics, conditions, steps = (proposal[name] for name in ("topics", "preconditions", "steps"))
        if not _valid_topics(topics) or not _valid_conditions(conditions) or type(steps) is not list or not 2 <= len(steps) <= 6:
            raise ValueError("invalid_proposal")
        rows = {row["event_id"]: row for row in _event_rows(connection, watch)}
        fingerprint = _fingerprint(policy, key)
        normalized, previous = [], 0
        for step in steps:
            if (type(step) is not dict or not {"action", "resource", "event_id"} <= set(step) <= {
                    "action", "resource", "event_id", "anchor"}
                    or type(step["action"]) is not str or step["action"] not in ACTIONS
                    or type(step["resource"]) is not str or step["resource"] not in RESOURCES
                    or not valid_reference(step["event_id"])):
                raise ValueError("invalid_step")
            row = rows.get(step["event_id"])
            if (row is None or row["failed"] or row["sequence"] <= previous
                    or row["tool_kind"] not in ACTIONS[step["action"]]):
                raise ValueError("unobserved_step")
            previous = row["sequence"]
            item = dict(step)
            if "anchor" in item and (not _safe_anchor(policy.scope, item["anchor"])
                    or workspace_policy(connection, (Path(policy.scope) / item["anchor"]).parent) != policy):
                raise ValueError("invalid_anchor")
            if step["action"] == "verify":
                cwd = row["workdir"]
                if (row["step_id"] not in BY_CODE or row["outcome"] not in SUCCESS or cwd is None
                        or tool_workdir(connection, policy, policy.scope, {"workdir": cwd}) != cwd
                        or row["fingerprint"] != _fingerprint(policy, key, cwd)):
                    raise ValueError("unverified_check")
                item |= {"argv": list(BY_CODE[row["step_id"]][0]), "result": row["outcome"]}
                if cwd != ".":
                    item |= {"cwd": cwd, "check_fingerprint": row["fingerprint"]}
            elif row["step_id"] in BY_CODE:
                raise ValueError("check_used_as_edit")
            normalized.append(item)
        if normalized[-1]["action"] != "verify" or not any(step["action"] == "edit" for step in normalized):
            raise ValueError("missing_edit_or_check")
        if any(row["sequence"] > previous and (row["tool_kind"] == "patch" or row["failed"]
                or row["step_id"] in BY_CODE and row["outcome"] not in SUCCESS) for row in rows.values()):
            raise ValueError("later_unverified_action")

        intent = watch["intent"]
        replacement = proposal.get("replaces")
        if replacement is not None:
            if (not watch["correction"] or type(replacement) is not dict or set(replacement) != {"workflow_id", "revision"}
                    or not valid_reference(replacement["workflow_id"]) or type(replacement["revision"]) is not int):
                raise ValueError("invalid_correction")
            old = connection.execute("SELECT * FROM workflows WHERE project_id = ? AND workflow_id = ?",
                                     (policy.project_id, replacement["workflow_id"])).fetchone()
            if old is None or old["revision"] != replacement["revision"] or old["state"] != "ready":
                raise ValueError("correction_conflict")
            previous_document = _view(old)
            intent = previous_document["intent"]
            if set(topics) != set(previous_document["topics"]):
                raise ValueError("correction_scope_changed")
        document = {"intent": intent, "topics": sorted(topics), "preconditions": conditions,
                    "steps": normalized, "replaces": replacement}
        if replacement is None:
            workflow_id = _workflow_id(key, document)
            old = connection.execute("SELECT * FROM workflows WHERE project_id = ? AND workflow_id = ?",
                                     (policy.project_id, workflow_id)).fetchone()
            if old is not None and _shape(_view(old)) != _shape(document):
                raise ValueError("correction_required")
        return document, fingerprint

    def submit(self, *, workspace, request_id, proposal, now=None):
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = _eligible_policy(connection, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                current = utc_time(now)
                watch = self._open(connection, policy, request_id, current)
                if watch is None:
                    return {"error": "unavailable_request"}
                key = self.store.keys.read(policy.key_ref)
                document, fingerprint = self._normalize(connection, policy, key, watch, proposal)
                if document["replaces"] is None:
                    candidate_id = _workflow_id(key, document)
                    occupied = {row["workflow_id"] for row in connection.execute(
                        "SELECT workflow_id FROM workflows WHERE project_id = ?", (policy.project_id,))}
                    for row in _staged(connection, policy.project_id):
                        if (row["request_id"] == request_id or row["consent_version"] != policy.consent_version
                                or row["started_at"] < timestamp(current - TURN_TTL)):
                            continue
                        staged = json.loads(row["proposal_json"])
                        if staged["replaces"] is None:
                            staged_id = _workflow_id(key, staged)
                            if staged_id == candidate_id and _shape(staged) != _shape(document):
                                return {"error": "correction_required"}
                            occupied.add(staged_id)
                    if candidate_id not in occupied and len(occupied) >= MAX_WORKFLOWS:
                        return {"error": "workflow_capacity", "limit": MAX_WORKFLOWS,
                                "next_step": "Review saved workflows; remove an unused workflow before learning another."}
                connection.execute("UPDATE workflow_turns SET proposal_json = ?, proposal_fingerprint = ? WHERE project_id = ? AND request_id = ?",
                                   (json.dumps(document, ensure_ascii=False), fingerprint, policy.project_id, request_id))
                return {"state": "staged", "request_id": request_id}
        except ValueError as exc:
            return {"error": str(exc) if str(exc) in ("invalid_proposal", "invalid_step", "unobserved_step",
                    "invalid_anchor", "unverified_check", "check_used_as_edit", "missing_edit_or_check",
                    "later_unverified_action", "invalid_correction", "correction_conflict", "correction_scope_changed", "correction_required")
                    else "invalid_context"}
        except (StoreUnavailable, OSError):
            return {"error": "unavailable"}

    def finish(self, connection, policy, key, event, turn_ref, payload, now):
        project = policy.project_id
        watch = _turn(connection, project, event["session_ref"])
        if watch is None:
            return
        try:
            if (watch["turn_ref"] != turn_ref
                    or watch["consent_version"] != policy.consent_version or watch["started_at"] < timestamp(now - TURN_TTL)
                    or payload.get("stop_hook_active") is True):
                return
            if not self._complete_source(connection, policy, watch, checkpoint=event["sequence"]):
                return
            reuse.finish_feedback(connection, policy, key, watch, _event_rows(connection, watch), now, _view,
                                  lambda row: _available(connection, policy, row, _fingerprint(policy, key), now, key))
            if watch["proposal_json"] is None:
                return
            stored = json.loads(watch["proposal_json"])
            proposed = {name: stored[name] for name in ("topics", "preconditions")}
            proposed["steps"] = [{name: step[name] for name in ("action", "resource", "event_id", "anchor") if name in step}
                                 for step in stored["steps"]]
            if stored["replaces"] is not None:
                proposed["replaces"] = stored["replaces"]
            document, fingerprint = self._normalize(connection, policy, key, watch, proposed)
            if fingerprint != watch["proposal_fingerprint"] or document != stored:
                return
            replacement = document.pop("replaces")
            workflow_id = _workflow_id(key, document)
            if replacement is not None:
                connection.execute("""UPDATE workflows SET proposal_json = ?, fingerprint = ?, source_host = ?,
                    request_id = ?, supersedes = checkpoint_ref, checkpoint_ref = ?, revision = revision + 1,
                    last_seen = ? WHERE project_id = ? AND workflow_id = ? AND revision = ? AND state = 'ready'""",
                    (json.dumps(document, ensure_ascii=False), fingerprint, event["host"], watch["request_id"],
                     event["event_id"], timestamp(now), project, replacement["workflow_id"], replacement["revision"]))
            else:
                count = connection.execute("SELECT count(*) FROM workflows WHERE project_id = ?", (project,)).fetchone()[0]
                existing = connection.execute("SELECT 1 FROM workflows WHERE project_id = ? AND workflow_id = ?",
                                              (project, workflow_id)).fetchone()
                if count < MAX_WORKFLOWS or existing is not None:
                    connection.execute("""INSERT INTO workflows VALUES (?,?,?,?,?,?,?,NULL,1,'ready',?)
                        ON CONFLICT(project_id,workflow_id) DO UPDATE SET proposal_json = excluded.proposal_json,
                        fingerprint = excluded.fingerprint, source_host = excluded.source_host,
                        request_id = excluded.request_id, checkpoint_ref = excluded.checkpoint_ref,
                        revision = workflows.revision + 1, last_seen = excluded.last_seen""", (project, workflow_id, json.dumps(document, ensure_ascii=False),
                        fingerprint, event["host"], watch["request_id"], event["event_id"], timestamp(now)))
        except (ValueError, OSError, KeyError):
            return
        finally:
            connection.execute("DELETE FROM workflow_turns WHERE project_id = ? AND request_id = ?",
                               (project, watch["request_id"]))

    def recall_in_transaction(self, connection, policy, key, query, now, *, semantic=False):
        identifier = query.strip() if isinstance(query, str) and len(query) <= 2048 else None
        exact = valid_reference(identifier)
        intent, correction, _ = classify(query)
        if not exact and intent is None:
            return {"state": "no_match", "workflows": []}
        normalized = topic_text(query) if not exact else ""
        paths = explicit_paths(query, policy.scope) if not exact else set()
        if paths is None:
            return {"state": "no_match", "workflows": []}
        candidates = []
        for row in connection.execute("""SELECT * FROM workflows WHERE project_id = ? AND state = 'ready'
                AND last_seen >= ? ORDER BY last_seen DESC, workflow_id""",
                                      (policy.project_id, timestamp(now - MEMORY_TTL))):
            item = _view(row)
            if exact:
                rank = (1, 0, 0, 0) if item["workflow_id"] == identifier else (0, 0, 0, 0)
            elif item["intent"] == intent or correction:
                topic = topic_rank(item["topics"], normalized, semantic=semantic and not correction)
                path = path_rank(item["steps"], paths)
                if path < 0:
                    continue
                if not any(topic):
                    edit_files = {step["anchor"] for step in item["steps"] if step["action"] == "edit" and "anchor" in step}
                    if (not semantic or correction or not paths & edit_files
                            or not compound_topic_match(item["topics"], normalized)):
                        continue
                rank = (path, *topic)
            else:
                continue
            if any(rank):
                candidates.append((rank, row, item))
        if not candidates:
            return {"state": "no_match", "workflows": []}
        fingerprint = _fingerprint(policy, key)
        candidates.sort(key=lambda candidate: candidate[0], reverse=True)
        matches, ranks = [], []
        for rank, row, item in candidates:
            if _available(connection, policy, row, fingerprint, now, key):
                matches.append(item)
                ranks.append(rank)
                if len(matches) == 3:
                    break
        state = "matched" if matches else "no_match"
        if len(ranks) > 1 and ranks[0] == ranks[1]:
            state = "ambiguous"
        return {"state": state, "workflows": matches}

    def recall(self, *, workspace, query, now=None, semantic=False):
        try:
            with self.store.database.transaction() as connection:
                policy = _eligible_policy(connection, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                return self.recall_in_transaction(connection, policy, self.store.keys.read(policy.key_ref), query,
                                                  utc_time(now), semantic=semantic)
        except (StoreUnavailable, OSError, ValueError):
            return {"error": "unavailable"}

    def feedback(self, *, workspace, now=None):
        with self.store.database.transaction() as connection:
            policy = _eligible_policy(connection, workspace)
            if policy is None:
                return {"error": "not_authorized"}
            rows = connection.execute("""SELECT workflow_id, revision, source_host, outcome, check_event_id, recorded_at
                FROM workflow_feedback WHERE project_id = ? AND recorded_at >= ?
                ORDER BY recorded_at DESC, request_id LIMIT 100""",
                                      (policy.project_id, timestamp(utc_time(now) - MEMORY_TTL)))
            return {"state": "listed", "feedback": [dict(row) for row in rows]}

    def export_workflows(self, *, workspace, now=None):
        with self.store.database.transaction() as connection:
            policy = _eligible_policy(connection, workspace)
            if policy is None:
                return {"error": "not_authorized"}
            current = utc_time(now)
            key = self.store.keys.read(policy.key_ref)
            fingerprint = _fingerprint(policy, key)
            rows = connection.execute("SELECT * FROM workflows WHERE project_id = ? AND state = 'ready' ORDER BY workflow_id",
                                      (policy.project_id,))
            drafts = {}
            for row in rows:
                if _available(connection, policy, row, fingerprint, current, key):
                    item = _portable(_view(row))
                    drafts[reference(key, "once-workflow-draft-v1", item)] = item
            return {"schema": "once-workflow-drafts-v1", "workflows": list(drafts.values())}

    def import_workflows(self, *, workspace, bundle, now=None):
        if (type(bundle) is not dict or set(bundle) != {"schema", "workflows"}
                or bundle["schema"] != "once-workflow-drafts-v1" or type(bundle["workflows"]) is not list
                or len(bundle["workflows"]) > MAX_WORKFLOWS or not all(map(_valid_portable, bundle["workflows"]))):
            return {"error": "invalid_bundle"}
        current = utc_time(now)
        with self.store.database.transaction(write=True) as connection:
            policy = _eligible_policy(connection, workspace)
            if policy is None:
                return {"error": "not_authorized"}
            project = policy.project_id
            key = self.store.keys.read(policy.key_ref)
            documents = [_portable(item) for item in bundle["workflows"]]
            drafts = {reference(key, "once-workflow-draft-v1", item): item for item in documents}
            connection.execute("DELETE FROM workflow_imports WHERE project_id = ? AND imported_at < ?",
                               (project, timestamp(current - MEMORY_TTL)))
            existing = {row["draft_id"] for row in connection.execute(
                "SELECT draft_id FROM workflow_imports WHERE project_id = ?", (project,))}
            new = drafts.keys() - existing
            if len(existing) + len(new) > MAX_WORKFLOWS:
                return {"error": "draft_limit"}
            connection.executemany("INSERT INTO workflow_imports VALUES (?,?,?,?)",
                                   [(project, draft_id, json.dumps(drafts[draft_id], ensure_ascii=False),
                                     timestamp(current)) for draft_id in sorted(new)])
            return {"state": "imported", "added": len(new), "duplicates": len(documents) - len(new)}

    def imported_workflows(self, *, workspace, now=None):
        with self.store.database.transaction() as connection:
            policy = _eligible_policy(connection, workspace)
            if policy is None:
                return {"error": "not_authorized"}
            rows = connection.execute("""SELECT draft_id, document, imported_at FROM workflow_imports
                WHERE project_id = ? AND imported_at >= ? ORDER BY draft_id""",
                                      (policy.project_id, timestamp(utc_time(now) - MEMORY_TTL)))
            return {"state": "listed", "drafts": [{"draft_id": row["draft_id"], "imported_at": row["imported_at"],
                                                  "workflow": json.loads(row["document"])} for row in rows]}

    def list(self, *, workspace):
        try:
            with self.store.database.transaction() as connection:
                policy = _eligible_policy(connection, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                return {"state": "indexed", "workflows": [_view(row) for row in connection.execute(
                    "SELECT * FROM workflows WHERE project_id = ? ORDER BY workflow_id", (policy.project_id,))]}
        except (StoreUnavailable, OSError, ValueError):
            return {"error": "unavailable"}

    def set_enabled(self, *, workspace, workflow_id, enabled, revision, now=None):
        if not valid_reference(workflow_id) or type(revision) is not int or revision < 1:
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = _eligible_policy(connection, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                row = connection.execute("SELECT * FROM workflows WHERE project_id = ? AND workflow_id = ?",
                                         (policy.project_id, workflow_id)).fetchone()
                if row is None or row["revision"] != revision:
                    return {"error": "conflict"}
                key = self.store.keys.read(policy.key_ref)
                if enabled and not _available(connection, policy, row, _fingerprint(policy, key), utc_time(now), key):
                    return {"error": "stale_workflow"}
                state = "ready" if enabled else "paused"
                connection.execute("UPDATE workflows SET state = ?, revision = revision + 1 WHERE project_id = ? AND workflow_id = ?",
                                   (state, policy.project_id, workflow_id))
                return {"state": state, "revision": revision + 1}
        except (StoreUnavailable, OSError, ValueError):
            return {"error": "unavailable"}

    def remove(self, *, workspace, workflow_id, revision):
        if not valid_reference(workflow_id) or type(revision) is not int or revision < 1:
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = _eligible_policy(connection, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                row = connection.execute("SELECT revision FROM workflows WHERE project_id = ? AND workflow_id = ?",
                                         (policy.project_id, workflow_id)).fetchone()
                if row is None or row["revision"] != revision:
                    return {"error": "conflict"}
                key = self.store.keys.read(policy.key_ref)
                connection.execute("PRAGMA secure_delete = ON")
                for watch in list(_staged(connection, policy.project_id)):
                    document = json.loads(watch["proposal_json"])
                    replaces = document["replaces"]
                    if _workflow_id(key, document) == workflow_id or (replaces and replaces["workflow_id"] == workflow_id):
                        connection.execute("UPDATE workflow_turns SET proposal_json = NULL, proposal_fingerprint = NULL WHERE project_id = ? AND request_id = ?",
                                           (policy.project_id, watch["request_id"]))
                # A later learning turn may recreate this ID at revision 1.
                # Retire feedback and selections tied to the removed revision.
                for table in ("workflow_reuse", "workflow_feedback"):
                    connection.execute(f"DELETE FROM {table} WHERE project_id = ? AND workflow_id = ?",
                                       (policy.project_id, workflow_id))
                connection.execute("DELETE FROM workflows WHERE project_id = ? AND workflow_id = ?",
                                   (policy.project_id, workflow_id))
                return {"state": "removed", "workflow_id": workflow_id}
        except (StoreUnavailable, OSError, ValueError):
            return {"error": "unavailable"}

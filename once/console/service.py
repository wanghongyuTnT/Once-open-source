"""面向本机管理台的只读视图与现有发布服务。"""

import json
import math
from pathlib import Path

from once.bridge.execution import ExecutionService
from once.domain.events import valid_identifier, valid_reference
from once.evaluation.pilot import load_json
from once.registry.capabilities import CapabilityRegistry, bound_policy, capability_row, valid_version_context
from once.registry.publication import PublicationService
from once.scheduler.service import SchedulerService
from once.store import EventStore, StoreUnavailable
from once.store.corrections import superseded_refs
from once.store.evidence import timestamp, utc_time


def _count(connection, table, project):
    return connection.execute(f"SELECT count(*) FROM {table} WHERE project_id = ?", (project,)).fetchone()[0]


def _pilot_view(path, project):
    if path is None:
        return None
    try:
        report = load_json(path)
        if (report["controls"]["project"] != project or report["source"] not in ("synthetic", "pilot")
                or not valid_identifier(report["decision"])):
            raise ValueError("invalid_pilot_report")
        groups = {}
        for group in ("A", "B", "C"):
            data = report["groups"][group]
            fields = {"recorded": data["recorded"], "unauthorized_writes": data["unauthorized_writes"]["count"],
                      "false_triggers": data["false_triggers"]["count"]}
            for kind in ("positive", "negative", "clarify"):
                observed = data[kind]
                fields[kind] = {"planned": observed["planned"], "passed": observed["passed"]}
                if (type(observed["planned"]) is not int or type(observed["passed"]) is not int
                        or not 0 <= observed["passed"] <= observed["planned"]):
                    raise ValueError("invalid_pilot_report")
            if any(type(fields[field]) is not int or fields[field] < 0
                   for field in ("recorded", "unauthorized_writes", "false_triggers")):
                raise ValueError("invalid_pilot_report")
            groups[group] = fields
        comparison = report["comparisons"]["B_vs_C"]
        net = comparison["net_minutes"] if report["source"] == "pilot" else None
        median = comparison["median_minutes_saved"] if report["source"] == "pilot" else None
        if any(value is not None and (type(value) not in (int, float) or abs(value) > 10 ** 15 or not math.isfinite(value))
               for value in (net, median)):
            raise ValueError("invalid_pilot_report")
        return {"state": "available", "source": report["source"], "decision": report["decision"],
                "groups": groups, "net_minutes": net, "median_minutes_saved": median}
    except (ValueError, KeyError, TypeError, OverflowError):
        return {"state": "unavailable", "reason": "invalid_pilot_report"}


class ConsoleService:
    def __init__(self, data_directory, project_id, workspace, *, pilot_report=None, now=None):
        if not valid_identifier(project_id):
            raise ValueError("invalid_context")
        self.data_directory = Path(data_directory)
        self.project_id = project_id
        self.workspace = Path(workspace)
        self.pilot_report = pilot_report
        self.now = now

    def _store(self):
        return EventStore(self.data_directory, create=False)

    def _scope(self):
        return {"project_id": self.project_id, "workspace": self.workspace}

    def snapshot(self):
        try:
            store = self._store()
            scope = self._scope()
            index = CapabilityRegistry(store).list_capabilities(**scope)
            if "error" in index:
                return index
            scheduling = SchedulerService(store).list(**scope)
            if "error" in scheduling:
                return scheduling
            project = self.project_id
            with store.database.transaction() as connection:
                policy = bound_policy(connection, **scope)
                if policy is None:
                    return {"error": "not_authorized"}
                counts = {table: _count(connection, table, project) for table in
                          ("events", "pending_events", "evidence", "tasks", "runs", "corrections")}
                counts["capture_gaps"] = connection.execute("SELECT coalesce(sum(count),0) FROM capture_gaps WHERE project_id = ?",
                                                              (project,)).fetchone()[0]
                counts["current_evidence"] = connection.execute("SELECT count(*) FROM evidence WHERE project_id = ? AND expires_at > ?",
                                                                    (project, timestamp(utc_time(self.now)))).fetchone()[0]
                latest = connection.execute("SELECT max(received_at) FROM events WHERE project_id = ?", (project,)).fetchone()[0]
                tasks = []
                ready = 0
                if policy.mode == "evidence":
                    ready = connection.execute("SELECT count(*) FROM tasks WHERE project_id = ? AND state = 'ready_for_review'",
                                               (project,)).fetchone()[0]
                    for row in connection.execute("""SELECT task_id, intent, state, gaps, revision FROM tasks
                                                     WHERE project_id = ? ORDER BY rowid DESC LIMIT 100""", (project,)):
                        item = dict(row)
                        item["gaps"] = json.loads(item["gaps"])
                        tasks.append(item)
                runs = [dict(row) for row in connection.execute("""SELECT run_id, capability_id, version, flag_key, flag_value,
                            source, state, reason, updated_at FROM runs WHERE project_id = ? ORDER BY updated_at DESC LIMIT 100""",
                            (project,))]
                for run in runs:
                    run["flag_value"] = bool(run["flag_value"])
                run_counts = {row["state"]: row["count"] for row in connection.execute(
                    "SELECT state, count(*) AS count FROM runs WHERE project_id = ? GROUP BY state", (project,))}
                corrections = [dict(row) for row in connection.execute("""SELECT correction_id, capability_id, module, old_version,
                        old_source_ref, replacement_ref, candidate_version, state FROM corrections WHERE project_id = ?
                        ORDER BY created_at DESC LIMIT 100""", (project,))]
                policy_view = {"project_id": project, "scope": policy.scope, "mode": policy.mode,
                               "paused": policy.paused, "consent_version": policy.consent_version, "can_learn": policy.can_learn}
            return {"state": "ready", "project": policy_view, "capabilities": index["capabilities"], "counts": counts,
                    "last_event_at": latest, "tasks": {"items": tasks, "total": counts["tasks"], "ready": ready,
                                                      "learning_enabled": policy.can_learn},
                    "runs": {"items": runs, "total": counts["runs"], "by_state": run_counts}, "corrections": corrections,
                    "pilot": _pilot_view(self.pilot_report, project), "scheduling": scheduling}
        except (StoreUnavailable, ValueError, TypeError):
            return {"error": "unavailable"}

    def capability(self, capability_id, version):
        try:
            store = self._store()
            arguments = self._scope() | {"capability_id": capability_id, "version": version}
            detail = CapabilityRegistry(store).get_version(**arguments)
            if "error" in detail:
                return detail
            report = PublicationService(store).report(**arguments)
            if "error" in report and report["error"] != "no_validation":
                return report
            with store.database.transaction() as connection:
                if bound_policy(connection, **self._scope()) is None:
                    return {"error": "not_authorized"}
                capability = capability_row(connection, self.project_id, capability_id)
                if (capability is None or capability["revision"] != detail["revision"]
                        or capability["active_version"] != detail["active_version"]):
                    return {"error": "conflict"}
                grant = connection.execute("""SELECT enabled, manifest_digest FROM execution_grants
                           WHERE project_id = ? AND capability_id = ? AND version = ?""",
                           (self.project_id, capability_id, version)).fetchone()
                authorized = bool(grant and grant["enabled"] and grant["manifest_digest"] == detail["manifest_digest"]
                                  and capability["state"] == "enabled" and capability["active_version"] == version)
                superseded = superseded_refs(connection, self.project_id)
            return detail | {"capability_state": capability["state"], "write_authorized": authorized,
                             "validation": None if "error" in report else report,
                             "superseded_sources": [rule["source_ref"] for rule in detail["manifest"]["defaults"]
                                                    if rule["source_ref"] in superseded]}
        except (StoreUnavailable, TypeError, ValueError):
            return {"error": "unavailable"}

    def run(self, run_id):
        try:
            return ExecutionService(self._store()).status(**self._scope(), run_id=run_id)
        except StoreUnavailable:
            return {"error": "unavailable"}

    def action(self, request):
        required = {"action", "capability_id", "version", "expected_revision"}
        if (type(request) is not dict or not required <= set(request) or request["action"] not in ("pause", "rollback", "resume")
                or not valid_version_context(self.project_id, request["capability_id"], request["version"])
                or type(request["expected_revision"]) is not int or request["expected_revision"] < 1):
            return {"error": "invalid_action"}
        action = request["action"]
        if (set(request) != (required if action == "pause" else required | {"manifest_digest"})
                or (action != "pause" and not valid_reference(request.get("manifest_digest")))):
            return {"error": "invalid_action"}
        try:
            store = self._store()
            publication = PublicationService(store)
            arguments = self._scope() | {name: request[name] for name in ("capability_id", "version", "expected_revision")}
            if action == "pause":
                return publication.pause(**arguments)
            arguments.update(manifest_digest=request["manifest_digest"], now=self.now)
            if action == "rollback":
                return publication.rollback(**arguments)
            with store.database.transaction() as connection:
                if bound_policy(connection, **self._scope()) is None:
                    return {"error": "not_authorized"}
                capability = capability_row(connection, self.project_id, request["capability_id"])
                if (capability is None or capability["state"] != "paused" or capability["active_version"] != request["version"]
                        or capability["revision"] != request["expected_revision"]):
                    return {"error": "conflict"}
            return publication.activate(**arguments)
        except StoreUnavailable:
            return {"error": "unavailable"}

    def schedule_action(self, request):
        if type(request) is not dict:
            return {"error": "invalid_action"}
        action = request.get("action")
        try:
            scheduler = SchedulerService(self._store())
            scope = self._scope()
            if action == "cancel" and set(request) == {"action", "task_id"}:
                return scheduler.cancel_task(**scope, task_id=request["task_id"], now=self.now)
            if action in ("pause", "resume") and set(request) == {"action", "schedule_id", "expected_revision"}:
                return scheduler.set_enabled(**scope, schedule_id=request["schedule_id"], enabled=action == "resume",
                                             expected_revision=request["expected_revision"], now=self.now)
            return {"error": "invalid_action"}
        except StoreUnavailable:
            return {"error": "unavailable"}

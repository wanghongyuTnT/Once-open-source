"""隔离验证、显式启用和版本绑定的只读预览。"""

from pathlib import Path

from once.domain.events import valid_reference
from once.learning.extract import LearningService, confirmed_values, excluded_events
from once.learning.tasks import TaskRepository
from once.registry.capabilities import (bound_policy, capability_row, load_bundle, load_manifest,
                                        valid_version_context, version_row)
from once.registry.flag_workflow import preview_workflow, read_registry, valid_registry
from once.store.corrections import is_superseded, superseded_refs
from once.store.database import StoreUnavailable
from once.store.evidence import authentic_evidence, read_evidence, timestamp, utc_time
from once.verification.flags import case_index, suite_digest, validate_flags


def _latest_report(connection, row):
    run = connection.execute("""SELECT * FROM validation_runs WHERE project_id = ? AND capability_id = ? AND version = ?
                               ORDER BY validation_id DESC LIMIT 1""",
                             (row["project_id"], row["capability_id"], row["version"])).fetchone()
    if run is None:
        return None, []
    cases = [dict(case) for case in connection.execute("""SELECT case_id, category, fixture_digest, outcome, reason, duration_ms
                          FROM validations WHERE validation_id = ? ORDER BY position""", (run["validation_id"],))]
    return run, cases


def _valid_report(connection, row, manifest: dict) -> bool:
    run, cases = _latest_report(connection, row)
    if (run is None or run["outcome"] != "passed" or run["manifest_digest"] != row["manifest_digest"]
            or run["suite_digest"] != suite_digest(manifest, row["manifest_digest"])):
        return False
    actual = {case["case_id"]: case["fixture_digest"] for case in cases if case["outcome"] == "passed"}
    return len(actual) == len(cases) and actual == case_index(manifest, row["manifest_digest"])


def _pause(connection, project_id: str, capability_id: str) -> None:
    connection.execute("UPDATE capabilities SET state = 'paused', revision = revision + 1 WHERE project_id = ? AND capability_id = ? AND state = 'enabled'",
                       (project_id, capability_id))
    _disable_write(connection, project_id, capability_id)


def _disable_write(connection, project_id, capability_id):
    connection.execute("""UPDATE execution_grants SET enabled = 0, revision = revision + 1
                       WHERE project_id = ? AND capability_id = ? AND enabled = 1""",
                       (project_id, capability_id))


def _publish(connection, capability, manifest):
    project, identity, version = manifest["project_id"], manifest["id"], manifest["version"]
    connection.execute("""UPDATE capabilities SET active_version = ?, state = 'enabled', revision = revision + 1
                       WHERE project_id = ? AND capability_id = ?""", (version, project, identity))
    _disable_write(connection, project, identity)
    connection.executemany("""UPDATE corrections SET candidate_version = ?, state = 'applied'
                            WHERE project_id = ? AND capability_id = ? AND replacement_ref = ? AND state = 'pending'""",
                           [(version, project, identity, rule["source_ref"]) for rule in manifest["defaults"]])
    return {"state": "enabled", "version": version, "revision": capability["revision"] + 1}


def _registry_error(policy):
    try:
        if not valid_registry(read_registry(Path(policy.scope))):
            return {"error": "unsupported_layout"}
    except ValueError:
        return {"error": "invalid_registry"}
    return None


class PublicationService:
    def __init__(self, store):
        self.store = store

    def _snapshot_current(self, connection, manifest, workspace, now) -> bool:
        origin = manifest["evidence"]
        packet = LearningService(self.store).snapshot_in_transaction(connection, project_id=manifest["project_id"],
                     task_id=origin["task_id"], workspace=workspace, now=now)
        return (packet.get("state") == "ready" and packet["request_id"] == origin["request_id"]
                and packet["task"]["revision"] == origin["task_revision"]
                and packet["consent_version"] == origin["consent_version"])

    def validate(self, *, project_id: str, capability_id: str, version: int, workspace, package=None, now=None) -> dict:
        if not valid_version_context(project_id, capability_id, version):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                if bound_policy(connection, project_id, workspace, learn=True) is None:
                    return {"error": "not_authorized"}
                row = version_row(connection, project_id, capability_id, version)
                if row is None:
                    return {"error": "unknown_version"}
                manifest = load_manifest(row, current_tools=True)
                if not self._snapshot_current(connection, manifest, workspace, utc_time(now)):
                    return {"error": "stale_candidate"}
                bundle = load_bundle(row, manifest)
                manifest_digest = row["manifest_digest"]

            report = validate_flags(manifest, manifest_digest, bundle, package=package)

            with self.store.database.transaction(write=True) as connection:
                if bound_policy(connection, project_id, workspace, learn=True) is None:
                    return {"error": "not_authorized"}
                current = version_row(connection, project_id, capability_id, version)
                if (current is None or current["manifest_digest"] != manifest_digest
                        or load_manifest(current, current_tools=True) != manifest
                        or not self._snapshot_current(connection, manifest, workspace, utc_time(now))):
                    return {"error": "stale_candidate"}
                return self._record_validation(connection, current, report, utc_time(now))
        except StoreUnavailable:
            return {"error": "unavailable"}
        except (ValueError, TypeError):
            return {"error": "invalid_manifest"}

    @staticmethod
    def _record_validation(connection, row, report: dict, now) -> dict:
        project, identity, version = row["project_id"], row["capability_id"], row["version"]
        checked = timestamp(now)
        manifest = load_manifest(row, current_tools=True)
        observed = {case["case_id"]: case["fixture_digest"] for case in report["cases"]}
        coverage_complete = (len(observed) == len(report["cases"]) and observed == case_index(manifest, row["manifest_digest"])
                             and report["suite_digest"] == suite_digest(manifest, row["manifest_digest"]))
        passed = (coverage_complete and report["failed"] == 0
                  and report["passed"] == len(observed) and all(case["outcome"] == "passed" for case in report["cases"]))
        run = connection.execute("""INSERT INTO validation_runs (project_id, capability_id, version, manifest_digest,
                    suite_digest, outcome, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (project, identity, version, row["manifest_digest"], report["suite_digest"],
                     "passed" if passed else "failed", checked))
        validation_id = run.lastrowid
        connection.executemany("INSERT INTO validations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(project, identity, version, validation_id, case["case_id"], index, case["category"], case["fixture_digest"],
              case["outcome"], case["reason"], case["duration_ms"]) for index, case in enumerate(report["cases"])])
        status = "validated" if passed else "rejected"
        connection.execute("UPDATE versions SET status = ? WHERE project_id = ? AND capability_id = ? AND version = ?",
                           (status, project, identity, version))
        capability = capability_row(connection, project, identity)
        state = "paused" if not passed and capability["active_version"] == version else capability["state"]
        connection.execute("UPDATE capabilities SET state = ?, revision = revision + 1 WHERE project_id = ? AND capability_id = ?",
                           (state, project, identity))
        if state == "paused":
            _disable_write(connection, project, identity)
        return {"state": status, "version": version, "manifest_digest": row["manifest_digest"],
                "validation_id": validation_id, "revision": capability["revision"] + 1,
                "coverage_complete": coverage_complete} | report

    def report(self, *, project_id: str, capability_id: str, version: int, workspace) -> dict:
        if not valid_version_context(project_id, capability_id, version):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction() as connection:
                if bound_policy(connection, project_id, workspace) is None:
                    return {"error": "not_authorized"}
                row = version_row(connection, project_id, capability_id, version)
                if row is None:
                    return {"error": "unknown_version"}
                run, cases = _latest_report(connection, row)
                if run is None:
                    return {"error": "no_validation"}
                return {"state": "validated" if run["outcome"] == "passed" else "rejected",
                        "manifest_digest": run["manifest_digest"], "suite_digest": run["suite_digest"],
                        "validation_id": run["validation_id"], "cases": cases,
                        "passed": sum(case["outcome"] == "passed" for case in cases),
                        "failed": sum(case["outcome"] == "failed" for case in cases)}
        except StoreUnavailable:
            return {"error": "unavailable"}

    def activate(self, *, project_id: str, capability_id: str, version: int, workspace,
                 manifest_digest: str, expected_revision: int, now=None) -> dict:
        if (not valid_version_context(project_id, capability_id, version) or not valid_reference(manifest_digest)
                or type(expected_revision) is not int or expected_revision < 1):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = bound_policy(connection, project_id, workspace, learn=True)
                if policy is None:
                    return {"error": "not_authorized"}
                row = version_row(connection, project_id, capability_id, version)
                if row is None:
                    return {"error": "unknown_version"}
                if row["manifest_digest"] != manifest_digest:
                    return {"error": "version_mismatch"}
                capability = capability_row(connection, project_id, capability_id)
                already = capability["state"] == "enabled" and capability["active_version"] == version
                if not already and capability["revision"] != expected_revision:
                    return {"error": "conflict"}
                if row["status"] != "validated":
                    return {"error": "not_validated"}
                manifest = load_manifest(row, current_tools=True)
                current = utc_time(now)
                if capability["active_version"] == version:
                    if not self._sources_current(connection, policy, manifest, current) or not _valid_report(connection, row, manifest):
                        _pause(connection, project_id, capability_id)
                        return {"error": "stale_evidence"}
                    if already:
                        return {"state": "enabled", "version": version, "revision": capability["revision"]}
                elif not self._snapshot_current(connection, manifest, workspace, current):
                    return {"error": "stale_candidate"}
                if not _valid_report(connection, row, manifest):
                    return {"error": "not_validated"}
                denied = _registry_error(policy)
                if denied is not None:
                    return denied
                return _publish(connection, capability, manifest)
        except StoreUnavailable:
            return {"error": "unavailable"}
        except (ValueError, TypeError):
            return {"error": "invalid_manifest"}

    def rollback(self, *, project_id, capability_id, version, workspace, manifest_digest, expected_revision, now=None) -> dict:
        if (not valid_version_context(project_id, capability_id, version) or not valid_reference(manifest_digest)
                or type(expected_revision) is not int or expected_revision < 1):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = bound_policy(connection, project_id, workspace, learn=True)
                if policy is None:
                    return {"error": "not_authorized"}
                row = version_row(connection, project_id, capability_id, version)
                capability = capability_row(connection, project_id, capability_id)
                if row is None:
                    return {"error": "unknown_version"}
                if row["manifest_digest"] != manifest_digest:
                    return {"error": "version_mismatch"}
                if capability["revision"] != expected_revision:
                    return {"error": "conflict"}
                if capability["active_version"] is None or version >= capability["active_version"]:
                    return {"error": "not_previous_version"}
                manifest = load_manifest(row, current_tools=True)
                if row["status"] != "validated" or not _valid_report(connection, row, manifest):
                    return {"error": "not_validated"}
                superseded = superseded_refs(connection, project_id)
                if any(rule["source_ref"] in superseded for rule in manifest["defaults"]):
                    return {"error": "superseded_version"}
                if not self._sources_current(connection, policy, manifest, utc_time(now)):
                    return {"error": "stale_evidence"}
                denied = _registry_error(policy)
                if denied is not None:
                    return denied
                return _publish(connection, capability, manifest)
        except StoreUnavailable:
            return {"error": "unavailable"}
        except (ValueError, TypeError):
            return {"error": "invalid_manifest"}

    def pause(self, *, project_id, capability_id, version, workspace, expected_revision) -> dict:
        if not valid_version_context(project_id, capability_id, version) or type(expected_revision) is not int or expected_revision < 1:
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                if bound_policy(connection, project_id, workspace) is None:
                    return {"error": "not_authorized"}
                capability = capability_row(connection, project_id, capability_id)
                if capability is None or capability["active_version"] != version:
                    return {"error": "not_active_version"}
                if capability["revision"] != expected_revision:
                    return {"error": "conflict"}
                _pause(connection, project_id, capability_id)
                return {"state": "paused", "version": version,
                        "revision": capability_row(connection, project_id, capability_id)["revision"]}
        except StoreUnavailable:
            return {"error": "unavailable"}

    def _sources_current(self, connection, policy, manifest: dict, now) -> bool:
        project_id = policy.project_id
        records = read_evidence(connection, project_id, now)
        key = self.store.keys.read(policy.key_ref)
        if not all(authentic_evidence(row, key) for row in records):
            return False
        excluded = excluded_events(records)
        events = [dict(row) for row in connection.execute("SELECT * FROM events WHERE project_id = ? ORDER BY sequence", (project_id,))]
        event_rows = {row["event_id"]: row for row in events if row["source"] != "replay"}
        eligible = {row["evidence_id"]: row for row in records if row["event_id"] in event_rows and row["event_id"] not in excluded}
        origin = manifest["evidence"]
        superseded = superseded_refs(connection, project_id)
        if not (set(origin["dependency_refs"]) - superseded) <= set(eligible):
            return False
        proof = origin["proof"]
        if (eligible[proof["goal_ref"]]["type"] != "goal_summary"
                or eligible[proof["change_ref"]]["type"] != "structural_change"
                or eligible[proof["check_ref"]]["type"] != "check_result"):
            return False
        if policy.can_learn:
            tasks = TaskRepository(self.store).rebuild_in_transaction(connection, policy, now=now, events=events, evidence=records)
            task = next((item for item in tasks if item["task_id"] == origin["task_id"]), None)
            if task is None or task["state"] == "rejected":
                return False
        task_events = {row["event_id"] for row in connection.execute(
            "SELECT event_id FROM task_events WHERE project_id = ? AND task_id = ?", (project_id, origin["task_id"]))}
        teachings = [{"kind": row["type"], "value": row["sanitized_value"], "provenance": row["provenance"]}
                     for ref, row in eligible.items() if ref not in superseded
                     and (row["type"] == "project_teaching" or row["event_id"] in task_events)]
        values = confirmed_values(teachings)
        for rule in manifest["defaults"]:
            if rule["source_ref"] in superseded:
                continue
            source = eligible[rule["source_ref"]]
            taught = source["sanitized_value"]
            if (source["type"] not in ("user_teaching", "project_teaching") or source["provenance"] != "user"
                    or taught.get("module") != rule["module"] or taught.get("value") is not rule["value"]
                    or taught.get("explicit_wins") is not True or values.get(rule["module"], set()) - {rule["value"]}):
                return False
        return True

    def preview(self, *, project_id: str, capability_id: str, version: int, workspace,
                manifest_digest: str, request: object, now=None) -> dict:
        if not valid_version_context(project_id, capability_id, version) or not valid_reference(manifest_digest):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                active = self.active_in_transaction(connection, project_id=project_id, capability_id=capability_id,
                                                    version=version, workspace=workspace, manifest_digest=manifest_digest,
                                                    now=utc_time(now))
                if "error" in active:
                    return active
                policy, manifest = active["policy"], active["manifest"]
                try:
                    registry = read_registry(Path(policy.scope))
                except ValueError:
                    return self.invalid_registry_in_transaction(connection, manifest)
                return self.preview_in_transaction(connection, manifest, request, registry)
        except StoreUnavailable:
            return {"error": "unavailable"}
        except (ValueError, TypeError):
            return {"error": "invalid_context"}

    def active_in_transaction(self, connection, *, project_id: str, capability_id: str, version: int,
                              workspace, manifest_digest: str, now) -> dict:
        policy = bound_policy(connection, project_id, workspace)
        if policy is None:
            return {"error": "not_authorized"}
        capability = capability_row(connection, project_id, capability_id)
        if capability is None or capability["state"] != "enabled" or capability["active_version"] != version:
            return {"error": "not_enabled"}
        row = version_row(connection, project_id, capability_id, version)
        if row is None or row["status"] != "validated" or row["manifest_digest"] != manifest_digest:
            return {"error": "version_mismatch"}
        try:
            manifest = load_manifest(row, current_tools=True)
        except ValueError:
            _pause(connection, project_id, capability_id)
            return {"error": "invalid_manifest"}
        if not _valid_report(connection, row, manifest) or not self._sources_current(connection, policy, manifest, now):
            _pause(connection, project_id, capability_id)
            return {"error": "stale_evidence"}
        return {"policy": policy, "manifest": manifest}

    @staticmethod
    def invalid_registry_in_transaction(connection, manifest: dict) -> dict:
        _pause(connection, manifest["project_id"], manifest["id"])
        return {"state": "no_match", "reason": "invalid_registry"}

    @staticmethod
    def preview_in_transaction(connection, manifest: dict, request: object, registry: object) -> dict:
        project_id = manifest["project_id"]
        result = preview_workflow(manifest, request, registry, project_id=project_id)
        if result.get("reason") in ("unsupported_layout", "invalid_registry"):
            _pause(connection, project_id, manifest["id"])
        if result["state"] == "preview" and is_superseded(connection, project_id, result["source"]):
            return {"state": "needs_input", "reason": "pending_correction"}
        return result

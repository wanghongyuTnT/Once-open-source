"""由宿主显式授权、确认和调用的固定工作区执行。"""

import hashlib
import hmac
from pathlib import Path

from once.bridge.flag_write import ArtifactConflict, WorkspaceDrift, make_after, read_snapshot, replace_verified
from once.bridge.reuse import selected_version
from once.domain.canonical import canonical_bytes, digest
from once.domain.events import valid_identifier, valid_reference
from once.domain.flags import REGISTRY_PATH, capability_id as flag_capability_id
from once.registry.capabilities import bound_policy, valid_version_context, version_row
from once.registry.publication import PublicationService
from once.store.corrections import is_superseded
from once.store.database import StoreUnavailable
from once.store.evidence import timestamp, utc_time
from once.store.scheduled import run_request_reference, scheduled_plan_error


def _grant(connection, project, identity, version):
    return connection.execute("SELECT * FROM execution_grants WHERE project_id = ? AND capability_id = ? AND version = ?",
                              (project, identity, version)).fetchone()


def _run(connection, project, run_id):
    return connection.execute("SELECT * FROM runs WHERE project_id = ? AND run_id = ?", (project, run_id)).fetchone()


def _view(row) -> dict:
    result = {"state": row["state"], "run_id": row["run_id"], "capability_id": row["capability_id"],
              "version": row["version"], "manifest_digest": row["manifest_digest"],
              "before_file_digest": row["before_file_digest"], "after_file_digest": row["after_file_digest"],
              "preview": {"path": REGISTRY_PATH, "add": {row["flag_key"]: bool(row["flag_value"])},
                          "source": row["source"], "before_digest": row["before_digest"], "after_digest": row["after_digest"]}}
    if row["reason"] is not None:
        result["reason"] = row["reason"]
    if row["state"] == "succeeded":
        result["verification"] = {"outcome": "passed", "after_digest": row["after_digest"]}
    return result


def _plan_view(connection, row, policy) -> dict:
    grant = _grant(connection, row["project_id"], row["capability_id"], row["version"])
    authorized = (grant is not None and bool(grant["enabled"]) and grant["manifest_digest"] == row["manifest_digest"]
                  and row["consent_version"] == policy.consent_version)
    return _view(row) | {"write_authorized": authorized}


def _step(connection, row, step, outcome, result_digest, now):
    connection.execute("INSERT INTO run_steps VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                       (row["project_id"], row["run_id"], step, outcome, result_digest, timestamp(now)))


def _set_state(connection, row, state, now, reason=None):
    connection.execute("UPDATE runs SET state = ?, updated_at = ?, reason = ? WHERE project_id = ? AND run_id = ?",
                       (state, timestamp(now), reason, row["project_id"], row["run_id"]))
    return _run(connection, row["project_id"], row["run_id"])


class ExecutionService:
    def __init__(self, store):
        self.store = store
        self.publication = PublicationService(store)

    def grant_write(self, *, project_id, capability_id, version, workspace, manifest_digest, now=None) -> dict:
        if not valid_version_context(project_id, capability_id, version) or not valid_reference(manifest_digest):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                active = self.publication.active_in_transaction(connection, project_id=project_id, capability_id=capability_id,
                         version=version, workspace=workspace, manifest_digest=manifest_digest, now=utc_time(now))
                if "error" in active:
                    return active
                read_snapshot(Path(active["policy"].scope))
                old = _grant(connection, project_id, capability_id, version)
                if old is not None and old["enabled"] and old["manifest_digest"] == manifest_digest:
                    return {"state": "granted", "revision": old["revision"]}
                connection.execute("""INSERT INTO execution_grants VALUES (?, ?, ?, ?, 1, 1)
                    ON CONFLICT(project_id, capability_id, version) DO UPDATE SET
                    enabled = 1, revision = revision + 1""", (project_id, capability_id, version, manifest_digest))
                return {"state": "granted", "revision": 1 if old is None else old["revision"] + 1}
        except StoreUnavailable:
            return {"error": "unavailable"}
        except (TypeError, ValueError):
            return {"error": "invalid_registry"}

    def revoke_write(self, *, project_id, capability_id, version, workspace) -> dict:
        if not valid_version_context(project_id, capability_id, version):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                if bound_policy(connection, project_id, workspace) is None:
                    return {"error": "not_authorized"}
                connection.execute("""UPDATE execution_grants SET enabled = 0, revision = revision + 1
                       WHERE project_id = ? AND capability_id = ? AND version = ? AND enabled = 1""",
                       (project_id, capability_id, version))
                return {"state": "revoked"}
        except StoreUnavailable:
            return {"error": "unavailable"}

    def plan(self, *, project_id, workspace, request_id, request, version=None, manifest_digest=None, now=None) -> dict:
        if not valid_identifier(project_id) or not valid_identifier(request_id) or type(request) is not dict:
            return {"error": "invalid_context"}
        identity = flag_capability_id(project_id)
        if (version is None) != (manifest_digest is None):
            return {"error": "invalid_context"}
        if version is not None and (not valid_version_context(project_id, identity, version) or not valid_reference(manifest_digest)):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = bound_policy(connection, project_id, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                key = self.store.keys.read(policy.key_ref)
                request_ref = run_request_reference(key, project_id, request_id)
                input_digest = digest(request)
                current = utc_time(now)
                prior = connection.execute("SELECT * FROM runs WHERE project_id = ? AND request_ref = ?",
                                           (project_id, request_ref)).fetchone()
                if prior is not None:
                    if prior["input_digest"] != input_digest or (version is not None and (prior["version"] != version or prior["manifest_digest"] != manifest_digest)):
                        return {"error": "run_conflict"}
                    if prior["state"] not in ("succeeded", "stale", "unknown") and scheduled_plan_error(
                            connection, policy, request_ref, input_digest, prior["version"], prior["manifest_digest"], current):
                        return {"error": "stale_plan"}
                    return _plan_view(connection, prior, policy)
                if version is None:
                    selected = selected_version(connection, project_id)
                    if selected is None:
                        return {"state": "no_match", "reason": "no_enabled_capability"}
                    version, manifest_digest = selected["version"], selected["manifest_digest"]
                scheduled_error = scheduled_plan_error(connection, policy, request_ref, input_digest, version, manifest_digest, current)
                if scheduled_error is not None:
                    return {"error": scheduled_error}
                active = self.publication.active_in_transaction(connection, project_id=project_id, capability_id=identity,
                            version=version, workspace=workspace, manifest_digest=manifest_digest, now=current)
                if "error" in active:
                    return active
                try:
                    snapshot = read_snapshot(Path(policy.scope))
                except ValueError:
                    return self.publication.invalid_registry_in_transaction(connection, active["manifest"])
                preview = self.publication.preview_in_transaction(connection, active["manifest"], request, snapshot.document)
                if preview["state"] != "preview":
                    return preview
                flag, value = next(iter(preview["add"].items()))
                updated = make_after(snapshot.raw, flag, value)
                run_id = hmac.new(key, canonical_bytes(["once-run-v1", request_ref, identity, version]), hashlib.sha256).hexdigest()
                created = timestamp(current)
                connection.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (project_id, run_id, request_ref, identity, version, manifest_digest, input_digest, policy.consent_version, None,
                     snapshot.file_digest, hashlib.sha256(updated).hexdigest(), preview["before_digest"], preview["after_digest"],
                     flag, int(value), preview["source"], "planned", None, created, created))
                row = _run(connection, project_id, run_id)
                _step(connection, row, "plan", "recorded", row["before_file_digest"], current)
                return _plan_view(connection, row, policy)
        except StoreUnavailable:
            return {"error": "unavailable"}
        except (ValueError, TypeError):
            return {"error": "invalid_input"}

    @staticmethod
    def _lookup(connection, project_id, workspace, run_id):
        if not valid_identifier(project_id) or not valid_reference(run_id):
            return {"error": "invalid_context"}
        policy = bound_policy(connection, project_id, workspace)
        if policy is None:
            return {"error": "not_authorized"}
        row = _run(connection, project_id, run_id)
        if row is None:
            return {"error": "unknown_run"}
        return {"policy": policy, "row": row}

    def _guard(self, connection, policy, row, workspace, now, *, confirmed, check_schedule=True):
        if policy.consent_version != row["consent_version"]:
            return {"error": "stale_plan"}
        if check_schedule and scheduled_plan_error(connection, policy, row["request_ref"], row["input_digest"],
                                                  row["version"], row["manifest_digest"], now):
            return {"error": "stale_plan"}
        active = self.publication.active_in_transaction(connection, project_id=row["project_id"], capability_id=row["capability_id"],
                     version=row["version"], workspace=workspace, manifest_digest=row["manifest_digest"], now=now)
        if "error" in active or is_superseded(connection, row["project_id"], row["source"]):
            return {"error": "stale_plan"}
        grant = _grant(connection, row["project_id"], row["capability_id"], row["version"])
        if grant is None or not grant["enabled"] or grant["manifest_digest"] != row["manifest_digest"]:
            return {"error": "write_not_granted"}
        if confirmed and grant["revision"] != row["grant_revision"]:
            return {"error": "stale_plan"}
        return {"grant_revision": grant["revision"], "manifest": active["manifest"]}

    def confirm(self, *, project_id, workspace, run_id, manifest_digest, now=None) -> dict:
        try:
            with self.store.database.transaction(write=True) as connection:
                found = self._lookup(connection, project_id, workspace, run_id)
                if "error" in found:
                    return found
                policy, row = found["policy"], found["row"]
                if row["manifest_digest"] != manifest_digest:
                    return {"error": "version_mismatch"}
                if row["state"] in ("succeeded", "stale", "unknown"):
                    return _view(row)
                current = utc_time(now)
                guard = self._guard(connection, policy, row, workspace, current, confirmed=row["state"] != "planned")
                if "error" in guard:
                    return guard
                if row["state"] != "planned":
                    return _view(row)
                try:
                    snapshot = read_snapshot(Path(policy.scope))
                except ValueError:
                    return _view(_set_state(connection, row, "stale", current, "workspace_drift"))
                if snapshot.file_digest != row["before_file_digest"]:
                    return _view(_set_state(connection, row, "stale", current, "workspace_drift"))
                connection.execute("UPDATE runs SET grant_revision = ? WHERE project_id = ? AND run_id = ?",
                                   (guard["grant_revision"], project_id, run_id))
                row = _set_state(connection, row, "confirmed", current)
                _step(connection, row, "confirm", "recorded", row["manifest_digest"], current)
                return _view(row)
        except StoreUnavailable:
            return {"error": "unavailable"}

    def _complete(self, connection, row, snapshot, now) -> dict:
        if (snapshot.file_digest != row["after_file_digest"] or digest(snapshot.document) != row["after_digest"]
                or snapshot.document["flags"].get(row["flag_key"]) is not bool(row["flag_value"])):
            return _view(_set_state(connection, row, "unknown", now, "verification_failed"))
        row = _set_state(connection, row, "succeeded", now)
        _step(connection, row, "verify", "passed", row["after_file_digest"], now)
        return _view(row)

    def _perform(self, connection, policy, row, workspace, now, *, write):
        guard = self._guard(connection, policy, row, workspace, now, confirmed=True, check_schedule=write)
        if "error" in guard:
            return guard
        scope = Path(policy.scope)
        try:
            snapshot = read_snapshot(scope)
        except ValueError:
            return _view(_set_state(connection, row, "unknown", now, "workspace_drift"))
        if snapshot.file_digest == row["after_file_digest"]:
            return self._complete(connection, row, snapshot, now)
        if not write and scheduled_plan_error(connection, policy, row["request_ref"], row["input_digest"],
                                              row["version"], row["manifest_digest"], now):
            return {"error": "stale_plan"}
        if snapshot.file_digest != row["before_file_digest"]:
            return _view(_set_state(connection, row, "unknown", now, "workspace_drift"))
        if not write:
            return _view(row)
        try:
            updated = make_after(snapshot.raw, row["flag_key"], bool(row["flag_value"]))
            if hashlib.sha256(updated).hexdigest() != row["after_file_digest"]:
                return _view(_set_state(connection, row, "unknown", now, "plan_mismatch"))
            replace_verified(scope, snapshot, updated, run_id=row["run_id"])
        except ArtifactConflict:
            return _view(_set_state(connection, row, "unknown", now, "unverified_artifact"))
        except (WorkspaceDrift, ValueError):
            return _view(_set_state(connection, row, "unknown", now, "workspace_drift"))
        except OSError:
            return _view(_set_state(connection, row, "applying", now, "write_unconfirmed"))
        try:
            actual = read_snapshot(scope)
        except ValueError:
            return _view(_set_state(connection, row, "unknown", now, "verification_failed"))
        return self._complete(connection, row, actual, now)

    def apply(self, *, project_id, workspace, run_id, now=None) -> dict:
        try:
            # 先提交 applying，再执行文件操作。进程中断后可从真实文件摘要对账。
            with self.store.database.transaction(write=True) as connection:
                found = self._lookup(connection, project_id, workspace, run_id)
                if "error" in found:
                    return found
                row, policy = found["row"], found["policy"]
                if row["state"] in ("succeeded", "stale", "unknown"):
                    return _view(row)
                if row["state"] not in ("confirmed", "applying"):
                    return {"error": "not_confirmed"}
                current = utc_time(now)
                guard = self._guard(connection, policy, row, workspace, current, confirmed=True)
                if "error" in guard:
                    return guard
                if row["state"] == "confirmed":
                    row = _set_state(connection, row, "applying", current)
                    _step(connection, row, "apply", "started", row["after_file_digest"], current)
            with self.store.database.transaction(write=True) as connection:
                found = self._lookup(connection, project_id, workspace, run_id)
                if "error" in found:
                    return found
                row = found["row"]
                if row["state"] != "applying":
                    return _view(row)
                return self._perform(connection, found["policy"], row, workspace, utc_time(now), write=True)
        except StoreUnavailable:
            return {"error": "unavailable"}

    def reconcile(self, *, project_id, workspace, run_id, now=None) -> dict:
        try:
            with self.store.database.transaction(write=True) as connection:
                found = self._lookup(connection, project_id, workspace, run_id)
                if "error" in found:
                    return found
                row = found["row"]
                if row["state"] not in ("confirmed", "applying"):
                    return _view(row)
                return self._perform(connection, found["policy"], row, workspace, utc_time(now), write=False)
        except StoreUnavailable:
            return {"error": "unavailable"}

    def status(self, *, project_id, workspace, run_id) -> dict:
        try:
            with self.store.database.transaction() as connection:
                found = self._lookup(connection, project_id, workspace, run_id)
                if "error" in found:
                    return found
                steps = connection.execute("""SELECT step, outcome, result_digest, recorded_at FROM run_steps
                            WHERE project_id = ? AND run_id = ? ORDER BY recorded_at, rowid""", (project_id, run_id))
                return _view(found["row"]) | {"steps": [dict(step) for step in steps]}
        except StoreUnavailable:
            return {"error": "unavailable"}

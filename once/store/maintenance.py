"""授权范围内的保留期清理、运行暂存恢复及项目遗忘。"""

from collections import Counter
from datetime import timedelta
import hmac
from pathlib import Path
import stat
import uuid

from once.bridge.flag_write import artifact_name, cleanup_artifact
from once.domain.events import valid_identifier, valid_reference
from once.learning.tasks import TaskRepository
from once.registry.capabilities import load_manifest
from once.registry.publication import _pause
from once.store.corrections import superseded_refs
from once.store.database import StoreUnavailable
from once.store.events import read_policy, workspace_policy
from once.store.evidence import timestamp, utc_time
from once.store.queue import EventQueue, loss_name
from once.store.scheduled import reference


DATA_TABLES = ("workflow_feedback", "workflow_imports", "workflow_reuse", "workflow_observations", "workflow_turns", "workflows", "procedure_observations", "procedures", "daily_turns", "daily_projects", "scheduled_tasks", "schedules", "corrections", "run_steps", "runs", "execution_grants",
               "validations", "validation_runs", "versions", "capabilities", "task_events", "tasks",
               "evidence", "pending_events", "events", "capture_gaps", "history_imports")


def _policy(connection, project_id, workspace, *, exact=False):
    if not valid_identifier(project_id):
        return None
    policy = read_policy(connection, project_id)
    if policy is None:
        return None
    try:
        path = Path(workspace).expanduser().resolve()
        if exact and str(path) != policy.scope:
            return None
        if exact and not path.exists():
            return policy
        owner = workspace_policy(connection, path)
        return policy if owner is not None and owner.project_id == project_id else None
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _counts(connection, project):
    return {table: connection.execute(f"SELECT count(*) FROM {table} WHERE project_id = ?", (project,)).fetchone()[0]
            for table in DATA_TABLES}


def _remaining_source_refs(connection, project, now):
    return {row["evidence_id"] for row in connection.execute(
        "SELECT evidence_id FROM evidence WHERE project_id = ? AND (expires_at > ? OR type = 'exclusion')",
        (project, timestamp(now)))}


def _pause_missing_sources(connection, project, now):
    remaining, superseded = _remaining_source_refs(connection, project, now), superseded_refs(connection, project)
    rows = list(connection.execute("""SELECT v.* FROM capabilities c JOIN versions v
             ON c.project_id = v.project_id AND c.capability_id = v.capability_id AND c.active_version = v.version
             WHERE c.project_id = ? AND c.state = 'enabled'""", (project,)))
    paused = 0
    for row in rows:
        try:
            manifest = load_manifest(row)
            missing = (set(manifest["evidence"]["dependency_refs"]) - superseded) - remaining
        except ValueError:
            missing = True
        if missing:
            _pause(connection, project, row["capability_id"])
            paused += 1
    return paused


def _delete_expired(connection, policy, cutoff, now):
    project, current = policy.project_id, timestamp(now)
    old_events = "SELECT event_id FROM events WHERE project_id = ? AND received_at < ?"
    affected = list(connection.execute("""SELECT DISTINCT t.task_id FROM task_events t WHERE t.project_id = ? AND
                  (t.event_id IN (""" + old_events + """) OR t.event_id IN
                  (SELECT event_id FROM evidence WHERE project_id = ? AND expires_at <= ? AND type != 'exclusion'))""",
                  (project, project, cutoff, project, current)))
    removed_sessions = Counter()
    for table in ("events", "pending_events"):
        for row in connection.execute(f"SELECT session_ref, count(*) AS n FROM {table} WHERE project_id = ? AND received_at < ? GROUP BY session_ref",
                                      (project, cutoff)):
            removed_sessions[row["session_ref"]] += row["n"]
    removed = {}
    feedback_before = connection.execute("SELECT count(*) FROM workflow_feedback WHERE project_id = ?", (project,)).fetchone()[0]
    workflow_cutoff = max(cutoff, timestamp(now - timedelta(days=30)))
    for table, column in (("workflow_feedback", "recorded_at"), ("workflow_imports", "imported_at")):
        removed[table] = connection.execute(f"DELETE FROM {table} WHERE project_id = ? AND {column} < ?",
                                            (project, workflow_cutoff)).rowcount
    observations_before = connection.execute("SELECT count(*) FROM workflow_observations WHERE project_id = ?", (project,)).fetchone()[0]
    reuse_before = connection.execute("SELECT count(*) FROM workflow_reuse WHERE project_id = ?", (project,)).fetchone()[0]
    removed["workflow_turns"] = connection.execute("DELETE FROM workflow_turns WHERE project_id = ? AND started_at < ?",
                                                  (project, timestamp(now - timedelta(hours=2)))).rowcount
    removed["workflows"] = connection.execute("DELETE FROM workflows WHERE project_id = ? AND last_seen < ?",
                                              (project, cutoff)).rowcount
    workflow_count = connection.execute("SELECT count(*) FROM workflows WHERE project_id = ?", (project,)).fetchone()[0]
    removed["procedure_observations"] = connection.execute("DELETE FROM procedure_observations WHERE project_id = ? AND observed_at < ?",
                                                         (project, timestamp(now - timedelta(hours=2)))).rowcount
    removed["procedures"] = connection.execute("DELETE FROM procedures WHERE project_id = ? AND last_seen < ?",
                                               (project, cutoff)).rowcount
    removed["daily_turns"] = connection.execute("DELETE FROM daily_turns WHERE project_id = ? AND started_at < ?",
                                               (project, timestamp(now - timedelta(hours=2)))).rowcount
    removed["evidence"] = connection.execute("""DELETE FROM evidence WHERE project_id = ? AND
                ((expires_at <= ? AND type != 'exclusion') OR event_id IN (""" + old_events + "))",
                (project, current, project, cutoff)).rowcount
    connection.execute("DELETE FROM task_events WHERE project_id = ? AND event_id IN (" + old_events + ")",
                       (project, project, cutoff))
    for table in ("events", "pending_events"):
        removed[table] = connection.execute(f"DELETE FROM {table} WHERE project_id = ? AND received_at < ?",
                                            (project, cutoff)).rowcount
    removed["workflow_feedback"] = feedback_before - connection.execute("SELECT count(*) FROM workflow_feedback WHERE project_id = ?", (project,)).fetchone()[0]
    removed["workflows"] += workflow_count - connection.execute("SELECT count(*) FROM workflows WHERE project_id = ?", (project,)).fetchone()[0]
    removed["workflow_observations"] = observations_before - connection.execute("SELECT count(*) FROM workflow_observations WHERE project_id = ?", (project,)).fetchone()[0]
    removed["workflow_reuse"] = reuse_before - connection.execute("SELECT count(*) FROM workflow_reuse WHERE project_id = ?", (project,)).fetchone()[0]
    removed["procedures"] += connection.execute("""DELETE FROM procedures WHERE project_id = ?
                 AND NOT EXISTS (SELECT 1 FROM events e WHERE e.project_id = procedures.project_id
                                 AND e.event_id = procedures.source_event_ref)""", (project,)).rowcount
    for session, count in removed_sessions.items():
        remaining = connection.execute("""SELECT 1 FROM events WHERE project_id = ? AND session_ref = ?
                 UNION ALL SELECT 1 FROM pending_events WHERE project_id = ? AND session_ref = ? LIMIT 1""",
                 (project, session, project, session)).fetchone()
        if remaining:
            connection.execute("""INSERT INTO capture_gaps VALUES (?,?,'retention_pruned',?,?)
              ON CONFLICT(project_id,session_ref,reason) DO UPDATE SET count = count + excluded.count, last_at = excluded.last_at""",
                               (project, session, count, current))
    removed["capture_gaps"] = connection.execute("""DELETE FROM capture_gaps
             WHERE project_id = ? AND last_at < ?
             AND NOT EXISTS (SELECT 1 FROM events e WHERE e.project_id = capture_gaps.project_id AND e.session_ref = capture_gaps.session_ref)
             AND NOT EXISTS (SELECT 1 FROM pending_events p WHERE p.project_id = capture_gaps.project_id AND p.session_ref = capture_gaps.session_ref)""",
                                                  (project, cutoff)).rowcount
    removed["history_imports"] = connection.execute("DELETE FROM history_imports WHERE project_id = ? AND updated_at < ?",
                                                    (project, cutoff)).rowcount
    return removed, affected


class MaintenanceService:
    def __init__(self, store):
        self.store = store

    def prune(self, *, project_id, workspace, days=30, now=None):
        if type(days) is not int or not 1 <= days <= 365:
            return {"error": "invalid_context"}
        try:
            current = utc_time(now)
            cutoff = timestamp(current - timedelta(days=days))
            with self.store.database.transaction(write=True) as connection:
                policy = _policy(connection, project_id, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                connection.execute("PRAGMA secure_delete = ON")
                removed, affected = _delete_expired(connection, policy, cutoff, current)
                if policy.can_collect:
                    TaskRepository(self.store).rebuild_in_transaction(connection, policy, now=current)
                else:
                    connection.executemany("DELETE FROM tasks WHERE project_id = ? AND task_id = ?",
                                           [(project_id, row["task_id"]) for row in affected])
                paused = _pause_missing_sources(connection, project_id, current)
                return {"state": "pruned", "cutoff": cutoff, "removed": removed, "paused_capabilities": paused}
        except StoreUnavailable:
            return {"error": "unavailable"}

    def _artifacts(self, connection, policy):
        scope = Path(policy.scope)
        rows = list(connection.execute("""SELECT r.* FROM runs r WHERE r.project_id = ? AND EXISTS
            (SELECT 1 FROM run_steps s WHERE s.project_id = r.project_id AND s.run_id = r.run_id AND s.step = 'apply')""",
            (policy.project_id,)))
        counts = {"removed": 0, "absent": 0, "unverified": 0, "untracked": None}
        known = set()
        for row in rows:
            known.add(artifact_name(row["run_id"]))
            result = cleanup_artifact(scope, row["run_id"], row["before_file_digest"], row["after_file_digest"],
                                      row["flag_key"], bool(row["flag_value"]))
            counts[result] += 1
        try:
            if scope.resolve(strict=True) == scope and scope.is_dir():
                counts["untracked"] = sum(item.name.startswith(".once-write-") and item.name not in known for item in scope.iterdir())
        except (OSError, RuntimeError):
            pass
        return counts

    def _remove_loss(self, project, key_ref):
        directory = EventQueue(self.store).loss_directory
        if directory.is_symlink():
            return False
        for name in (loss_name(project, key_ref), loss_name(project)):
            path = directory / name
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                    return False
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError:
                return False
        return True

    def _cleanup_retired(self, connection, project):
        rows = list(connection.execute("SELECT key_ref FROM retired_keys WHERE project_id = ?", (project,)))
        removed = 0
        for row in rows:
            key_ref = row["key_ref"]
            if connection.execute("SELECT 1 FROM projects WHERE key_ref = ?", (key_ref,)).fetchone() is not None:
                continue
            try:
                self.store.keys.remove(key_ref)
                if not self._remove_loss(project, key_ref):
                    continue
            except StoreUnavailable:
                continue
            connection.execute("DELETE FROM retired_keys WHERE project_id = ? AND key_ref = ?", (project, key_ref))
            removed += 1
        return {"retired_removed": removed, "retired_pending": len(rows) - removed}

    def cleanup(self, *, project_id, workspace):
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = _policy(connection, project_id, workspace, exact=True)
                if policy is None:
                    return {"error": "not_authorized"}
                return {"state": "checked", "artifacts": self._artifacts(connection, policy)} | self._cleanup_retired(connection, project_id)
        except StoreUnavailable:
            return {"error": "unavailable"}

    def _forget_plan(self, connection, policy):
        project = policy.project_id
        counts = _counts(connection, project)
        last = [connection.execute("SELECT coalesce(max(sequence),0) FROM events WHERE project_id = ?", (project,)).fetchone()[0],
                connection.execute("SELECT coalesce(max(queue_id),0) FROM pending_events WHERE project_id = ?", (project,)).fetchone()[0]]
        mutable_views = (
            ("workflow_feedback", "request_id, outcome, check_event_id", "request_id"),
            ("workflow_imports", "draft_id, imported_at", "draft_id"),
            ("workflow_reuse", "request_id, plan_json", "request_id"),
            ("workflow_observations", "event_id, tool_kind, failed", "event_id"),
            ("workflow_turns", "request_id, started_at, proposal_json, proposal_fingerprint", "request_id"),
            ("workflows", "workflow_id, revision, state", "workflow_id"),
            ("procedure_observations", "event_id, outcome, observed_at", "event_id"),
            ("procedures", "kind, revision, state", "kind"),
            ("daily_projects", "enabled_at, offered_version", "project_id"),
            ("daily_turns", "request_event_id, started_at", "project_id"),
            ("capabilities", "capability_id, revision", "capability_id"),
            ("execution_grants", "capability_id, version, revision", "capability_id, version"),
            ("runs", "run_id, state, grant_revision, updated_at", "run_id"),
            ("schedules", "schedule_id, revision, next_at, skipped", "schedule_id"),
            ("scheduled_tasks", "task_id, state, lease_until, outcome, run_id, updated_at", "task_id"),
            ("tasks", "task_id, state, revision", "task_id"),
            ("history_imports", "export_ref, attempt, incomplete, rejected_count", "export_ref"),
            ("capture_gaps", "session_ref, reason, count, last_at", "session_ref, reason"),
        )
        for table, fields, order in mutable_views:
            last.append([tuple(row) for row in connection.execute(
                f"SELECT {fields} FROM {table} WHERE project_id = ? ORDER BY {order}", (project,))])
        plan = {"project_id": project, "scope": policy.scope, "consent_version": policy.consent_version, "counts": counts}
        ticket = reference(self.store.keys.read(policy.key_ref), "once-forget-plan-v1", plan, last)
        return {"state": "ready", "ticket": ticket} | plan

    def preview_forget(self, *, project_id, workspace):
        try:
            with self.store.database.transaction() as connection:
                policy = _policy(connection, project_id, workspace, exact=True)
                if policy is None:
                    return {"error": "not_authorized"}
                return self._forget_plan(connection, policy)
        except StoreUnavailable:
            return {"error": "unavailable"}

    def forget(self, *, project_id, workspace, ticket):
        if not valid_reference(ticket):
            return {"error": "invalid_context"}
        new_ref = None
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = _policy(connection, project_id, workspace, exact=True)
                if policy is None:
                    return {"error": "not_authorized"}
                plan = self._forget_plan(connection, policy)
                if not hmac.compare_digest(ticket, plan["ticket"]):
                    return {"error": "stale_cleanup_ticket"}
                connection.execute("PRAGMA secure_delete = ON")
                artifacts = self._artifacts(connection, policy)
                new_ref = uuid.uuid4().hex
                self.store.keys.create(new_ref)
                connection.execute("INSERT INTO retired_keys VALUES (?,?,?)", (project_id, policy.key_ref, timestamp(utc_time())))
                connection.execute("""UPDATE projects SET mode = 'off', paused = 1, consent_version = consent_version + 1, key_ref = ?
                                      WHERE project_id = ?""", (new_ref, project_id))
                connection.execute("UPDATE capabilities SET active_version = NULL WHERE project_id = ?", (project_id,))
                for table in DATA_TABLES:
                    connection.execute(f"DELETE FROM {table} WHERE project_id = ?", (project_id,))
                remaining = _counts(connection, project_id)
            with self.store.database.transaction(write=True) as connection:
                retired = self._cleanup_retired(connection, project_id)
            residual = retired["retired_pending"] or artifacts["unverified"] or artifacts["untracked"]
            return {"state": "forgotten_with_residuals" if residual or artifacts["untracked"] is None else "forgotten",
                    "removed": plan["counts"], "remaining": remaining, "artifacts": artifacts, "scope_retained": True} | retired
        except StoreUnavailable:
            if new_ref is not None:
                try:
                    with self.store.database.transaction() as connection:
                        referenced = connection.execute("SELECT 1 FROM projects WHERE key_ref = ?", (new_ref,)).fetchone()
                    if referenced is None:
                        self.store.keys.remove(new_ref)
                except StoreUnavailable:
                    pass
            return {"error": "unavailable"}

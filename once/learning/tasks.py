"""事务内重新构建可复核任务及其同项目事件引用。"""

import hashlib
import json

from once.domain.events import valid_identifier
from once.learning.segment import segment_tasks
from once.store.database import StoreUnavailable
from once.store.events import read_policy
from once.store.evidence import read_evidence, utc_time
from once.store.queue import EventQueue


class TaskRepository:
    def __init__(self, store):
        self.store = store

    def rebuild(self, project_id: str, *, now=None) -> dict:
        if not valid_identifier(project_id):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = read_policy(connection, project_id)
                if policy is None or not policy.can_collect:
                    return {"error": "not_authorized"}
                tasks = self.rebuild_in_transaction(connection, policy, now=utc_time(now))
                return {"state": "segmented", "tasks": tasks}
        except StoreUnavailable:
            return {"error": "unavailable"}

    def rebuild_in_transaction(self, connection, policy, *, now, events=None, evidence=None) -> list[dict]:
        project_id = policy.project_id
        if events is None:
            events = [dict(row) for row in connection.execute(
                "SELECT * FROM events WHERE project_id = ? ORDER BY sequence", (project_id,))]
        if evidence is None:
            evidence = read_evidence(connection, project_id, now) if policy.can_learn else []
        gaps = {}
        for row in connection.execute("SELECT DISTINCT session_ref FROM capture_gaps WHERE project_id = ?",
                                      (project_id,)):
            gaps.setdefault(row["session_ref"], set()).add("capture_gap")
        for row in connection.execute("SELECT DISTINCT session_ref FROM pending_events WHERE project_id = ?",
                                      (project_id,)):
            gaps.setdefault(row["session_ref"], set()).add("pending_events")
        incomplete_history = connection.execute(
            "SELECT 1 FROM history_imports WHERE project_id = ? AND incomplete = 1 LIMIT 1", (project_id,),
        ).fetchone() is not None
        projections = segment_tasks(events, evidence, gaps=gaps, incomplete_history=incomplete_history,
                                    unattributed_gap=EventQueue(self.store).unattributed_losses(project_id, key_ref=policy.key_ref) > 0)
        return self._save(connection, project_id, projections)

    @staticmethod
    def _save(connection, project_id: str, projections: list[dict]) -> list[dict]:
        existing = {row["task_id"]: row for row in connection.execute(
            "SELECT * FROM tasks WHERE project_id = ?", (project_id,))}
        connection.execute("DELETE FROM task_events WHERE project_id = ?", (project_id,))
        result = []
        for projection in projections:
            task_id = projection["task_id"]
            fingerprint = hashlib.sha256(json.dumps(projection, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            previous = existing.pop(task_id, None)
            if previous is None:
                revision = 1
            else:
                revision = previous["revision"] + int(previous["fingerprint"] != fingerprint)
            connection.execute(
                """INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (project_id, task_id) DO UPDATE SET
                     session_ref = excluded.session_ref, intent = excluded.intent, state = excluded.state,
                     gaps = excluded.gaps, revision = excluded.revision, fingerprint = excluded.fingerprint""",
                (project_id, task_id, projection["session_ref"], projection["intent"], projection["state"],
                 json.dumps(projection["gaps"]), revision, fingerprint),
            )
            connection.executemany("INSERT INTO task_events VALUES (?, ?, ?)",
                                   [(project_id, task_id, event_id) for event_id in projection["event_ids"]])
            result.append(projection | {"revision": revision})
        for task_id in existing:
            connection.execute("DELETE FROM tasks WHERE project_id = ? AND task_id = ?", (project_id, task_id))
        return result

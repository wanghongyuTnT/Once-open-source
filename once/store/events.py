"""项目授权、会话引用和幂等事件归档。"""

from datetime import datetime, timezone
import hashlib
from pathlib import Path
import uuid

from once.domain.events import EVENT_FIELDS, EVENT_SOURCES, valid_identifier, valid_minimal_event
from once.domain.projects import CaptureContext, ProjectPolicy
from once.store.database import Database, StoreUnavailable
from once.store.keys import ProjectKeys


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def read_policy(connection, project_id: str) -> ProjectPolicy | None:
    row = connection.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
    return _project_policy(row) if row is not None else None


def _project_policy(row) -> ProjectPolicy:
    return ProjectPolicy(row["project_id"], row["scope"], row["mode"], row["consent_version"],
                         row["key_ref"], bool(row["paused"]))


def workspace_policy(connection, directory) -> ProjectPolicy | None:
    """最具体的已登记项目拥有目录，撤回授权后也不会回落到父项目。"""
    try:
        workspace = Path(directory).resolve(strict=True)
        if not workspace.is_dir():
            return None
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    # Stored scopes are canonical. Match only the resolved directory and its
    # ancestors, using the unique scope index instead of scanning every project.
    scopes = (str(workspace), *map(str, workspace.parents))
    placeholders = ",".join("?" for _ in scopes)
    row = connection.execute(
        f"SELECT * FROM projects WHERE scope IN ({placeholders}) ORDER BY length(scope) DESC LIMIT 1",
        scopes,
    ).fetchone()
    return _project_policy(row) if row is not None else None


def collection_allowed(connection, project_id: str, consent_version: int) -> bool:
    policy = read_policy(connection, project_id)
    return (policy is not None and policy.can_collect
            and type(consent_version) is int and policy.consent_version == consent_version)


def recorded_result(connection, event: dict) -> dict | None:
    existing = connection.execute("SELECT * FROM events WHERE project_id = ? AND event_id = ?",
                                  (event["project_id"], event["event_id"])).fetchone()
    if existing is None:
        return None
    if any(existing[field] != event[field] for field in EVENT_FIELDS):
        return {"error": "event_conflict"}
    return {"state": "duplicate", "event_id": event["event_id"]}


def record_in_transaction(connection, event: object, *, project_id: str,
                          consent_version: int, source: str, received_at: str | None = None) -> dict:
    if not collection_allowed(connection, project_id, consent_version):
        return {"error": "not_authorized"}
    if not valid_minimal_event(event, project_id) or source not in EVENT_SOURCES:
        return {"error": "invalid_event"}

    existing = recorded_result(connection, event)
    if existing is not None:
        return existing

    connection.execute(
        """INSERT INTO events (schema_version, project_id, host, session_ref, event_id, kind,
                               tool, status, source, received_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        tuple(event[field] for field in EVENT_FIELDS) + (source, received_at or utc_now()),
    )
    return {"state": "recorded", "event_id": event["event_id"]}


class EventStore:
    def __init__(self, data_directory, *, timeout: float = 0.25, create: bool = True):
        try:
            root = Path(data_directory).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            raise StoreUnavailable() from None
        self.database = Database(root, timeout=timeout, create=create)
        self.keys = ProjectKeys(root, create=create)

    def authorize_project(self, project_id: str, scope, *, mode: str = "metadata", daily: bool = False) -> ProjectPolicy:
        if not valid_identifier(project_id) or mode not in ("metadata", "evidence") or type(daily) is not bool:
            raise ValueError("invalid_context")
        try:
            root = Path(scope).resolve(strict=True)
            if not root.is_dir():
                raise ValueError("invalid_scope")
        except (OSError, RuntimeError, TypeError):
            raise ValueError("invalid_scope") from None

        key_ref = None
        try:
            with self.database.transaction(write=True) as connection:
                current = read_policy(connection, project_id)
                owner = connection.execute("SELECT project_id FROM projects WHERE scope = ?",
                                           (str(root),)).fetchone()
                if ((current is not None and current.scope != str(root))
                        or (owner is not None and owner["project_id"] != project_id)):
                    raise ValueError("scope_conflict")
                if current is None:
                    new_ref = uuid.uuid4().hex
                    self.keys.create(new_ref)
                    key_ref = new_ref
                    connection.execute("INSERT INTO projects VALUES (?, ?, ?, 1, ?, 0)",
                                       (project_id, str(root), mode, key_ref))
                elif current.mode != mode or current.paused:
                    connection.execute("""UPDATE projects SET mode = ?, paused = 0,
                                          consent_version = consent_version + 1 WHERE project_id = ?""",
                                       (mode, project_id))
                    connection.execute("DELETE FROM daily_turns WHERE project_id = ?", (project_id,))
                    connection.execute("DELETE FROM procedure_observations WHERE project_id = ?", (project_id,))
                    connection.execute("DELETE FROM workflow_turns WHERE project_id = ?", (project_id,))
                    if current.mode != mode:
                        connection.execute("DELETE FROM daily_projects WHERE project_id = ?", (project_id,))
                if daily:
                    connection.execute("INSERT INTO daily_projects (project_id, enabled_at) VALUES (?,?) ON CONFLICT DO NOTHING",
                                       (project_id, utc_now()))
                return read_policy(connection, project_id)
        except StoreUnavailable:
            if key_ref is not None:
                # 只有确认提交没有引用密钥时才能删除它。
                try:
                    with self.database.transaction() as connection:
                        referenced = connection.execute("SELECT 1 FROM projects WHERE key_ref = ?",
                                                        (key_ref,)).fetchone()
                    if referenced is None:
                        self.keys.remove(key_ref)
                except StoreUnavailable:
                    pass
            raise

    def authorize_daily(self, directory, *, mode: str) -> ProjectPolicy:
        try:
            root = Path(directory).resolve(strict=True)
            if not root.is_dir():
                raise ValueError("invalid_scope")
        except (OSError, RuntimeError, TypeError):
            raise ValueError("invalid_scope") from None
        with self.database.transaction() as connection:
            row = connection.execute("SELECT project_id FROM projects WHERE scope = ?", (str(root),)).fetchone()
        project_id = row["project_id"] if row is not None else "project-" + hashlib.sha256(str(root).encode()).hexdigest()[:24]
        return self.authorize_project(project_id, root, mode=mode, daily=True)

    def project_status(self, directory) -> dict:
        with self.database.transaction() as connection:
            policy = workspace_policy(connection, directory)
            if policy is None:
                return {"state": "unregistered"}
            daily = connection.execute("SELECT 1 FROM daily_projects WHERE project_id = ?", (policy.project_id,)).fetchone()
            return {"state": "registered", "project_id": policy.project_id, "scope": policy.scope, "mode": policy.mode,
                    "paused": policy.paused, "consent_version": policy.consent_version, "daily": daily is not None}

    def disable_daily(self, project_id: str, directory) -> dict:
        with self.database.transaction(write=True) as connection:
            policy = workspace_policy(connection, directory)
            if policy is None or policy.project_id != project_id:
                return {"error": "not_authorized"}
            connection.execute("DELETE FROM daily_projects WHERE project_id = ?", (project_id,))
            return {"state": "daily_disabled", "project_id": project_id}

    def get_project(self, project_id: str) -> ProjectPolicy | None:
        if not valid_identifier(project_id):
            return None
        with self.database.transaction() as connection:
            return read_policy(connection, project_id)

    def capture_context(self, project_id: str, directory) -> CaptureContext | None:
        with self.database.transaction() as connection:
            policy = workspace_policy(connection, directory)
            if policy is None or policy.project_id != project_id or not policy.can_collect:
                return None
            return CaptureContext(policy, self.keys.read(policy.key_ref))

    def find_context(self, directory) -> CaptureContext | None:
        """从实际工作目录查找最具体的已登记项目。"""
        with self.database.transaction() as connection:
            policy = workspace_policy(connection, directory)
            if policy is not None and policy.can_collect:
                return CaptureContext(policy, self.keys.read(policy.key_ref))
            return None

    def _change_policy(self, project_id: str, *, paused: bool, revoke: bool = False) -> ProjectPolicy:
        if not valid_identifier(project_id):
            raise ValueError("invalid_context")
        with self.database.transaction(write=True) as connection:
            policy = read_policy(connection, project_id)
            if policy is None or (not paused and policy.mode == "off"):
                raise ValueError("not_authorized")
            mode = "off" if revoke else policy.mode
            if mode != policy.mode or paused != policy.paused:
                connection.execute("""UPDATE projects SET mode = ?, paused = ?,
                                      consent_version = consent_version + 1 WHERE project_id = ?""",
                                   (mode, int(paused), project_id))
                connection.execute("DELETE FROM daily_turns WHERE project_id = ?", (project_id,))
                connection.execute("DELETE FROM procedure_observations WHERE project_id = ?", (project_id,))
                connection.execute("DELETE FROM workflow_turns WHERE project_id = ?", (project_id,))
            if revoke:
                connection.execute("DELETE FROM daily_projects WHERE project_id = ?", (project_id,))
                connection.execute("UPDATE workflows SET state = 'paused', revision = revision + 1 WHERE project_id = ? AND state != 'paused'", (project_id,))
                connection.execute("UPDATE procedures SET state = 'paused', revision = revision + 1 WHERE project_id = ? AND state != 'paused'",
                                   (project_id,))
                connection.execute("""UPDATE capabilities SET state = 'paused', revision = revision + 1
                                      WHERE project_id = ? AND state = 'enabled'""", (project_id,))
                connection.execute("UPDATE execution_grants SET enabled = 0, revision = revision + 1 WHERE project_id = ? AND enabled = 1",
                                   (project_id,))
            return read_policy(connection, project_id)

    def pause_project(self, project_id: str) -> ProjectPolicy:
        return self._change_policy(project_id, paused=True)

    def resume_project(self, project_id: str) -> ProjectPolicy:
        return self._change_policy(project_id, paused=False)

    def revoke_project(self, project_id: str) -> ProjectPolicy:
        return self._change_policy(project_id, paused=True, revoke=True)

    def record_event(self, event: object, *, project_id: str, consent_version: int,
                     source: str = "live") -> dict:
        if not valid_identifier(project_id):
            return {"error": "invalid_context"}
        try:
            with self.database.transaction(write=True) as connection:
                return record_in_transaction(connection, event, project_id=project_id,
                                             consent_version=consent_version, source=source)
        except StoreUnavailable:
            return {"error": "unavailable"}

    def list_events(self, project_id: str) -> list[dict]:
        if not valid_identifier(project_id):
            return []
        with self.database.transaction() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM events WHERE project_id = ? ORDER BY sequence", (project_id,))]

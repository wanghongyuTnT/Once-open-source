"""先最小化、再入队，以事务消费并记录采集缺口。"""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import stat

from once.domain.events import valid_identifier, valid_minimal_event
from once.store.database import StoreUnavailable
from once.store.events import collection_allowed, record_in_transaction, recorded_result, utc_now


_LOSS_LIMIT = 4096
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_TIMED_LOSS = b"T"


def loss_name(project_id, key_ref=None):
    if not valid_identifier(project_id) or (key_ref is not None and not valid_identifier(key_ref)):
        raise ValueError("invalid_context")
    return project_id if key_ref is None else project_id + "." + key_ref


def loss_names(project_id, key_ref):
    names = (loss_name(project_id),)
    return names if key_ref is None else (*names, loss_name(project_id, key_ref))


def read_loss_marker(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise StoreUnavailable()
        timed = os.read(descriptor, 1) == _TIMED_LOSS
        return timed, os.fstat(descriptor)
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class CaptureLoss:
    count: int
    latest_ns: int | None

    def blocks(self, request_time):
        """Keep older requests blocked while allowing fresh observations to recover."""
        if not self.count:
            return False
        if self.latest_ns is None:
            return True
        try:
            delta = datetime.fromisoformat(request_time) - _EPOCH
        except (TypeError, ValueError, OverflowError):
            return True
        request_ns = ((delta.days * 86400 + delta.seconds) * 10**6 + delta.microseconds) * 1000
        return request_ns <= self.latest_ns


def _add_gap(connection, project_id: str, session_ref: str, reason: str) -> None:
    connection.execute(
        """INSERT INTO capture_gaps VALUES (?, ?, ?, 1, ?)
           ON CONFLICT (project_id, session_ref, reason) DO UPDATE SET
             count = count + 1, last_at = excluded.last_at""",
        (project_id, session_ref, reason, utc_now()),
    )


class EventQueue:
    def __init__(self, store, *, capacity: int = 1000):
        if type(capacity) is not int or capacity < 1:
            raise ValueError("invalid_context")
        self.store = store
        self.capacity = capacity
        self.loss_directory = store.database.path.parent / "capture-losses"

    def note_unattributed_loss(self, project_id: str, *, key_ref=None) -> None:
        """已授权项目写入不可用时，尽力追加不含会话信息的缺口标记。"""
        try:
            filename = loss_name(project_id, key_ref)
        except ValueError:
            return
        try:
            key_path = self.store.keys.root / key_ref if key_ref is not None else None
            if key_path is not None and not stat.S_ISREG(key_path.lstat().st_mode):
                return
            self.loss_directory.mkdir(mode=0o700, exist_ok=True)
            if self.loss_directory.is_symlink() or self.loss_directory.stat().st_mode & 0o077:
                return
            path = self.loss_directory / filename
            descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT
                                 | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                info = os.fstat(descriptor)
                if stat.S_ISREG(info.st_mode) and not info.st_mode & 0o077:
                    if info.st_size < _LOSS_LIMIT:
                        os.write(descriptor, _TIMED_LOSS if key_ref is not None and info.st_size == 0 else b"1")
                    else:
                        # A full counter must still move the last-loss boundary.
                        os.utime(descriptor, None)
            finally:
                os.close(descriptor)
            if key_path is not None:
                try:
                    key_path.lstat()
                except FileNotFoundError:
                    path.unlink(missing_ok=True)
        except OSError:
            pass

    def unattributed_losses(self, project_id: str, *, key_ref=None) -> int:
        return self.capture_loss(project_id, key_ref=key_ref).count

    def capture_loss(self, project_id: str, *, key_ref=None) -> CaptureLoss:
        if not valid_identifier(project_id):
            return CaptureLoss(0, None)
        try:
            if self.loss_directory.is_symlink():
                raise StoreUnavailable()
            try:
                directory = self.loss_directory.stat()
            except FileNotFoundError:
                return CaptureLoss(0, None)
            if not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o077:
                raise StoreUnavailable()
            if key_ref is None:
                policy = self.store.get_project(project_id)
                key_ref = policy.key_ref if policy is not None else None
            count = 0
            latest_ns = None
            legacy = False
            names = loss_names(project_id, key_ref)
            for name in names:
                try:
                    timed, info = read_loss_marker(self.loss_directory / name)
                except FileNotFoundError:
                    continue
                count += min(info.st_size, _LOSS_LIMIT)
                if info.st_size:
                    if timed and key_ref is not None and name == names[-1]:
                        latest_ns = info.st_mtime_ns
                    else:
                        legacy = True
            return CaptureLoss(min(count, _LOSS_LIMIT), None if legacy else latest_ns)
        except OSError:
            raise StoreUnavailable() from None

    def enqueue(self, event: object, *, project_id: str, consent_version: int, delivery_id: str) -> dict:
        if not valid_identifier(project_id):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                return self.enqueue_in_transaction(connection, event, project_id=project_id,
                                                   consent_version=consent_version, delivery_id=delivery_id)
        except StoreUnavailable:
            return {"error": "unavailable"}

    def enqueue_in_transaction(self, connection, event, *, project_id, consent_version, delivery_id):
        if not collection_allowed(connection, project_id, consent_version):
            return {"error": "not_authorized"}
        if not valid_identifier(delivery_id) or not valid_minimal_event(event, project_id):
            return {"error": "invalid_event"}
        normalized = json.dumps(event, separators=(",", ":"), sort_keys=True)
        existing = recorded_result(connection, event)
        if existing is not None:
            return existing
        pending = connection.execute(
            "SELECT * FROM pending_events WHERE project_id = ? AND (event_id = ? OR delivery_id = ?)",
            (project_id, event["event_id"], delivery_id),
        ).fetchone()
        if pending is not None:
            if pending["normalized"] != normalized:
                _add_gap(connection, project_id, event["session_ref"], "event_conflict")
                return {"error": "event_conflict"}
            if pending["consent_version"] != consent_version:
                return {"error": "not_authorized"}
            return {"state": "duplicate", "event_id": event["event_id"]}

        if self._pending_count(connection, project_id) >= self.capacity:
            _add_gap(connection, project_id, event["session_ref"], "queue_full")
            return {"error": "queue_full"}
        connection.execute(
            """INSERT INTO pending_events
               (project_id, event_id, session_ref, delivery_id, consent_version, normalized, received_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (project_id, event["event_id"], event["session_ref"], delivery_id,
             consent_version, normalized, utc_now()),
        )
        return {"state": "queued", "event_id": event["event_id"]}

    @staticmethod
    def _pending_count(connection, project_id: str) -> int:
        return connection.execute("SELECT count(*) FROM pending_events WHERE project_id = ?",
                                  (project_id,)).fetchone()[0]

    def pending_count(self, project_id: str) -> int:
        with self.store.database.transaction() as connection:
            return self._pending_count(connection, project_id)

    def list_gaps(self, project_id: str) -> list[dict]:
        with self.store.database.transaction() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM capture_gaps WHERE project_id = ? ORDER BY session_ref, reason", (project_id,))]

    @staticmethod
    def _consume(connection, pending):
        try:
            event = json.loads(pending["normalized"])
        except (ValueError, TypeError):
            event = None
        result = record_in_transaction(connection, event, project_id=pending["project_id"],
                                       consent_version=pending["consent_version"], source="live",
                                       received_at=pending["received_at"])
        if "error" in result:
            reason = "consent_changed" if result["error"] == "not_authorized" else result["error"]
            _add_gap(connection, pending["project_id"], pending["session_ref"], reason)
        connection.execute("DELETE FROM pending_events WHERE queue_id = ?", (pending["queue_id"],))
        return result

    def drain_project_in_transaction(self, connection, project_id, *, limit=128):
        """在日常回合边界复用队列归档语义，一次只处理当前项目的一批事件。"""
        pending = list(connection.execute("SELECT * FROM pending_events WHERE project_id = ? ORDER BY queue_id LIMIT ?",
                                          (project_id, limit)))
        for row in pending:
            self._consume(connection, row)

    def drain(self, *, limit: int = 100) -> dict:
        if type(limit) is not int or not 1 <= limit <= 1000:
            return {"error": "invalid_context"}
        counts = {"processed": 0, "recorded": 0, "duplicate": 0, "discarded": 0}
        for _ in range(limit):
            try:
                with self.store.database.transaction(write=True) as connection:
                    pending = connection.execute("SELECT * FROM pending_events ORDER BY queue_id LIMIT 1").fetchone()
                    if pending is None:
                        break
                    result = self._consume(connection, pending)
                counts["processed"] += 1
                counts[result.get("state", "discarded")] += 1
            except StoreUnavailable:
                return counts | {"error": "unavailable"}
        return counts

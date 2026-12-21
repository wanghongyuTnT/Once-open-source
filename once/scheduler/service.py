"""定时与外部事件只产生待宿主领取的任务，所有写入仍走运行关卡。"""

from datetime import datetime, timedelta
import hmac
import json

from once.bridge.reuse import selected_version
from once.domain.canonical import canonical_bytes, digest
from once.domain.events import HOSTS, valid_identifier, valid_reference
from once.domain.flags import INTENT, valid_flag_key
from once.registry.capabilities import bound_policy
from once.registry.publication import PublicationService
from once.store.database import StoreUnavailable
from once.store.events import read_policy
from once.store.evidence import timestamp, utc_time
from once.store.scheduled import current_schedule, reference, run_request_reference, schedule_row, task_row


def _date(value):
    if type(value) is not str:
        raise ValueError("invalid_schedule")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("invalid_schedule")
    return utc_time(parsed)


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _request(request):
    if (type(request) is not dict or set(request) != {"host", "trigger", "task", "ttl_seconds"}
            or request["host"] not in HOSTS or not _integer(request["ttl_seconds"], 1, 7 * 86400)):
        raise ValueError("invalid_schedule")
    trigger, task = request["trigger"], request["task"]
    if type(trigger) is not dict or type(task) is not dict:
        raise ValueError("invalid_schedule")
    if trigger.get("type") == "timer":
        if not {"type", "at"} <= set(trigger) or set(trigger) - {"type", "at", "interval_seconds"}:
            raise ValueError("invalid_schedule")
        at = _date(trigger["at"])
        interval = trigger.get("interval_seconds")
        if interval is not None and not _integer(interval, 1, 31 * 86400):
            raise ValueError("invalid_schedule")
        trigger = {"type": "timer", "at": timestamp(at)} | ({"interval_seconds": interval} if interval is not None else {})
    elif trigger == {"type": "event"}:
        at, interval = None, None
    else:
        raise ValueError("invalid_schedule")
    kind = task.get("kind")
    if kind == "review_tasks" and set(task) == {"kind"}:
        input_digest = None
    elif kind == "reuse_flag" and set(task) == {"kind", "request"}:
        payload = task["request"]
        if (type(payload) is not dict or not {"intent", "key"} <= set(payload)
                or set(payload) - {"intent", "key", "default"} or payload["intent"] != INTENT
                or not valid_flag_key(payload["key"]) or ("default" in payload and type(payload["default"]) is not bool)):
            raise ValueError("invalid_schedule")
        input_digest = digest(payload)
    else:
        raise ValueError("invalid_schedule")
    return trigger, task, at, interval, input_digest


def _schedule_view(row):
    return {"schedule_id": row["schedule_id"], "host": row["host"], "trigger": row["trigger_kind"], "next_at": row["next_at"],
            "interval_seconds": row["interval_seconds"], "ttl_seconds": row["ttl_seconds"], "task": json.loads(row["task_json"]),
            "enabled": bool(row["enabled"]), "revision": row["revision"], "skipped": row["skipped"],
            "disabled_reason": row["disabled_reason"], "version": row["version"], "manifest_digest": row["manifest_digest"]}


def _task_view(row):
    return {name: row[name] for name in ("task_id", "schedule_id", "host", "due_at", "expires_at", "state", "lease_until",
                                         "reason", "outcome", "run_id", "version", "manifest_digest")} | {"task": json.loads(row["task_json"])}


def _policy_ok(schedule, policy):
    return (policy is not None and policy.mode != "off" and policy.consent_version == schedule["consent_version"]
            and (schedule["task_kind"] != "review_tasks" or policy.can_learn))


def _schedule_block(connection, schedule, policy):
    if not _policy_ok(schedule, policy):
        return "consent_changed"
    if schedule["task_kind"] == "reuse_flag":
        active = selected_version(connection, schedule["project_id"])
        fields = ("capability_id", "version", "manifest_digest")
        if active is None or any(active[field] != schedule[field] for field in fields):
            return "capability_changed"
    return None


def _disable(connection, schedule, reason):
    connection.execute("""UPDATE schedules SET enabled = 0, revision = revision + 1, disabled_reason = ?
                       WHERE project_id = ? AND schedule_id = ? AND enabled = 1""",
                       (reason, schedule["project_id"], schedule["schedule_id"]))


def _update_task(connection, row, now, state, reason=None, *, outcome=None, run_id=None):
    connection.execute("""UPDATE scheduled_tasks SET state = ?, reason = ?, outcome = ?, run_id = ?, updated_at = ?
                          WHERE project_id = ? AND task_id = ?""",
                       (state, reason, outcome, run_id, timestamp(now), row["project_id"], row["task_id"]))
    return task_row(connection, row["project_id"], row["task_id"])


class SchedulerService:
    def __init__(self, store):
        self.store = store
        self.publication = PublicationService(store)

    def create(self, *, project_id, workspace, schedule_id, request, now=None):
        if not valid_identifier(project_id) or not valid_identifier(schedule_id):
            return {"error": "invalid_context"}
        try:
            trigger, task, at, interval, input_digest = _request(request)
            current = utc_time(now)
            with self.store.database.transaction(write=True) as connection:
                policy = bound_policy(connection, project_id, workspace, learn=task["kind"] == "review_tasks")
                if policy is None:
                    return {"error": "not_authorized"}
                identity = version = manifest_digest = None
                if task["kind"] == "reuse_flag":
                    selected = selected_version(connection, project_id)
                    if selected is None:
                        return {"error": "not_enabled"}
                    identity, version, manifest_digest = selected["capability_id"], selected["version"], selected["manifest_digest"]
                    checked = self.publication.active_in_transaction(connection, project_id=project_id, capability_id=identity,
                              version=version, workspace=workspace, manifest_digest=manifest_digest, now=current)
                    if "error" in checked:
                        return checked
                config_digest = digest([request["host"], trigger, task, request["ttl_seconds"], policy.consent_version, version, manifest_digest])
                previous = schedule_row(connection, project_id, schedule_id)
                if previous is not None:
                    if previous["config_digest"] != config_digest:
                        return {"error": "schedule_conflict"}
                    return {"state": "duplicate"} | _schedule_view(previous)
                count = connection.execute("SELECT count(*) FROM schedules WHERE project_id = ?", (project_id,)).fetchone()[0]
                if count >= 100:
                    return {"error": "schedule_limit"}
                connection.execute("""INSERT INTO schedules
                     (project_id, schedule_id, host, trigger_kind, next_at, interval_seconds, ttl_seconds, task_kind,
                      task_json, config_digest, input_digest, capability_id, version, manifest_digest, consent_version,
                      enabled, revision, skipped, disabled_reason, created_at)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,1,0,NULL,?)""",
                     (project_id, schedule_id, request["host"], trigger["type"], timestamp(at) if at else None, interval,
                      request["ttl_seconds"], task["kind"], canonical_bytes(task).decode(), config_digest, input_digest,
                      identity, version, manifest_digest, policy.consent_version, timestamp(current)))
                return {"state": "created"} | _schedule_view(schedule_row(connection, project_id, schedule_id))
        except StoreUnavailable:
            return {"error": "unavailable"}
        except (ValueError, TypeError, OverflowError):
            return {"error": "invalid_schedule"}

    def _expire(self, connection, now, project_id):
        query = "SELECT project_id, task_id FROM scheduled_tasks WHERE state IN ('pending','claimed')"
        args = ()
        if project_id is not None:
            query += " AND project_id = ?"
            args = (project_id,)
        counts = {"expired": 0, "unknown": 0, "cancelled": 0}
        current = timestamp(now)
        for pending in list(connection.execute(query, args)):
            row = task_row(connection, pending["project_id"], pending["task_id"])
            policy = read_policy(connection, row["project_id"])
            state = reason = None
            if not current_schedule(row, policy):
                state = "unknown" if row["state"] == "claimed" else "cancelled"
                reason = "schedule_changed"
            elif row["state"] == "claimed" and (row["lease_until"] <= current or row["expires_at"] <= current):
                state, reason = "unknown", "claim_expired"
            elif row["state"] == "pending" and row["expires_at"] <= current:
                state, reason = "expired", "expired"
            if state:
                _update_task(connection, row, now, state, reason)
                counts[state] += 1
        return counts

    def _enqueue(self, connection, schedule, policy, occurrence, due, now):
        project, schedule_id = schedule["project_id"], schedule["schedule_id"]
        key = self.store.keys.read(policy.key_ref)
        occurrence_ref = reference(key, "once-schedule-occurrence-v1", project, schedule_id, schedule["trigger_kind"], occurrence)
        task_id = reference(key, "once-scheduled-task-v1", project, schedule_id, occurrence_ref)
        prior = task_row(connection, project, task_id)
        if prior is not None:
            return {"state": "duplicate", "task_id": task_id}
        expires = due + timedelta(seconds=schedule["ttl_seconds"])
        state = "expired" if expires <= now else "pending"
        if state == "pending":
            count = connection.execute("SELECT count(*) FROM scheduled_tasks WHERE project_id = ? AND state IN ('pending','claimed','unknown')",
                                       (project,)).fetchone()[0]
            if count >= 1000:
                return {"error": "schedule_queue_full"}
        created = timestamp(now)
        connection.execute("""INSERT INTO scheduled_tasks
            (project_id, task_id, schedule_id, occurrence_ref, request_ref, schedule_revision, consent_version, host,
             due_at, expires_at, state, reason, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (project, task_id, schedule_id, occurrence_ref, run_request_reference(key, project, task_id),
             schedule["revision"], policy.consent_version, schedule["host"], timestamp(due), timestamp(expires),
             state, "expired" if state == "expired" else None, created, created))
        return {"state": "expired" if state == "expired" else "queued", "task_id": task_id}

    def _tick(self, connection, now, project_id=None):
        query, args = "SELECT * FROM schedules WHERE enabled = 1", ()
        if project_id is not None:
            query += " AND project_id = ?"
            args = (project_id,)
        active = []
        disabled = 0
        for row in list(connection.execute(query + " ORDER BY next_at, project_id, schedule_id", args)):
            policy = read_policy(connection, row["project_id"])
            reason = _schedule_block(connection, row, policy)
            if reason:
                _disable(connection, row, reason)
                disabled += 1
            else:
                active.append((row, policy))
        counts = self._expire(connection, now, project_id) | {"queued": 0, "expired_created": 0, "duplicate": 0,
                                                             "coalesced": 0, "disabled": disabled}
        for row, policy in active:
            project, identity = row["project_id"], row["schedule_id"]
            if row["trigger_kind"] != "timer" or row["next_at"] is None or row["next_at"] > timestamp(now):
                continue
            due = _date(row["next_at"])
            interval = row["interval_seconds"]
            skipped = 0
            if interval is not None:
                period = timedelta(seconds=interval)
                skipped = (now - due) // period
                due += period * skipped
                next_at = timestamp(due + period)
            else:
                next_at = None
            outstanding = connection.execute("""SELECT 1 FROM scheduled_tasks WHERE project_id = ? AND schedule_id = ?
                                               AND state IN ('pending','claimed','unknown') LIMIT 1""", (project, identity)).fetchone()
            if outstanding:
                skipped += 1
            else:
                result = self._enqueue(connection, row, policy, timestamp(due), due, now)
                if "error" in result:
                    skipped += 1
                else:
                    counts["expired_created" if result["state"] == "expired" else result["state"]] += 1
            connection.execute("UPDATE schedules SET next_at = ?, skipped = skipped + ? WHERE project_id = ? AND schedule_id = ?",
                               (next_at, skipped, project, identity))
            counts["coalesced"] += skipped
        return counts

    def tick(self, *, now=None):
        try:
            with self.store.database.transaction(write=True) as connection:
                return self._tick(connection, utc_time(now))
        except StoreUnavailable:
            return {"error": "unavailable"}

    def trigger_event(self, *, project_id, workspace, schedule_id, event_id, now=None):
        if not valid_identifier(schedule_id) or not valid_identifier(event_id):
            return {"error": "invalid_context"}
        try:
            current = utc_time(now)
            with self.store.database.transaction(write=True) as connection:
                policy = bound_policy(connection, project_id, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                row = schedule_row(connection, project_id, schedule_id)
                if row is None or not row["enabled"] or row["trigger_kind"] != "event":
                    return {"error": "schedule_unavailable"}
                reason = _schedule_block(connection, row, policy)
                if reason:
                    _disable(connection, row, reason)
                    self._expire(connection, current, project_id)
                    return {"error": "schedule_unavailable"}
                self._expire(connection, current, project_id)
                return self._enqueue(connection, row, policy, event_id, current, current)
        except StoreUnavailable:
            return {"error": "unavailable"}

    @staticmethod
    def _tasks(connection, project_id, *, host=None):
        query, args = "SELECT task_id FROM scheduled_tasks WHERE project_id = ?", (project_id,)
        if host is not None:
            query += " AND host = ? AND state = 'pending'"
            args += (host,)
        query += " ORDER BY due_at " + ("ASC" if host is not None else "DESC") + ", task_id LIMIT 200"
        return [_task_view(task_row(connection, project_id, row["task_id"])) for row in connection.execute(query, args)]

    def list(self, *, project_id, workspace):
        try:
            with self.store.database.transaction() as connection:
                if bound_policy(connection, project_id, workspace) is None:
                    return {"error": "not_authorized"}
                schedules = [_schedule_view(row) for row in connection.execute("SELECT * FROM schedules WHERE project_id = ? ORDER BY schedule_id",
                                                                              (project_id,))]
                return {"state": "indexed", "schedules": schedules, "tasks": self._tasks(connection, project_id)}
        except StoreUnavailable:
            return {"error": "unavailable"}

    def inbox(self, *, project_id, workspace, host, now=None):
        if host not in HOSTS:
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                if bound_policy(connection, project_id, workspace) is None:
                    return {"error": "not_authorized"}
                self._tick(connection, utc_time(now), project_id)
                return {"state": "inbox", "tasks": self._tasks(connection, project_id, host=host)}
        except StoreUnavailable:
            return {"error": "unavailable"}

    def _claim_ticket(self, key, row):
        return reference(key, "once-schedule-claim-v1", row["project_id"], row["task_id"], row["claim_ref"],
                         row["schedule_revision"], row["consent_version"], row["lease_until"])

    def _claim_view(self, key, row):
        return _task_view(row) | {"ticket": self._claim_ticket(key, row), "request_id": row["task_id"]}

    def claim(self, *, project_id, workspace, task_id, host, consumer_id, lease_seconds=300, now=None):
        if (not valid_reference(task_id) or host not in HOSTS or not valid_identifier(consumer_id)
                or not _integer(lease_seconds, 1, 3600)):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = bound_policy(connection, project_id, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                current = utc_time(now)
                self._expire(connection, current, project_id)
                row = task_row(connection, project_id, task_id)
                if row is None or row["host"] != host:
                    return {"error": "unknown_task"}
                if not current_schedule(row, policy):
                    return {"error": "task_unavailable"}
                schedule = schedule_row(connection, project_id, row["schedule_id"])
                reason = _schedule_block(connection, schedule, policy)
                if reason:
                    _disable(connection, schedule, reason)
                    self._expire(connection, current, project_id)
                    return {"error": "stale_schedule"}
                key = self.store.keys.read(policy.key_ref)
                claim_ref = reference(key, "once-schedule-consumer-v1", project_id, task_id, consumer_id)
                if row["state"] == "claimed":
                    return self._claim_view(key, row) if row["claim_ref"] == claim_ref else {"error": "already_claimed"}
                if row["state"] != "pending" or row["due_at"] > timestamp(current):
                    return {"error": "task_unavailable", "state": row["state"]}
                if row["task_kind"] == "reuse_flag":
                    checked = self.publication.active_in_transaction(connection, project_id=project_id, capability_id=row["capability_id"],
                               version=row["version"], workspace=workspace, manifest_digest=row["manifest_digest"], now=current)
                    if "error" in checked:
                        _update_task(connection, row, current, "cancelled", "capability_changed")
                        return {"error": "stale_schedule"}
                lease_until = timestamp(min(current + timedelta(seconds=lease_seconds), _date(row["expires_at"])))
                connection.execute("""UPDATE scheduled_tasks SET state = 'claimed', claim_ref = ?, lease_until = ?, updated_at = ?
                                      WHERE project_id = ? AND task_id = ?""",
                                   (claim_ref, lease_until, timestamp(current), project_id, task_id))
                return self._claim_view(key, task_row(connection, project_id, task_id))
        except StoreUnavailable:
            return {"error": "unavailable"}

    def _verified_run(self, connection, task, run_id):
        if not valid_reference(run_id):
            return False
        run = connection.execute("SELECT * FROM runs WHERE project_id = ? AND run_id = ?", (task["project_id"], run_id)).fetchone()
        return (run is not None and run["state"] == "succeeded" and run["request_ref"] == task["request_ref"]
                and run["input_digest"] == task["input_digest"] and run["version"] == task["version"]
                and run["manifest_digest"] == task["manifest_digest"])

    def complete(self, *, project_id, workspace, task_id, ticket, outcome, run_id=None, now=None):
        if (not valid_reference(task_id) or not valid_reference(ticket)
                or outcome not in ("reviewed", "succeeded", "needs_input", "no_match", "failed")):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = bound_policy(connection, project_id, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                current = utc_time(now)
                self._expire(connection, current, project_id)
                row = task_row(connection, project_id, task_id)
                if row is None or not row["claim_ref"]:
                    return {"error": "unknown_task"}
                key = self.store.keys.read(policy.key_ref)
                if not hmac.compare_digest(ticket, self._claim_ticket(key, row)):
                    return {"error": "invalid_ticket"}
                if row["state"] == "completed":
                    return _task_view(row) if row["outcome"] == outcome and row["run_id"] == run_id else {"error": "result_conflict"}
                if not current_schedule(row, policy):
                    return {"error": "task_unavailable"}
                late = row["state"] == "unknown" and row["reason"] == "claim_expired"
                if row["state"] != "claimed" and not (late and outcome == "succeeded"):
                    return {"error": "claim_expired" if late else "task_unavailable"}
                if outcome == "succeeded":
                    if row["task_kind"] != "reuse_flag" or not self._verified_run(connection, row, run_id):
                        return {"error": "verification_required"}
                elif run_id is not None or (row["task_kind"] == "reuse_flag" and outcome == "reviewed"):
                    return {"error": "invalid_result"}
                elif row["task_kind"] == "reuse_flag":
                    run = connection.execute("SELECT state FROM runs WHERE project_id = ? AND request_ref = ?",
                                             (project_id, row["request_ref"])).fetchone()
                    if run is not None and run["state"] in ("applying", "unknown", "succeeded"):
                        return {"error": "verification_required"}
                return _task_view(_update_task(connection, row, current, "completed", outcome=outcome, run_id=run_id))
        except StoreUnavailable:
            return {"error": "unavailable"}

    def set_enabled(self, *, project_id, workspace, schedule_id, enabled, expected_revision, now=None):
        if not valid_identifier(schedule_id) or type(enabled) is not bool or not _integer(expected_revision, 1, 2 ** 63 - 1):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = bound_policy(connection, project_id, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                row = schedule_row(connection, project_id, schedule_id)
                if row is None:
                    return {"error": "unknown_schedule"}
                if row["revision"] != expected_revision:
                    return {"error": "conflict"}
                if enabled and _schedule_block(connection, row, policy):
                    return {"error": "stale_schedule"}
                if bool(row["enabled"]) != enabled:
                    connection.execute("""UPDATE schedules SET enabled = ?, revision = revision + 1, disabled_reason = ?
                                          WHERE project_id = ? AND schedule_id = ?""",
                                       (int(enabled), None if enabled else "user_paused", project_id, schedule_id))
                    self._expire(connection, utc_time(now), project_id)
                return {"state": "enabled" if enabled else "paused"} | _schedule_view(schedule_row(connection, project_id, schedule_id))
        except StoreUnavailable:
            return {"error": "unavailable"}

    def cancel_task(self, *, project_id, workspace, task_id, now=None):
        if not valid_reference(task_id):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                if bound_policy(connection, project_id, workspace) is None:
                    return {"error": "not_authorized"}
                row = task_row(connection, project_id, task_id)
                if row is None:
                    return {"error": "unknown_task"}
                if row["state"] == "cancelled":
                    return _task_view(row)
                if row["state"] not in ("pending", "claimed", "unknown"):
                    return {"error": "task_unavailable"}
                reason = "user_cancelled" if row["state"] == "pending" else "result_unconfirmed"
                return _task_view(_update_task(connection, row, utc_time(now), "cancelled", reason))
        except StoreUnavailable:
            return {"error": "unavailable"}

"""调度待办与真实运行的事务内共享检查。"""

import hashlib
import hmac

from once.domain.canonical import canonical_bytes
from once.store.evidence import timestamp


def reference(key, *parts):
    return hmac.new(key, canonical_bytes(list(parts)), hashlib.sha256).hexdigest()


def run_request_reference(key, project_id, request_id):
    return reference(key, "once-run-request-v1", project_id, request_id)


def schedule_row(connection, project_id, schedule_id):
    return connection.execute("SELECT * FROM schedules WHERE project_id = ? AND schedule_id = ?",
                              (project_id, schedule_id)).fetchone()


_JOIN = """SELECT t.*, s.task_kind, s.task_json, s.input_digest, s.capability_id, s.version, s.manifest_digest,
                  s.enabled AS schedule_enabled, s.revision AS current_revision,
                  s.consent_version AS schedule_consent
             FROM scheduled_tasks t JOIN schedules s
               ON s.project_id = t.project_id AND s.schedule_id = t.schedule_id"""


def task_row(connection, project_id, task_id):
    return connection.execute(_JOIN + " WHERE t.project_id = ? AND t.task_id = ?", (project_id, task_id)).fetchone()


def request_task(connection, project_id, request_ref):
    return connection.execute(_JOIN + " WHERE t.project_id = ? AND t.request_ref = ?", (project_id, request_ref)).fetchone()


def current_schedule(row, policy):
    return (policy is not None and policy.mode != "off" and bool(row["schedule_enabled"])
            and row["schedule_revision"] == row["current_revision"]
            and row["consent_version"] == row["schedule_consent"] == policy.consent_version
            and (row["task_kind"] != "review_tasks" or policy.can_learn))


def scheduled_plan_error(connection, policy, request_ref, input_digest, version, manifest_digest, now):
    task = request_task(connection, policy.project_id, request_ref)
    if task is None:
        return None
    current = timestamp(now)
    if (not current_schedule(task, policy) or task["state"] != "claimed" or not task["lease_until"]
            or task["lease_until"] <= current or task["expires_at"] <= current):
        return "scheduled_task_unavailable"
    if (task["task_kind"] != "reuse_flag" or task["input_digest"] != input_digest
            or task["version"] != version or task["manifest_digest"] != manifest_digest):
        return "scheduled_task_mismatch"
    return None

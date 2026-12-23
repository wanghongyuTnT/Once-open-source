"""Turn-bound preflight and check receipts for host-owned workflow reuse."""

import hashlib
import hmac
import json
import os
from pathlib import Path
import stat

from once.domain.events import valid_reference
from once.procedures.commands import BY_CODE
from once.store.events import workspace_policy
from once.store.evidence import timestamp
from once.store.scheduled import reference


def _file_digest(directory, path):
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("anchor_unavailable")
    descriptor = os.dup(directory)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        file = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
        with os.fdopen(file, "rb") as stream:
            before = os.fstat(stream.fileno())
            limit = 1024 * 1024
            if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
                raise ValueError("anchor_unavailable")
            content = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            if len(content) > limit or before.st_ctime_ns != after.st_ctime_ns:
                raise ValueError("anchor_unavailable")
            return before.st_dev, before.st_ino, hashlib.sha256(content).hexdigest()
    finally:
        os.close(descriptor)


def _snapshot(connection, policy, key, item):
    scope = Path(policy.scope)
    directory = os.open(scope, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        paths = sorted({step["anchor"] for step in item["steps"] if "anchor" in step})
        for path in paths:
            if workspace_policy(connection, (scope / path).parent) != policy:
                raise ValueError("anchor_unavailable")
        anchors = [(path, _file_digest(directory, path)) for path in paths]
        current = scope.stat()
        root = (info.st_dev, info.st_ino)
        if root != (current.st_dev, current.st_ino) or scope.resolve(strict=True) != scope:
            raise ValueError("workspace_changed")
        return reference(key, "once-workflow-root-v1", root), reference(key, "once-workflow-anchors-v1", anchors)
    finally:
        os.close(directory)


def selected_reuse(connection, watch):
    selected = connection.execute("SELECT * FROM workflow_reuse WHERE project_id = ? AND request_id = ?",
                                  (watch["project_id"], watch["request_id"])).fetchone()
    if selected is None:
        return None, None
    workflow = connection.execute("""SELECT * FROM workflows WHERE project_id = ? AND workflow_id = ?
        AND state = 'ready' AND revision = ?""",
                                  (selected["project_id"], selected["workflow_id"], selected["revision"])).fetchone()
    return selected, workflow


def _save(connection, selected, plan):
    connection.execute("UPDATE workflow_reuse SET plan_json = ? WHERE project_id = ? AND request_id = ?",
                       (json.dumps(plan), selected["project_id"], selected["request_id"]))


def _check_key(step):
    return tuple(step["argv"]), step.get("cwd", ".")


def act(connection, policy, key, selected, item, action, body, observations):
    plan = json.loads(selected["plan_json"]) if selected["plan_json"] is not None else None
    if action == "plan" and plan is not None and plan["state"] != "planned":
        return {"error": "reuse_closed"}
    if action != "plan":
        fields = {"ticket", "approved", "preconditions"} if action == "confirm" else {"ticket"}
        if (type(body) is not dict or set(body) != fields or not valid_reference(body["ticket"])
                or plan is None or not hmac.compare_digest(plan["ticket"], body["ticket"])):
            return {"error": "invalid_ticket"}
        if action == "cancel":
            plan["state"] = "cancelled"
            _save(connection, selected, plan)
            return {"state": "cancelled"}
        if plan["state"] == "cancelled":
            return {"state": "cancelled", "verification": "reuse_closed"} if action == "status" else {"error": "reuse_closed"}
    try:
        root, anchors = _snapshot(connection, policy, key, item)
    except (OSError, ValueError):
        return {"error": "workspace_changed"}
    latest = observations[-1]["sequence"] if observations else 0
    if action == "plan":
        if any("anchor" not in step for step in item["steps"] if step["action"] == "edit"):
            return {"error": "edit_anchor_required"}
        ticket = reference(key, "once-workflow-reuse-v1", selected["request_id"], selected["workflow_id"],
                           selected["revision"], policy.consent_version, root, anchors, latest)
        _save(connection, selected, {"state": "planned", "ticket": ticket, "root": root, "anchors": anchors})
        return {"state": "planned", "ticket": ticket, "workflow": item}
    if root != plan["root"] or action == "confirm" and plan["state"] == "planned" and anchors != plan["anchors"]:
        return {"error": "workspace_changed"}
    if action == "confirm":
        conditions = body["preconditions"]
        if (body["approved"] is not True or type(conditions) is not list
                or any(type(value) is not str for value in conditions)
                or sorted(conditions) != sorted(item["preconditions"])):
            return {"error": "approval_required"}
        if plan["state"] not in ("planned", "confirmed", "checks_verified"):
            return {"error": "reuse_closed"}
        if plan["state"] == "planned":
            plan.update(state="confirmed", after=latest, checks=[])
            _save(connection, selected, plan)
        return {"state": "confirmed"}
    result = _verification(item, plan, observations, anchors)
    if action == "status":
        return {"state": plan["state"], "verification": result.get("error", result.get("state"))}
    if result.get("state") == "checks_verified":
        plan["state"] = "checks_verified"
        _save(connection, selected, plan)
    return result


def _verification(item, plan, observations, anchors):
    if plan["state"] not in ("confirmed", "checks_verified"):
        return {"error": "approval_required"}
    expected = [_check_key(step) for step in item["steps"] if step["action"] == "verify"]
    checks = plan["checks"]
    if [_check_key(check) for check in checks] != expected or plan.get("checked_anchors") != anchors:
        return {"error": "checks_unverified"}
    sequences = {row["event_id"]: row["sequence"] for row in observations}
    order = [sequences.get(check["event_id"], 0) for check in checks]
    if order != sorted(set(order)) or order[0] <= plan["after"]:
        return {"error": "checks_unverified"}
    if any(row["sequence"] > order[-1] and (row["failed"] or row["tool_kind"] == "patch"
              or row["step_id"] is not None and row["outcome"] not in ("host_success", "reported_success"))
           for row in observations):
        return {"error": "checks_unverified"}
    return {"state": "checks_verified", "checks": [{"event_id": check["event_id"], "result": check["result"]}
                                                   for check in checks]}


def record_feedback(connection, selected, outcome, event_id, now):
    project, request = selected["project_id"], selected["request_id"]
    connection.execute("""INSERT INTO workflow_feedback
        SELECT ?, ?, ?, ?, host, ?, ?, ? FROM events WHERE project_id = ? AND event_id = ?
        ON CONFLICT(project_id, request_id) DO NOTHING""",
                       (project, request, selected["workflow_id"], selected["revision"],
                        outcome, event_id, timestamp(now), project, request))


def finish_feedback(connection, policy, key, watch, observations, now, item_loader, available):
    selected, workflow = selected_reuse(connection, watch)
    if workflow is None or selected["plan_json"] is None or not available(workflow):
        return
    plan = json.loads(selected["plan_json"])
    if plan["state"] not in ("confirmed", "checks_verified"):
        return
    result = act(connection, policy, key, selected, item_loader(workflow), "verify",
                 {"ticket": plan["ticket"]}, observations)
    if result.get("state") == "checks_verified":
        record_feedback(connection, selected, "passed", result["checks"][-1]["event_id"], now)
        return
    document = json.loads(workflow["proposal_json"])
    remaining = {_check_key(step): step.get("check_fingerprint", workflow["fingerprint"])
                 for step in document["steps"] if step["action"] == "verify"}
    for row in reversed(observations):
        spec = BY_CODE.get(row["step_id"])
        observed = (tuple(spec[0]), row["workdir"]) if spec else None
        if row["sequence"] > plan["after"] and observed in remaining:
            fingerprint = remaining.pop(observed)
            if row["outcome"] == "failed" and row["fingerprint"] == fingerprint:
                record_feedback(connection, selected, "failed", row["event_id"], now)
                return


def observe_check(connection, policy, key, watch, event_id, item_loader):
    selected, workflow = selected_reuse(connection, watch)
    if workflow is None:
        return
    plan = json.loads(selected["plan_json"]) if selected["plan_json"] is not None else None
    if plan is None or plan["state"] not in ("confirmed", "checks_verified"):
        return
    row = connection.execute("""SELECT * FROM procedure_observations WHERE project_id = ? AND event_id = ?""",
                             (policy.project_id, event_id)).fetchone()
    if row is None or row["step_id"] not in BY_CODE:
        return
    item = item_loader(workflow)
    expected = [_check_key(step) for step in item["steps"] if step["action"] == "verify"]
    fingerprints = {_check_key(step): step.get("check_fingerprint", workflow["fingerprint"])
                    for step in item["steps"] if step["action"] == "verify"}
    argv = list(BY_CODE[row["step_id"]][0])
    observed_key = (tuple(argv), row["workdir"])
    if observed_key not in fingerprints and row["outcome"] in ("host_success", "reported_success"):
        # An additional successful check cannot replace the required checks.
        # The final snapshot still has to match the required check's snapshot.
        return
    plan["state"] = "confirmed"
    try:
        root, anchors = _snapshot(connection, policy, key, item)
    except (OSError, ValueError):
        root = anchors = None
    if (root != plan["root"] or row["fingerprint"] != fingerprints.get(observed_key)
            or row["outcome"] not in ("host_success", "reported_success")):
        plan.update(checks=[], checked_anchors=None)
    else:
        checks = plan["checks"] if plan.get("checked_anchors") == anchors else []
        observed = {"event_id": event_id, "argv": argv, "result": row["outcome"], "cwd": row["workdir"]}
        if len(checks) < len(expected) and observed_key == expected[len(checks)]:
            checks.append(observed)
        elif observed_key == expected[0]:
            checks = [observed]
        else:
            checks = []
        plan.update(checks=checks, checked_anchors=anchors)
    _save(connection, selected, plan)

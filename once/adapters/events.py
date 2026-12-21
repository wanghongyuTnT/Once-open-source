"""宿主观察共享的最小字段、匿名引用与事件边界。"""

import hashlib
import hmac
import json

from once.domain.events import valid_identifier, valid_project_key


def _valid_text(value: object) -> bool:
    if type(value) is not str or len(value) > 256 or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _reference(key: bytes, identity: list) -> str:
    message = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def normalize_hook(payload, *, project_id, authorized, project_key, delivery_id, host, hook_kinds, tool_types,
                   native_tool_delivery=False):
    if authorized is not True:
        return {"error": "not_authorized"}
    if (not valid_identifier(project_id) or not valid_identifier(delivery_id)
            or not valid_project_key(project_key)):
        return {"error": "invalid_context"}
    if not isinstance(payload, dict):
        return {"error": "invalid_event"}
    event_name = dict.get(payload, "hook_event_name")
    session_id = dict.get(payload, "session_id")
    if not _valid_text(event_name) or not _valid_text(session_id):
        return {"error": "invalid_event"}
    kind = hook_kinds.get(event_name)
    if kind is None:
        return {"error": "unsupported_event"}
    tool = None
    if kind == "tool_finished":
        tool_name = dict.get(payload, "tool_name")
        if not _valid_text(tool_name):
            return {"error": "invalid_event"}
        tool = tool_types.get(tool_name, "other")
        if native_tool_delivery:
            native_id = dict.get(payload, "tool_use_id")
            if not _valid_text(native_id):
                return {"error": "invalid_event"}
            delivery_id = _reference(project_key, ["once-host-tool-v1", host, event_name, native_id])
    identity = [1, project_id, host, session_id]
    return {"schema_version": 1, "project_id": project_id, "host": host,
            "session_ref": _reference(project_key, identity),
            "event_id": _reference(project_key, identity + [kind, delivery_id]),
            "kind": kind, "tool": tool, "status": "observed"}

"""已最小化事件的共享校验。"""

import re


EVENT_FIELDS = (
    "schema_version", "project_id", "host", "session_ref", "event_id", "kind", "tool", "status",
)
EVENT_SOURCES = ("live", "history", "replay")
HOSTS = ("codex", "claude-code")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,80}")
_REFERENCE = re.compile(r"[0-9a-f]{64}")


def valid_identifier(value: object) -> bool:
    return type(value) is str and _IDENTIFIER.fullmatch(value) is not None


def valid_reference(value: object) -> bool:
    return type(value) is str and _REFERENCE.fullmatch(value) is not None


def valid_project_key(value: object) -> bool:
    return type(value) is bytes and len(value) == 32


def valid_minimal_event(event: object, project_id: str) -> bool:
    if type(event) is not dict or set(event) != set(EVENT_FIELDS):
        return False
    if (not valid_identifier(project_id) or type(event["project_id"]) is not str
            or event["project_id"] != project_id
            or type(event["schema_version"]) is not int or event["schema_version"] != 1
            or type(event["host"]) is not str or event["host"] not in HOSTS
            or type(event["status"]) is not str or event["status"] != "observed"
            or not valid_reference(event["session_ref"]) or not valid_reference(event["event_id"])):
        return False
    kind, tool = event["kind"], event["tool"]
    if type(kind) is not str:
        return False
    if kind == "tool_finished":
        return type(tool) is str and tool in ("shell", "patch", "other")
    return kind in ("request", "checkpoint") and tool is None

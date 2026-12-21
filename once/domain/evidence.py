"""授权证据的首版结构化白名单。"""

import hashlib
import hmac
import json
import re

from once.domain.events import valid_identifier
from once.domain.flags import valid_module


_INTENTS = ("add_boolean_flag", "diagnose_build", "fix_bug", "other")
_MODULE = re.compile(r"[a-z][a-z0-9_-]{0,39}")
_EVENT_KINDS = {
    "goal_summary": ("request",),
    "structural_change": ("tool_finished", "checkpoint"),
    "tool_exit": ("tool_finished",),
    "check_result": ("tool_finished", "checkpoint"),
    "user_teaching": ("request",),
    "project_teaching": ("request",),
    "exclusion": ("request", "tool_finished", "checkpoint"),
}
_PROVENANCE = {
    "goal_summary": ("user", "selected_export"),
    "structural_change": ("user", "selected_export", "tool_observation", "project_check"),
    "tool_exit": ("selected_export", "tool_observation", "project_check"),
    "check_result": ("user", "selected_export", "tool_observation", "project_check"),
    "user_teaching": ("user", "selected_export"),
    "project_teaching": ("user",),
    "exclusion": ("user", "selected_export"),
}


def _choice(value: object, choices: tuple) -> bool:
    return type(value) is str and value in choices


def _module(value: object) -> bool:
    return type(value) is str and _MODULE.fullmatch(value) is not None


def _count(value: object, *, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= 1_000_000


def _task_ref(key: bytes, session_ref: str, label: str) -> str:
    message = json.dumps(["once-task-v1", session_ref, label], separators=(",", ":")).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def _goal(value: dict, key: bytes, session_ref: str) -> dict | None:
    if set(value) != {"intent", "task"} or not _choice(value["intent"], _INTENTS) or not valid_identifier(value["task"]):
        return None
    return {"intent": value["intent"], "task_ref": _task_ref(key, session_ref, value["task"])}


def _structural_change(value: dict) -> dict | None:
    required = {"operation", "resource", "count"}
    optional = {"module", "value_type", "observed_value"}
    if not required <= set(value) <= required | optional:
        return None
    if (not _choice(value["operation"], ("add", "modify", "delete", "inspect"))
            or not _choice(value["resource"], ("registry", "generated", "test", "log", "source", "config", "other"))
            or not _count(value["count"])):
        return None
    if "module" in value and not _module(value["module"]):
        return None
    if "value_type" in value and not _choice(value["value_type"], ("boolean", "number", "text", "unknown")):
        return None
    if "observed_value" in value and (value.get("value_type") != "boolean" or type(value["observed_value"]) is not bool):
        return None
    return dict(value)


def _teaching(value: dict, key: bytes, session_ref: str) -> dict | None:
    if (set(value) != {"task", "module", "parameter", "value", "explicit_wins"}
            or not valid_identifier(value["task"]) or not _module(value["module"])
            or value["parameter"] != "boolean_default" or type(value["value"]) is not bool
            or type(value["explicit_wins"]) is not bool):
        return None
    return {"task_ref": _task_ref(key, session_ref, value["task"]), "module": value["module"],
            "parameter": "boolean_default", "value": value["value"], "explicit_wins": value["explicit_wins"]}


def sanitize_evidence(kind: str, value: object, provenance: str, *, event_kind: str,
                      session_ref: str, key: bytes) -> dict | None:
    if (type(kind) is not str or kind not in _EVENT_KINDS or event_kind not in _EVENT_KINDS[kind]
            or not _choice(provenance, _PROVENANCE[kind]) or type(value) is not dict):
        return None
    if event_kind == "checkpoint" and kind in ("structural_change", "check_result") and provenance != "project_check":
        return None
    if kind == "goal_summary":
        return _goal(value, key, session_ref)
    if kind == "structural_change":
        return _structural_change(value)
    if kind == "user_teaching":
        return _teaching(value, key, session_ref)
    if kind == "project_teaching":
        if (set(value) == {"module", "parameter", "value", "explicit_wins"}
                and valid_module(value["module"]) and value["parameter"] == "boolean_default"
                and type(value["value"]) is bool and value["explicit_wins"] is True):
            return dict(value)
        return None
    if kind == "tool_exit":
        if set(value) == {"exit_code"} and type(value["exit_code"]) is int and -255 <= value["exit_code"] <= 65535:
            return dict(value)
    elif kind == "check_result":
        if (set(value) == {"outcome", "checks", "independent"}
                and _choice(value["outcome"], ("passed", "failed", "unknown"))
                and _count(value["checks"], minimum=1) and type(value["independent"]) is bool):
            return dict(value)
    elif kind == "exclusion":
        if set(value) == {"reason"} and _choice(value["reason"], ("temporary_workaround", "wrong_path",
                                                               "task_rejected", "other")):
            return dict(value)
    return None

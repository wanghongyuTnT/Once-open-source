"""各宿主共用的授权先行、短路径投递。"""

from pathlib import Path
import uuid

from once.domain.canonical import strict_loads
from once.store import EventStore, StoreUnavailable
from once.store.queue import EventQueue
from once.store.scheduled import reference


MAX_INPUT_BYTES = 1024 * 1024


def capture(queue, payload, context, normalizer, *, delivery_id=None):
    policy = context.policy
    delivery_id = uuid.uuid4().hex if delivery_id is None else delivery_id
    event = normalizer(payload, project_id=policy.project_id, authorized=policy.can_collect,
                       project_key=context.key, delivery_id=delivery_id)
    if "error" in event:
        if event["error"] == "invalid_event" and policy.can_collect:
            queue.note_unattributed_loss(policy.project_id, key_ref=policy.key_ref)
        return event
    if event["host"] != "codex":
        delivery_id = event["host"] + "-" + event["event_id"]
    result = queue.enqueue(event, project_id=policy.project_id, consent_version=policy.consent_version,
                           delivery_id=delivery_id)
    if result.get("error") == "unavailable":
        queue.note_unattributed_loss(policy.project_id, key_ref=policy.key_ref)
    return result


def _codex_delivery(payload, key):
    if type(payload) is not dict:
        return None
    event = payload.get("hook_event_name")
    if event not in ("UserPromptSubmit", "PostToolUse"):
        return None
    identifiers = [payload.get("session_id"), payload.get("turn_id")]
    if event == "PostToolUse":
        identifiers.append(payload.get("tool_use_id"))
    if any(type(value) is not str or not 0 < len(value) <= 256 or not value.strip() for value in identifiers):
        return None
    try:
        if event == "UserPromptSubmit":
            return reference(key, "once-codex-request-delivery-v1", *identifiers)
        return reference(key, "once-codex-delivery-v1", event, *identifiers)
    except (UnicodeError, ValueError):
        return None


def observe(stream, data_directory, directory, normalizer, *, check_payload_cwd=False):
    try:
        store = EventStore(data_directory, timeout=0.05, create=False)
        context = store.find_context(directory)
    except StoreUnavailable:
        return {"error": "unavailable"}
    if context is None:
        return {"error": "not_authorized"}
    queue = EventQueue(store)
    try:
        raw = stream.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("input_too_large")
        payload = strict_loads(raw)
    except (ValueError, OSError, RecursionError):
        queue.note_unattributed_loss(context.policy.project_id, key_ref=context.policy.key_ref)
        return {"error": "invalid_event"}
    if check_payload_cwd or (type(payload) is dict and "cwd" in payload):
        claimed = payload.get("cwd") if type(payload) is dict else None
        if type(claimed) is not str or not claimed or len(claimed) > 4096:
            queue.note_unattributed_loss(context.policy.project_id, key_ref=context.policy.key_ref)
            return {"error": "invalid_event"}
        try:
            path = Path(claimed)
            if not path.is_absolute():
                return {"error": "scope_mismatch"}
            if path != Path(directory):
                narrowed = store.find_context(path)
                if narrowed is None or narrowed.policy != context.policy:
                    return {"error": "scope_mismatch"}
        except (TypeError, ValueError, OSError, StoreUnavailable):
            return {"error": "scope_mismatch"}
    delivery = None if check_payload_cwd else _codex_delivery(payload, context.key)
    result = capture(queue, payload, context, normalizer, delivery_id=delivery)
    if ("error" not in result and (payload.get("hook_event_name") in ("UserPromptSubmit", "Stop")
            or (context.policy.can_learn
                and payload.get("hook_event_name") in ("PostToolUse", "PostToolUseFailure")))):
        from once.adapters.daily import DailyService
        hint = DailyService(store).handle(context=context, payload=payload, event_id=result["event_id"], workspace=directory)
        if hint:
            result["hook_context"] = hint
            if payload.get("hook_event_name") == "PostToolUse":
                result["hook_event"] = "PostToolUse"
    return result


def prompt_hook_output(result):
    if result and result.get("hook_context"):
        return {"hookSpecificOutput": {"hookEventName": result.get("hook_event", "UserPromptSubmit"),
                                       "additionalContext": result["hook_context"]}}
    return {}

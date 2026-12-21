"""显式导入有版本的宿主 Hook 导出档案。"""

from collections import Counter
import hashlib
import hmac
import json
import os
import stat

from once.adapters.claude.events import normalize_event as normalize_claude
from once.adapters.codex.events import normalize_event as normalize_codex
from once.domain.events import valid_identifier
from once.store import StoreUnavailable
from once.store.events import collection_allowed, utc_now
from once.store.queue import EventQueue


_FORMATS = {"once.codex.hook-export": ("codex", normalize_codex),
            "once.claude-code.hook-export": ("claude-code", normalize_claude)}
_MAX_LINE_BYTES = 1024 * 1024


def _lines(stream):
    while True:
        line = stream.readline(_MAX_LINE_BYTES + 1)
        if not line:
            return
        if len(line) > _MAX_LINE_BYTES:
            while line and not line.endswith(b"\n"):
                line = stream.readline(_MAX_LINE_BYTES + 1)
            yield None, "too_large"
            continue
        try:
            yield json.loads(line.decode("utf-8")), None
        except (ValueError, RecursionError):
            yield None, "invalid_json"


def _header_error(header: object, project_id: str) -> str | None:
    if (type(header) is not dict or type(header.get("format")) is not str or header["format"] not in _FORMATS
            or type(header.get("version")) is not int or header["version"] != 1
            or not valid_identifier(header.get("export_id"))):
        return "unsupported_format"
    if header.get("project_id") != project_id:
        return "scope_mismatch"
    return None


def _record(store, context, item: object, normalizer) -> dict:
    if type(item) is not dict or not valid_identifier(item.get("record_id")) or "payload" not in item:
        return {"error": "invalid_record"}
    # 记录 ID 由导出方稳定生成，导出批次变化时仍沿用。
    delivery_id = "history-" + hashlib.sha256(item["record_id"].encode("ascii")).hexdigest()
    policy = context.policy
    event = normalizer(item["payload"], project_id=policy.project_id, authorized=policy.can_collect,
                            project_key=context.key, delivery_id=delivery_id)
    if "error" in event:
        return event
    return store.record_event(event, project_id=policy.project_id,
                              consent_version=policy.consent_version, source="history")


def _begin_receipt(store, context, export_id: str, host: str) -> tuple[str, int] | None:
    policy = context.policy
    prefix = "once-history-v1:" if host == "codex" else "once-history-claude-code-v1:"
    export_ref = hmac.new(context.key, (prefix + export_id).encode("ascii"), hashlib.sha256).hexdigest()
    with store.database.transaction(write=True) as connection:
        if not collection_allowed(connection, policy.project_id, policy.consent_version):
            return None
        connection.execute(
            """INSERT INTO history_imports VALUES (?, ?, 0, 1, 1, ?)
               ON CONFLICT (project_id, export_ref) DO UPDATE SET
                 incomplete = 1, attempt = attempt + 1, updated_at = excluded.updated_at""",
            (policy.project_id, export_ref, utc_now()),
        )
        attempt = connection.execute("SELECT attempt FROM history_imports WHERE project_id = ? AND export_ref = ?",
                                     (policy.project_id, export_ref)).fetchone()[0]
        return export_ref, attempt


def _finish_receipt(store, context, receipt: tuple[str, int], report: dict) -> None:
    policy = context.policy
    export_ref, attempt = receipt
    with store.database.transaction(write=True) as connection:
        if collection_allowed(connection, policy.project_id, policy.consent_version):
            connection.execute(
                """UPDATE history_imports SET rejected_count = ?, incomplete = ?, updated_at = ?
                   WHERE project_id = ? AND export_ref = ? AND attempt = ?""",
                (report["rejected"], int(report["state"] == "partial"), utc_now(),
                 policy.project_id, export_ref, attempt),
            )


def _import_stream(store, context, stream) -> dict:
    lines = _lines(stream)
    first = next(lines, None)
    if first is None or first[1] is not None:
        return {"error": "unsupported_format"}
    header = first[0]
    policy = context.policy
    problem = _header_error(header, policy.project_id)
    if problem:
        return {"error": problem}
    host, normalizer = _FORMATS[header["format"]]
    try:
        receipt = _begin_receipt(store, context, header["export_id"], host)
    except StoreUnavailable:
        return {"error": "unavailable"}
    if receipt is None:
        return {"error": "not_authorized"}

    report = {"state": "completed", "records": 0, "recorded": 0, "duplicate": 0, "rejected": 0}
    reasons = Counter()
    try:
        while True:
            current = store.get_project(policy.project_id)
            if current is None or not current.can_collect or current.consent_version != policy.consent_version:
                report["error"] = "not_authorized"
                break
            entry = next(lines, None)
            if entry is None:
                break
            report["records"] += 1
            item, error = entry
            result = {"error": error} if error else _record(store, context, item, normalizer)
            if "error" in result:
                reason = result["error"]
                report["rejected"] += 1
                reasons[reason] += 1
                if reason in ("not_authorized", "unavailable"):
                    report["error"] = reason
                    break
            else:
                report[result["state"]] += 1
    except StoreUnavailable:
        report["error"] = "unavailable"
    except OSError:
        report["error"] = "unreadable"
    if report["rejected"] or "error" in report:
        report["state"] = "partial"
    report["reasons"] = dict(reasons)
    try:
        _finish_receipt(store, context, receipt, report)
    except StoreUnavailable:
        report.update(state="partial", error="unavailable")
        EventQueue(store).note_unattributed_loss(policy.project_id, key_ref=policy.key_ref)
    return report


def import_history(store, path, *, project_id: str, workspace) -> dict:
    try:
        context = store.capture_context(project_id, workspace)
    except StoreUnavailable:
        return {"error": "unavailable"}
    if context is None:
        return {"error": "not_authorized"}
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            return {"error": "unreadable"}
        with os.fdopen(descriptor, "rb") as stream:
            return _import_stream(store, context, stream)
    except (OSError, TypeError, ValueError):
        return {"error": "unreadable"}

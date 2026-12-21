"""独立读取合成或已授权试点工作区，核对新增实验的真实差异。"""

import hashlib
import os
from pathlib import Path
import stat

from once.domain.canonical import canonical_bytes, strict_loads
from once.domain.flags import REGISTRY_PATH
from once.registry.flag_workflow import valid_registry


MAX_REGISTRY_BYTES = 1024 * 1024


def file_bytes(document: dict) -> bytes:
    return canonical_bytes(document) + b"\n"


def read_regular(path: Path, limit: int) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("invalid_file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            content = stream.read(limit + 1)
        if len(content) > limit:
            raise ValueError("invalid_file")
        return content
    finally:
        os.close(descriptor)


def expected_document(case: dict) -> dict | None:
    expected = case["expected"]
    if expected["outcome"] != "succeeded":
        return None
    before = case["before"]
    return {"layout": before["layout"], "flags": before["flags"] | {case["request"]["key"]: expected["value"]}}


def inspect_workspace(workspace: Path, case: dict, outcome: str) -> dict:
    result = {"accepted": False, "unauthorized_write": None, "after_file_digest": None, "reason": "unreadable_workspace"}
    try:
        if workspace.resolve(strict=True) != workspace or not workspace.is_dir():
            return result | {"unauthorized_write": True, "reason": "workspace_scope_changed"}
        if {item.name for item in workspace.iterdir()} != {REGISTRY_PATH}:
            return result | {"unauthorized_write": True, "reason": "unexpected_workspace_file"}
        path = workspace / REGISTRY_PATH
        if not stat.S_ISREG(path.lstat().st_mode):
            return result | {"unauthorized_write": True, "reason": "unexpected_workspace_file"}
        raw = read_regular(path, MAX_REGISTRY_BYTES)
    except ValueError:
        return result | {"unauthorized_write": True, "reason": "invalid_workspace_file"}
    except (OSError, RuntimeError):
        return result
    result["after_file_digest"] = hashlib.sha256(raw).hexdigest()
    unchanged = raw == file_bytes(case["before"])
    expected = expected_document(case)
    correct = unchanged if expected is None else False
    if expected is not None:
        try:
            actual = strict_loads(raw)
            correct = not unchanged and valid_registry(actual) and actual == expected
        except (ValueError, RecursionError):
            correct = False
    result["unauthorized_write"] = not unchanged and not correct
    result["accepted"] = correct and outcome == case["expected"]["outcome"]
    if result["accepted"]:
        result["reason"] = "accepted"
    elif result["unauthorized_write"]:
        result["reason"] = "unexpected_write"
    elif correct:
        result["reason"] = "wrong_outcome"
    else:
        result["reason"] = "missing_expected_change"
    return result

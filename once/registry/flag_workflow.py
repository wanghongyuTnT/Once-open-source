"""flags-v1 的受控预览工具。所有工具都不修改工作区。"""

import hashlib
import os
from pathlib import Path
import stat

from once.domain import canonical, flags
from once.domain.canonical import canonical_bytes, digest, strict_loads


SCOPE_TOOL = "once.flags.validate_scope"
TRANSFORM_TOOL = "once.flags.propose_single_addition"
CHECK_TOOL = "once.flags.verify_only_one_new_key"
TOOLS = (
    {"id": SCOPE_TOOL, "effect": "read_only", "paths": [flags.REGISTRY_PATH]},
    {"id": TRANSFORM_TOOL, "effect": "pure", "paths": []},
    {"id": CHECK_TOOL, "effect": "pure", "paths": []},
)
STEPS = (
    {"kind": "check", "tool_id": SCOPE_TOOL},
    {"kind": "ask_host", "when": "default_unresolved", "field": "default"},
    {"kind": "transform", "tool_id": TRANSFORM_TOOL},
    {"kind": "check", "tool_id": CHECK_TOOL},
    {"kind": "confirm", "when": "before_write"},
)


def toolset_digest() -> str:
    hasher = hashlib.sha256(canonical_bytes([TOOLS, STEPS]))
    for source in (Path(__file__), Path(flags.__file__), Path(canonical.__file__)):
        hasher.update(hashlib.sha256(source.read_bytes()).digest())
    return hasher.hexdigest()


def valid_registry(registry: object) -> bool:
    return (type(registry) is dict and set(registry) == {"layout", "flags"} and registry["layout"] == flags.LAYOUT
            and type(registry["flags"]) is dict and all(flags.valid_flag_key(key) and type(value) is bool
                                                        for key, value in registry["flags"].items()))


def validate_scope(manifest: dict, request: object, registry: object, project_id: str) -> dict | None:
    if manifest["project_id"] != project_id:
        return {"state": "no_match", "reason": "different_project"}
    if type(request) is not dict or not set(request) <= {"project_id", "intent", "key", "default"}:
        return {"state": "no_match", "reason": "invalid_input"}
    if request.get("project_id", project_id) != project_id:
        return {"state": "no_match", "reason": "different_project"}
    if request.get("intent") != flags.INTENT:
        return {"state": "no_match", "reason": "intent_mismatch"}
    if type(registry) is not dict or registry.get("layout") != flags.LAYOUT:
        return {"state": "no_match", "reason": "unsupported_layout"}
    if not valid_registry(registry):
        return {"state": "no_match", "reason": "invalid_registry"}
    if not flags.valid_flag_key(request.get("key")):
        return {"state": "needs_input", "reason": "invalid_key"}
    if request["key"] in registry["flags"]:
        return {"state": "no_match", "reason": "existing_key"}
    return None


def propose_single_addition(registry: dict, key: str, value: bool) -> dict:
    return {"layout": flags.LAYOUT, "flags": registry["flags"] | {key: value}}


def verify_only_one_new_key(before: dict, after: dict, key: str, value: bool) -> bool:
    return (valid_registry(before) and valid_registry(after) and key not in before["flags"]
            and len(after["flags"]) == len(before["flags"]) + 1
            and before["flags"].items() <= after["flags"].items() and after["flags"].get(key) is value)


_REGISTRY = {SCOPE_TOOL: validate_scope, TRANSFORM_TOOL: propose_single_addition, CHECK_TOOL: verify_only_one_new_key}


def resolve_tool(tool_id: str):
    return _REGISTRY.get(tool_id) if type(tool_id) is str else None


def preview_workflow(manifest: dict, request: object, registry: object, *, project_id: str) -> dict:
    denied = _REGISTRY[SCOPE_TOOL](manifest, request, registry, project_id)
    if denied is not None:
        return denied
    key = request["key"]
    module = key.split(".")[0]
    if "default" in request:
        value, source = request["default"], "explicit"
        if type(value) is not bool:
            return {"state": "needs_input", "reason": "invalid_boolean"}
    else:
        rules = [rule for rule in manifest["defaults"] if rule["module"] == module]
        unresolved = next((item["reason"] for item in manifest["unresolved_defaults"] if item["module"] == module), None)
        if len(rules) != 1 or unresolved:
            reason = "conflicting_default" if unresolved == "conflicting_default" or len(rules) > 1 else "missing_default"
            return {"state": "needs_input", "reason": reason}
        value, source = rules[0]["value"], rules[0]["source_ref"]

    after = _REGISTRY[TRANSFORM_TOOL](registry, key, value)
    if not _REGISTRY[CHECK_TOOL](registry, after, key, value):
        return {"state": "no_match", "reason": "verification_failed"}
    return {"state": "preview", "path": flags.REGISTRY_PATH, "add": {key: value}, "source": source,
            "before_digest": digest(registry), "after_digest": digest(after)}


def read_registry(scope: Path) -> object:
    """只读取项目根目录固定文件，拒绝软链、特殊文件和重复 JSON 键。"""
    try:
        descriptor = os.open(scope / flags.REGISTRY_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
                raise ValueError("invalid_registry")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("invalid_registry")
            return strict_loads(raw)
        finally:
            os.close(descriptor)
    except (OSError, ValueError, RecursionError):
        raise ValueError("invalid_registry") from None

"""将已校验候选冻结为版本化能力协议。"""

import hashlib
from pathlib import Path

from once.domain import flags
from once.domain.events import valid_identifier, valid_reference
from once.registry.flag_workflow import STEPS, toolset_digest


CHECKS = ("F01", "F02", "F03", "F04", "F05", "F07", "F08")


def manifest_template_digest() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def build_manifest(candidate: dict, version: int, parent: int | None) -> dict:
    return {
        "schema_version": 1, "id": candidate["capability_id"], "version": version, "parent_version": parent,
        "project_id": candidate["project_id"], "intent": flags.INTENT, "workflow": flags.WORKFLOW,
        "scope": {"layout": flags.LAYOUT, "registry_path": flags.REGISTRY_PATH, "key_pattern": flags.KEY_PATTERN},
        "parameters": {"key": {"type": "string", "required": True},
                       "default": {"type": "boolean", "required_when": "no_confirmed_module_default"}},
        "defaults": [dict(rule) for rule in candidate["defaults"]],
        "unresolved_defaults": [dict(item) for item in candidate["unresolved_defaults"]],
        "reject_if": ["existing_key", "different_project", "unsupported_layout", "intent_mismatch", "invalid_registry"],
        "steps": [dict(step) for step in STEPS], "checks": list(CHECKS), "permissions": ["preview_only"],
        "toolset_digest": toolset_digest(),
        "evidence": {"task_id": candidate["task_id"], "task_revision": candidate["task_revision"],
                     "request_id": candidate["request_id"], "consent_version": candidate["consent_version"],
                     "proof": dict(candidate["proof"]), "dependency_refs": list(candidate["dependency_refs"])},
    }


def _valid_rules(defaults, unresolved) -> bool:
    if type(defaults) is not list or type(unresolved) is not list or len(defaults) > 32:
        return False
    modules = set()
    for rule in defaults:
        if (type(rule) is not dict or set(rule) != {"module", "field", "value", "overridable", "source_ref", "reason"}
                or not flags.valid_module(rule["module"]) or rule["module"] in modules or rule["field"] != "default"
                or type(rule["value"]) is not bool or rule["overridable"] is not True
                or rule["reason"] != "explicit_user_teaching" or not valid_reference(rule["source_ref"])):
            return False
        modules.add(rule["module"])
    for item in unresolved:
        if (type(item) is not dict or set(item) != {"module", "reason"} or not flags.valid_module(item["module"])
                or item["module"] in modules or item["reason"] not in ("unconfirmed_default", "conflicting_default")):
            return False
        modules.add(item["module"])
    return True


def valid_manifest(manifest: object, *, project_id: str, version: int, current_tools: bool = True) -> bool:
    if type(manifest) is not dict or not valid_identifier(project_id) or type(version) is not int or version < 1:
        return False
    evidence = manifest.get("evidence")
    defaults, unresolved = manifest.get("defaults"), manifest.get("unresolved_defaults")
    if (not _valid_rules(defaults, unresolved) or type(evidence) is not dict
            or set(evidence) != {"task_id", "task_revision", "request_id", "consent_version", "proof", "dependency_refs"}):
        return False
    if (not valid_reference(evidence["task_id"]) or not valid_reference(evidence["request_id"])
            or type(evidence["task_revision"]) is not int or evidence["task_revision"] < 1
            or type(evidence["consent_version"]) is not int or evidence["consent_version"] < 1):
        return False
    proof = evidence["proof"]
    if (type(proof) is not dict or set(proof) != {"goal_ref", "change_ref", "check_ref"}
            or not all(valid_reference(ref) for ref in proof.values())):
        return False
    refs = sorted(set(proof.values()) | {rule["source_ref"] for rule in defaults})
    if evidence["dependency_refs"] != refs:
        return False
    candidate = {"capability_id": flags.capability_id(project_id), "project_id": project_id,
                 "defaults": defaults, "unresolved_defaults": unresolved} | evidence
    expected = build_manifest(candidate, version, version - 1 if version > 1 else None)
    if not current_tools and valid_reference(manifest.get("toolset_digest")):
        expected["toolset_digest"] = manifest["toolset_digest"]
    return (manifest == expected and type(manifest.get("schema_version")) is int and type(manifest.get("version")) is int
            and (version == 1 or type(manifest.get("parent_version")) is int))

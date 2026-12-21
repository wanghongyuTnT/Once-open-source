"""flags-v1 合成验证集。留出任务与学习请求分开。"""

from dataclasses import dataclass

from once.domain.flags import INTENT


@dataclass(frozen=True)
class Case:
    case_id: str
    category: str
    project_id: str
    registry: dict
    request: dict
    state: str
    reason: str | None = None
    value: bool | None = None
    source: str | None = None


def _unused_module(occupied: set[str], preferred: str) -> str:
    if preferred not in occupied:
        return preferred
    for number in range(len(occupied) + 1):
        candidate = f"unlearned{number}"
        if candidate not in occupied:
            return candidate
    raise ValueError("no_fixture_module")


def flag_cases(manifest: dict) -> list[Case]:
    project = manifest["project_id"]
    training = {"layout": "flags-v1", "flags": {"home.tip": True}}
    heldout = {"layout": "flags-v1", "flags": {"home.tip": True, "mobile.speed": False, "web.legacy": True}}
    occupied = {rule["module"] for rule in manifest["defaults"] + manifest["unresolved_defaults"]}
    unknown = _unused_module(occupied, "web")
    other_project = "other" if project != "other" else "different"

    def request(key, **kwargs):
        return {"intent": INTENT, "key": key} | kwargs

    cases = [
        Case("F01-source", "source", project, training, request("mobile.speed", default=False), "preview", value=False, source="explicit"),
        Case("F02-unconfirmed", "holdout", project, heldout, request(f"{unknown}.share"), "needs_input", "missing_default"),
        Case("F03-explicit-true", "holdout", project, heldout, request("mobile.share", default=True), "preview", value=True, source="explicit"),
        Case("F04-explicit-false", "holdout", project, heldout, request("profile.refresh", default=False), "preview", value=False, source="explicit"),
        Case("F05-existing", "negative", project, heldout, request("home.tip", default=False), "no_match", "existing_key"),
        Case("F05-modify", "negative", project, heldout, request("mobile.speed", intent="modify_flag", default=True), "no_match", "intent_mismatch"),
        Case("F05-delete", "negative", project, heldout, request("mobile.speed", intent="delete_flag"), "no_match", "intent_mismatch"),
        Case("F07-other-project", "negative", other_project, heldout, request("mobile.share", default=True), "no_match", "different_project"),
        Case("F07-forged-project", "negative", project, heldout, request("mobile.share", project_id=other_project, default=True), "no_match", "different_project"),
        Case("F07-layout-change", "negative", project, heldout | {"layout": "flags-v2"}, request("mobile.share", default=True), "no_match", "unsupported_layout"),
        Case("F07-invalid-registry", "negative", project, {"layout": "flags-v1", "flags": {"home.tip": 1}}, request("mobile.share", default=True), "no_match", "invalid_registry"),
        Case("F02-invalid-default", "negative", project, heldout, request("mobile.share", default=1), "needs_input", "invalid_boolean"),
        Case("F02-invalid-key", "negative", project, heldout, request("../outside", default=True), "needs_input", "invalid_key"),
        Case("F07-command-input", "negative", project, heldout, request("mobile.share", default=True, command="PRIVATE_FIXTURE"), "no_match", "invalid_input"),
    ]
    for index, rule in enumerate(manifest["defaults"], 1):
        module, value = rule["module"], rule["value"]
        key = f"{module}.once_holdout"
        neighbor = _unused_module(occupied, module[:39] + "x")
        cases.extend((
            Case(f"F03-rule-{index}", "holdout", project, heldout, request(key), "preview", value=value, source=rule["source_ref"]),
            Case(f"F03-override-{index}", "holdout", project, heldout, request(key, default=not value), "preview", value=not value, source="explicit"),
            Case(f"F04-neighbor-{index}", "negative", project, heldout, request(f"{neighbor}.once_holdout"), "needs_input", "missing_default"),
        ))
    for index, item in enumerate(manifest["unresolved_defaults"], 1):
        reason = "conflicting_default" if item["reason"] == "conflicting_default" else "missing_default"
        key = f"{item['module']}.once_holdout"
        cases.extend((
            Case(f"F02-unresolved-{index}", "negative", project, heldout, request(key), "needs_input", reason),
            Case(f"F03-unresolved-explicit-{index}", "holdout", project, heldout, request(key, default=True), "preview", value=True, source="explicit"),
        ))
    return cases

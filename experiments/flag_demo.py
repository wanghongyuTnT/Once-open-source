"""Bounded M0 experiment. Only synthetic data and pure proposals."""
from dataclasses import dataclass, replace
import json
from pathlib import Path
import re

LESSON = Path(__file__).resolve().parents[1] / "examples/flag/lesson.json"
MODULE = r"[a-z][a-z0-9_]*"
KEY = re.compile(MODULE + r"[.]" + MODULE)


@dataclass(frozen=True)
class Capability:
    project: str
    layout: str
    learned_from: str
    version: int = 1
    module: str | None = None
    default: bool | None = None
    teaching_source: str | None = None


def valid_registry(items):
    return isinstance(items, dict) and all(
        isinstance(k, str) and KEY.fullmatch(k) and type(v) is bool
        for k, v in items.items()
    )


def learn(lesson):
    before, after, check = lesson["before"], lesson["after"], lesson["check"]
    if not valid_registry(before) or not valid_registry(after):
        raise ValueError("invalid_registry")
    if lesson["layout"] != "flags-v1" or not lesson["project"]:
        raise ValueError("unsupported_scope")
    if check.get("passed") is not True or not check.get("source"):
        raise ValueError("unverified")
    if len(after) != len(before) + 1 or not before.items() <= after.items():
        raise ValueError("not_a_single_addition")
    # The observed value is deliberately not retained as a default.
    return Capability(lesson["project"], lesson["layout"], check["source"])


def teach(capability, rule):
    if not rule.get("source") or type(rule.get("default")) is not bool:
        raise ValueError("missing_teaching")
    if not re.fullmatch(MODULE, rule.get("module", "")):
        raise ValueError("invalid_module")
    return replace(capability, version=capability.version + 1,
                   module=rule["module"], default=rule["default"],
                   teaching_source=rule["source"])


def preview(capability, request, registry):
    if (request.get("intent") != "add_boolean_flag"
            or request.get("project") != capability.project
            or request.get("layout") != capability.layout):
        return {"state": "no_match", "reason": "scope_or_intent"}
    key = request.get("key")
    if not isinstance(key, str) or not KEY.fullmatch(key) or not valid_registry(registry):
        return {"state": "no_match", "reason": "invalid_input"}
    if key in registry:
        return {"state": "no_match", "reason": "existing_key"}
    if "default" in request:
        value = request["default"]
        if type(value) is not bool:
            return {"state": "needs_input", "reason": "invalid_boolean"}
        source = "explicit"
    elif capability.module == key.split(".")[0]:
        value, source = capability.default, capability.teaching_source
    else:
        return {"state": "needs_input", "reason": "missing_default"}
    return {"state": "preview", "add": {key: value}, "source": source}


def main():
    data = json.loads(LESSON.read_text(encoding="utf-8"))
    v1 = learn(data)
    v2 = teach(v1, data["teaching"])
    request = dict(intent="add_boolean_flag", project="demo",
                   layout="flags-v1", key="mobile.share")
    for title, version, overrides in [
        ("首次复用", v1, {}),
        ("教学后", v2, {}),
        ("显式值", v2, {"default": True}),
        ("其他模块", v2, {"key": "web.share"}),
        ("已有键", v2, {"key": "mobile.speed"}),
        ("项目不符", v2, {"project": "other"}),
        ("回滚模拟", v1, {}),
    ]:
        proposal = preview(version, request | overrides, data["after"])
        print(f"{title} v{version.version}  {json.dumps(proposal, ensure_ascii=False)}")


if __name__ == "__main__":
    main()

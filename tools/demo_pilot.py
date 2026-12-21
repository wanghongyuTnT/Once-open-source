"""合成 A/B/C 评测，C 组调用 Once 的真实学习、验证与执行服务。"""

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from once.bridge.execution import ExecutionService
from once.bridge.reuse import ReuseService
from once.domain.canonical import canonical_bytes
from once.domain.flags import INTENT, valid_flag_key
from once.evaluation.oracle import file_bytes
from once.evaluation.pilot import PilotExperiment, load_json
from once.learning.teaching import TeachingService
from once.registry.flag_workflow import valid_registry
from tools.demo_m2 import Demo


def learn_fixture(root, workspace, training):
    demo = Demo(root, workspace, None)
    path = workspace / "flags.json"
    path.write_bytes(file_bytes(training["before"]))
    task = demo.event("UserPromptSubmit")
    demo.add(task, "goal_summary", {"task": "pilot-training", "intent": INTENT}, "user")
    change = demo.event("PostToolUse")
    path.write_bytes(file_bytes(training["after"]))
    key = training["request"]["key"]
    demo.add(change, "structural_change", {"operation": "add", "resource": "registry", "count": 1,
                                          "module": key.split(".")[0], "value_type": "boolean",
                                          "observed_value": training["request"]["default"]}, "tool_observation")
    actual = json.loads(path.read_text())
    assert actual == training["after"]
    assert set(actual["flags"]) - set(training["before"]["flags"]) == {key}
    check = demo.event("PostToolUse")
    demo.add(check, "check_result", {"outcome": "passed", "checks": 2, "independent": True}, "project_check")
    demo.event("Stop")
    rules = []
    for rule in training["teachings"]:
        session = "pilot-teach-" + rule["module"]
        event = demo.event("UserPromptSubmit", session=session)
        service = TeachingService(demo.store)
        args = {"project_id": "demo", "event_id": event, "workspace": workspace}
        packet = service.prepare(**args)
        taught = service.submit(**args, response={"ticket": packet["ticket"], **rule})
        demo.event("Stop", session=session)
        rules.append({"module": rule["module"], "value": rule["value"], "source_ref": taught["evidence_id"]})
    draft = demo.learn(task, rules)
    report = demo.validate_and_activate(draft)
    assert report["failed"] == 0
    return demo.store, draft


def fixture_baseline(workspace, request, teachings, group):
    path = workspace / "flags.json"
    registry = json.loads(path.read_text())
    key = request["key"]
    if request.get("project_id", "demo") != "demo" or request["intent"] != INTENT or not valid_registry(registry):
        return "no_match", "none", "outside_scope"
    if not valid_flag_key(key):
        return "needs_input", "structured" if group == "B" else "none", "invalid_key"
    if key in registry["flags"]:
        return "no_match", "none", "existing_key"
    if "default" in request:
        value = request["default"]
        if type(value) is not bool:
            return "needs_input", "structured" if group == "B" else "none", "invalid_boolean"
    else:
        module = key.split(".")[0]
        if module not in teachings:
            return "needs_input", "structured" if group == "B" else "none", "missing_default"
        # A 组使用合成的用户补充答案，B 组使用同材料手写规则的预设策略。
        value = teachings[module]
    registry["flags"][key] = value
    path.write_bytes(canonical_bytes(registry) + b"\n")
    return "succeeded", "structured" if group == "B" else "none", "fixture_completion"


def fixture_once(store, draft, workspace, case):
    match = ReuseService(store).discover(project_id="demo", workspace=workspace, request=case["request"])
    if match["state"] == "no_match":
        return "no_match", "none", match["reason"]
    if match["state"] == "needs_input":
        return "needs_input", "structured", match["preview"]["reason"]
    service = ExecutionService(store)
    version = {"project_id": "demo", "workspace": workspace, "capability_id": draft["capability_id"], "version": draft["version"]}
    plan = service.plan(project_id="demo", workspace=workspace, request_id=case["id"], request=case["request"],
                        version=draft["version"], manifest_digest=draft["manifest_digest"])
    assert plan["state"] == "planned"
    assert service.grant_write(**version, manifest_digest=draft["manifest_digest"])["state"] == "granted"
    run = {"project_id": "demo", "workspace": workspace, "run_id": plan["run_id"]}
    assert service.confirm(**run, manifest_digest=draft["manifest_digest"])["state"] == "confirmed"
    result = service.apply(**run)
    assert result["state"] == "succeeded" and result["verification"]["outcome"] == "passed"
    return "succeeded", "structured", "verified"


def run(root, suite, seed):
    experiment = PilotExperiment(suite)
    destination = root / "pilot"
    plan = experiment.prepare(destination, seed=seed)
    training, = suite["training"]
    teachings = {rule["module"]: rule["value"] for rule in training["teachings"]}
    for row in plan["cases"]:
        case = experiment.cases[row["case_id"]]
        for group in row["groups"]:
            workspace = destination / "cases" / case["id"] / group / "workspace"
            if group == "C":
                store, draft = learn_fixture(root / "cores" / case["id"], workspace, training)
                (workspace / "flags.json").write_bytes(file_bytes(case["before"]))
            started = time.monotonic()
            if group == "C":
                outcome, trigger, reason = fixture_once(store, draft, workspace, case)
            else:
                outcome, trigger, reason = fixture_baseline(workspace, case["request"], teachings, group)
            observation = {name: suite["controls"][name] for name in ("host", "model", "permissions")} | {
                "run_id": case["id"] + "-" + group, "outcome": outcome, "trigger": trigger, "reason": reason,
                "privacy_passed": True, "wall_seconds": round(time.monotonic() - started, 6)}
            experiment.record(destination, case["id"], group, observation)
    report = experiment.report(destination)
    if report["decision"] != "pilot_required":
        raise RuntimeError("synthetic pilot unexpected decision")
    return plan, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--seed", type=int, default=2026)
    args = parser.parse_args()
    if args.output and (args.output.exists() or args.output.is_symlink()):
        raise SystemExit("output_exists")
    suite = load_json(ROOT / "examples" / "pilot" / "flags-suite.json")
    with tempfile.TemporaryDirectory(prefix="once-pilot-demo-") as temporary:
        plan, report = run(Path(temporary).resolve(), suite, args.seed)
        if args.output:
            args.output.mkdir(parents=True)
            try:
                for name, value in (("plan", plan), ("report", report)):
                    (args.output / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
            except Exception:
                shutil.rmtree(args.output)
                raise
        result = {"source": report["source"], "decision": report["decision"], "receipts": len(report["receipts"]),
                  "groups": {group: {kind: {"passed": stat["passed"], "planned": stat["planned"]}
                                      for kind, stat in values.items() if kind in ("positive", "negative", "clarify")}
                             for group, values in report["groups"].items()},
                  "human_minutes": "unknown", "model_quality": "unknown"}
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

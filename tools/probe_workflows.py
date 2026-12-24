"""Native multi-step learning, reuse and correction in disposable host sessions."""

import argparse
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from once.procedures.workflows import WorkflowService
from once.evaluation.workflow_pilot import MAX_REPETITIONS, report
from once.adapters.installation import build_daily_bundle
from once.adapters.lifecycle import NativePlugin
from once.store import EventStore
from once.store.health import project_health
from tools.probe_claude import ClaudeProbe
from tools.probe_daily import (DailyClaudeFixture, DailyCodexFixture, claude_turn, codex_turn,
                               command, install_hosts, server, strings)


MARKER = "Once workflow context."
TOPICS = ["validation", "参数校验"]
CHECK = ["python3", "-m", "unittest", "discover", "-s", "tests", "-q"]


def packet(request):
    for value in strings(request):
        if MARKER in value:
            tail = value.split(MARKER, 1)[1]
            if "Data: " in tail:
                try:
                    return json.JSONDecoder().raw_decode(tail.split("Data: ", 1)[1])[0]
                except ValueError:
                    pass
    return None


def observed(request):
    for value in strings(request):
        prefix = '{"state": "observed",'
        if prefix in value:
            try:
                return json.JSONDecoder().raw_decode(value[value.index(prefix):])[0]
            except ValueError:
                pass
    return None


def submission(model, request):
    evidence = observed(request)
    assert evidence and evidence["request_id"] == model.workflow_packet["request_id"], "Missing native evidence result"
    tools = [item for item in evidence["observations"] if item["tool"] == "shell"]
    check = [item for item in tools if item.get("check") == "test" and item.get("result") in ("host_success", "reported_success")]
    assert len(check) == 1 and len(tools) == (4 if model.correction else 3), evidence
    steps = [{"action": "inspect", "resource": "source", "anchor": "validation.py", "event_id": tools[0]["event_id"]}]
    if model.correction:
        steps.append({"action": "inspect", "resource": "tests", "anchor": "tests/test_validation.py",
                      "event_id": tools[1]["event_id"]})
    steps += [{"action": "edit", "resource": "source", "anchor": "validation.py", "event_id": tools[-2]["event_id"]},
              {"action": "verify", "resource": "tests", "event_id": check[0]["event_id"]}]
    proposal = {"topics": TOPICS, "preconditions": ["existing_tests"], "steps": steps}
    if model.correction:
        old = model.workflow_packet["workflows"][0]
        proposal["preconditions"].append("review_current_changes")
        proposal["replaces"] = {"workflow_id": old["workflow_id"], "revision": old["revision"]}
    return command(model.plugin_path, "workflow-submit", "--workspace", str(model.workspace),
                   "--request-id", evidence["request_id"], body=proposal)


def reuse_command(model, request, action):
    plan = None
    for value in strings(request):
        prefix = '{"state": "planned", "ticket":'
        if prefix in value:
            try:
                plan = json.JSONDecoder().raw_decode(value[value.index(prefix):])[0]
                break
            except ValueError:
                continue
    if plan is not None:
        model.reuse_plan = plan
    plan = model.reuse_plan
    body = {"ticket": plan["ticket"]}
    if action == "confirm":
        body.update(approved=True, preconditions=plan["workflow"]["preconditions"])
    return command(model.plugin_path, "workflow-reuse", action, "--workspace", str(model.workspace),
                   "--request-id", model.workflow_packet["request_id"], body=body)


class WorkflowCodexFixture(DailyCodexFixture):
    def output_item(self, request, number):
        model = self.server
        if model.first:
            model.workflow_packet = packet(request)
            model.reuse_plan = None
        if model.command_index < len(model.commands) and model.commands[model.command_index].get("cmd") == "SUBMIT_WORKFLOW":
            model.commands[model.command_index] = {"cmd": submission(model, request)}
        if model.command_index < len(model.commands):
            payload = model.commands[model.command_index].get("cmd", "")
            if payload.startswith("WORKFLOW_REUSE_"):
                model.commands[model.command_index] = {"cmd": reuse_command(model, request, payload.removeprefix("WORKFLOW_REUSE_"))}
        return super().output_item(request, number)


class WorkflowClaudeFixture(DailyClaudeFixture):
    def output_block(self, request, number):
        model = self.server
        if model.first and any(tool.get("name") == "Bash" for tool in request.get("tools", [])):
            model.workflow_packet = packet(request)
            model.reuse_plan = None
        model.workflow_skill_seen = getattr(model, "workflow_skill_seen", False) or (
            "项目研发经验" in json.dumps(request, ensure_ascii=False))
        if model.index < len(model.commands) and model.commands[model.index][0] == "SUBMIT_WORKFLOW":
            model.commands[model.index] = (submission(model, request), "staged")
        if model.index < len(model.commands):
            payload, marker = model.commands[model.index]
            if isinstance(payload, str) and payload.startswith("WORKFLOW_REUSE_"):
                model.commands[model.index] = (reuse_command(model, request, payload.removeprefix("WORKFLOW_REUSE_")), marker)
        return super().output_block(request, number)


def python_command(script):
    return shlex.join(["python3", "-c", script])


def edit_script(anchor, field, expression, value, expected):
    source = ("from pathlib import Path; p=Path(" + repr(anchor) + "); s=p.read_text(); "
              "before=" + repr("def " + field + "(value):\n    return value\n") + "; "
              "assert before in s; p.write_text(s.replace(before, " + repr("def " + field + "(value):\n    return " + expression + "\n") + ")); "
              "import validation; assert validation." + field + "(" + repr(value) + ") == " + repr(expected) +
              "; print('changed')")
    return python_command(source)


def task(model, *, field, expression, value, expected, learn, use_memory=False, correction=False, skill=False,
         recovery=False):
    current = model.workflow_packet
    assert not (learn or use_memory or correction) or (current and current["intent"] == "bugfix")
    anchor, check = "validation.py", CHECK
    inspection_paths = [anchor]
    if use_memory:
        remembered = current["workflows"][0]
        anchor = remembered["steps"][0]["anchor"]
        check = remembered["steps"][-1]["argv"]
        inspection_paths = [step["anchor"] for step in remembered["steps"] if step["action"] == "inspect" and "anchor" in step]
    if correction and "tests/test_validation.py" not in inspection_paths:
        inspection_paths.append("tests/test_validation.py")
    commands = [(python_command(f"from pathlib import Path; print(Path({path!r}).read_text())"), "def ")
                for path in inspection_paths]
    commands.extend([(edit_script(anchor, field, expression, value, expected), "changed"), (shlex.join(check), "OK")])
    if learn:
        model.correction = correction
        commands.extend([(command(model.plugin_path, "workflow-evidence", "--workspace", str(model.workspace),
                                  "--request-id", current["request_id"]), "observed"), ("SUBMIT_WORKFLOW", "staged")])
    if skill:
        commands.insert(0, ({"name": "Skill", "input": {"skill": "once:once-workflows"}}, None))
    if use_memory and not correction:
        position = len(inspection_paths) + int(skill)
        plan = command(model.plugin_path, "workflow-reuse", "plan", "--workspace", str(model.workspace),
                       "--request-id", current["request_id"])
        commands[position:position] = [(plan, "planned"), ("WORKFLOW_REUSE_confirm", "confirmed")]
        if recovery:
            commands.extend([("WORKFLOW_REUSE_confirm", "confirmed"), ("WORKFLOW_REUSE_status", "checks_verified")])
    return commands


def pilot_task(model, workflow_id, active):
    packet = model.workflow_packet or {}
    matches = packet.get("workflows", [])
    use_memory = active and bool(matches) and matches[0]["workflow_id"] == workflow_id
    return task(model, field="normalize_label", expression="value.upper()", value="ok",
                expected="OK", learn=False, use_memory=use_memory)


def write_validation_fixture(work):
    (work / "tests").mkdir()
    fields = ("name", "region", "label", "title")
    (work / "validation.py").write_text("\n".join(f"def normalize_{field}(value):\n    return value\n" for field in fields))
    (work / "tests" / "test_validation.py").write_text(
        "import unittest\nimport validation\n\nclass TestValidation(unittest.TestCase):\n"
        "    def test_baseline(self):\n        self.assertEqual(validation.normalize_name('a'), 'a')\n"
        "    def test_normalization_is_idempotent(self):\n"
        "        for field in ('name', 'region', 'label', 'title'):\n"
        "            function = getattr(validation, 'normalize_' + field)\n"
        "            self.assertEqual(function(function(' A ')), function(' A '))\n")


def trained_workspace(root, codex_model, claude_model):
    data, work = root / "data", root / "workspace"
    data.mkdir(mode=0o700)
    work.mkdir()
    write_validation_fixture(work)
    codex, claude, codex_plugin, claude_plugin = install_hosts(root, data, work, codex_model, claude_model)
    codex.env["ONCE_LOCAL_SEMANTIC_RECALL"] = "1"
    claude.env["ONCE_LOCAL_SEMANTIC_RECALL"] = "1"
    for model, plugin in ((codex_model, codex_plugin), (claude_model, claude_plugin)):
        model.plugin_path, model.workspace = plugin, work
    setup = command(codex_plugin, "enable-daily", "--workspace", str(work), "--mode", "evidence")
    codex_turn(codex, codex_model, "为当前合成项目启用 Once 结构化证据学习。", [(setup, "daily")])
    codex_turn(codex, codex_model, "Fix validation of names by trimming extra whitespace.",
                factory=lambda _: task(codex_model, field="normalize_name", expression="value.strip()", value=" a ",
                                       expected="a", learn=True))
    service = WorkflowService(EventStore(data, create=False))
    initial = service.recall(workspace=work, query="修复参数校验")["workflows"][0]
    assert initial["revision"] == 1 and initial["source_host"] == "codex"
    assert initial["steps"][-1]["result"] == "reported_success"
    assert len(initial["steps"]) == 3 and "return value.strip()" in (work / "validation.py").read_text()
    return codex, claude, work, service, initial


def claude_only(root, model):
    host = ClaudeProbe(root, model)
    work = host.workspace
    write_validation_fixture(work)
    store = EventStore(host.data)
    store.authorize_project("demo", work, mode="evidence", daily=True)
    host.env.pop("ONCE_DATA_DIR", None)
    bundle = build_daily_bundle(root / "bundle", host.data)
    manager = NativePlugin("claude-code", "once-local", lambda *args: host.run(list(args), work))
    assert manager.install(bundle)["state"] == "installed"
    try:
        inventory = json.loads(host.run(["plugin", "list", "--json"], work))
        host.plugin = Path(next(row["installPath"] for row in inventory if row["id"] == "once@once-local"))
        model.plugin_path, model.workspace = host.plugin, work
        assert "awaiting_first_hook" in project_health(store, work)["issues"]
        claude_turn(host, model, work, "Fix validation of names by trimming extra whitespace.",
                    factory=lambda _: task(model, field="normalize_name", expression="value.strip()",
                                           value=" a ", expected="a", learn=True))
        service = WorkflowService(store)
        saved = service.list(workspace=work)["workflows"]
        assert len(saved) == 1 and saved[0]["source_host"] == "claude-code"
        first = project_health(store, work)
        assert first["live_events_by_host"]["claude-code"] > 0 and "awaiting_first_hook" not in first["issues"]
        assert manager.doctor(workspace=work)["capture"]["state"] == "observed"
        claude_turn(host, model, work, "Fix validation of labels by converting to uppercase.",
                    factory=lambda _: task(model, field="normalize_label", expression="value.upper()",
                                           value="ok", expected="OK", learn=False, use_memory=True))
        feedback = service.feedback(workspace=work)["feedback"]
        assert len(feedback) == 1 and feedback[0]["outcome"] == "passed"
        source = (work / "validation.py").read_bytes()
        claude_turn(host, model, work, "Explain how label validation works.")
        assert model.workflow_packet is None and (work / "validation.py").read_bytes() == source
        child = work / "revoked"
        child.mkdir()
        store.authorize_project("revoked", child)
        store.revoke_project("revoked")
        assert manager.doctor(workspace=child)["capture"]["state"] == "project_inactive"
        before = len(store.list_events("demo"))
        claude_turn(host, model, child, "Fix validation of labels in this directory.")
        assert model.workflow_packet is None and len(store.list_events("demo")) == before
        return {"host": host.run(["--version"], work).strip(), "model": "loopback_fixture",
                "training_live_events": first["live_events_by_host"]["claude-code"],
                "learned": True, "holdout_reused": True, "informational_prompt_silent": True,
                "revoked_child_events": 0}
    finally:
        assert manager.uninstall()["state"] == "uninstalled"


def run(root, codex_model, claude_model):
    codex, claude, work, service, initial = trained_workspace(root, codex_model, claude_model)
    claude_turn(claude, claude_model, work,
                "Correct the remembered workflow for validation: fix region case and inspect existing tests before editing.",
                factory=lambda _: task(claude_model, field="normalize_region", expression="value.lower()", value="EU",
                                       expected="eu", learn=True, use_memory=True, correction=True, skill=True))
    assert claude_model.workflow_packet["workflows"][0]["workflow_id"] == initial["workflow_id"]
    assert claude_model.workflow_skill_seen
    corrected = service.recall(workspace=work, query="fix validation")["workflows"][0]
    assert corrected["revision"] == 2 and corrected["source_host"] == "claude-code"
    assert corrected["supersedes"] == initial["checkpoint_ref"]
    assert corrected["steps"][-1]["result"] == "host_success" and len(corrected["steps"]) == 4
    codex_turn(codex, codex_model, "修复输入验证中的标签转换问题。",
                factory=lambda _: task(codex_model, field="normalize_label", expression="value.upper()", value="ok",
                                       expected="OK", learn=False, use_memory=True))
    assert codex_model.workflow_packet["workflows"][0]["revision"] == 2
    assert len(codex_model.commands) == 6 and "tests/test_validation.py" in codex_model.commands[1]["cmd"]
    source = (work / "validation.py").read_text()
    assert all(expression in source for expression in ("value.strip()", "value.lower()", "value.upper()"))
    assert len(service.list(workspace=work)["workflows"]) == 1
    claude_turn(claude, claude_model, work, "Fix input checking by trimming titles.",
                factory=lambda _: task(claude_model, field="normalize_title", expression="value.strip()", value=" a ",
                                       expected="a", learn=False, use_memory=True, skill=True, recovery=True))
    assert claude_model.workflow_packet["workflows"][0]["revision"] == 2
    feedback = service.feedback(workspace=work)["feedback"]
    assert {(item["source_host"], item["outcome"], item["revision"]) for item in feedback} == {
        ("codex", "passed", 2), ("claude-code", "passed", 2)}
    assert len(feedback) == 2
    claude_turn(claude, claude_model, work, "请说明如何修复输入验证。")
    assert claude_model.workflow_packet is None
    claude_turn(claude, claude_model, work, "请解释 README 的结构。")
    assert claude_model.workflow_packet is None
    return {"codex": codex.run("--version").strip(), "claude": claude.run(["--version"], claude.root).strip(),
            "model": "loopback_fixture", "ordinary_request_learning": True, "verified_multistep_candidate": True,
            "codex_to_claude": True, "claude_native_skill_invoked": True, "explicit_correction_revision": 2,
            "claude_to_codex": True, "corrected_inspection_reused": True, "distinct_tasks_completed": 4, "unrelated_prompt_silent": True,
            "actual_project_test_runs": 4, "source_provenance_distinguished": True, "guarded_reuse_in_both_hosts": True,
            "local_feedback_from_both_hosts": True,
            "stop_automatically_verified_reuse": True,
            "confirmation_retry_and_status_in_native_host": True,
            "chinese_and_english_aliases_recalled_in_native_hooks": True, "informational_prompt_silent": True}


def _run_pilot_turn(run_turn, model, prompt, factory):
    model.workflow_packet = None
    start = perf_counter()
    try:
        run_turn(prompt=prompt, factory=factory)
    except subprocess.TimeoutExpired:
        execution = "timeout"
    except RuntimeError:
        execution = "host_error"
    else:
        execution = "completed"
    return execution, round(perf_counter() - start, 3), model.workflow_packet


def paired_pilot(root, codex_model, claude_model, repetitions=1):
    codex, claude, work, service, trained = trained_workspace(root, codex_model, claude_model)
    source = work / "validation.py"
    original = source.read_bytes()
    expected = original.replace(b"def normalize_label(value):\n    return value\n",
                                b"def normalize_label(value):\n    return value.upper()\n")
    assert original != expected
    project = service.store.project_status(work)["project_id"]
    suite = {"schema_version": 1, "source": "synthetic", "authorization_ref": None, "repetitions": repetitions,
             "cases": [{"id": "label-normalization", "expected": "match"},
                       {"id": "explanation-only", "expected": "silent"}]}
    receipts = []
    hosts = (
        ("codex", codex.run("--version").strip().split()[-1], codex_model,
         lambda **kwargs: codex_turn(codex, codex_model, **kwargs)),
        ("claude-code", claude.run(["--version"], claude.root).strip().split()[0], claude_model,
         lambda **kwargs: claude_turn(claude, claude_model, work, **kwargs)),
    )
    planned = [(index, host, version, model, run_turn, case, attempt)
               for attempt in range(1, repetitions + 1)
               for index, (host, version, model, run_turn) in enumerate(hosts)
               for case in suite["cases"]]
    for index, host, version, model, run_turn, case, attempt in planned:
        order = ("baseline", "once") if (attempt + index) % 2 else ("once", "baseline")
        positive = case["expected"] == "match"
        for arm in order:
            active = arm == "once"
            source.write_bytes(original)
            if active:
                service.store.authorize_project(project, work, mode="evidence", daily=True)
            else:
                service.store.disable_daily(project, work)
            factory = None
            if positive:
                factory = lambda _: pilot_task(model, trained["workflow_id"], active)
            prompt = "修复输入验证中的标签转换问题。" if positive else "请说明如何修复输入验证。"
            execution, elapsed, packet = _run_pilot_turn(run_turn, model, prompt, factory)
            packet = packet or {}
            workflows = packet.get("workflows", [])
            suggestion = "none" if execution == "completed" else None
            if workflows or "workflow_ref" in packet:
                selected = workflows[0] if workflows else packet["workflow_ref"]
                suggestion = "relevant" if positive and selected["workflow_id"] == trained["workflow_id"] else "irrelevant"
            receipts.append({"case_id": case["id"], "arm": arm, "attempt": attempt, "execution": execution,
                             "controls": {"host": host, "host_version": version,
                                          "model": "loopback-fixture", "permissions": "isolated"},
                             "suggestion": suggestion,
                             "task_passed": execution == "completed" and source.is_file()
                             and source.read_bytes() == (expected if positive else original),
                             "wall_seconds": elapsed, "human_minutes": None, "cost": None})
    return {"suite": suite, "receipts": receipts, "report": report(suite, receipts)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--paired-pilot", action="store_true", help="Run an isolated paired synthetic pilot")
    modes.add_argument("--claude-only", action="store_true", help="Run Claude Code learning and reuse without Codex")
    parser.add_argument("--repetitions", type=int, choices=range(1, MAX_REPETITIONS + 1))
    arguments = parser.parse_args()
    if arguments.repetitions is not None and not arguments.paired_pilot:
        parser.error("--repetitions requires --paired-pilot")
    with tempfile.TemporaryDirectory(prefix="once-workflow-probe-") as temporary:
        root = Path(temporary).resolve()
        with server(WorkflowClaudeFixture) as claude_model:
            if arguments.claude_only:
                result = claude_only(root, claude_model)
            else:
                with server(WorkflowCodexFixture) as codex_model:
                    context = (root, codex_model, claude_model)
                    result = paired_pilot(*context, repetitions=arguments.repetitions or 1) if arguments.paired_pilot else run(*context)
            print(json.dumps(result, indent=2))

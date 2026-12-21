"""M3 合成端到端演示，验证受控写入、纠正、留出任务和回滚。"""

import argparse
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import shlex
import shutil
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.demo_m2 import Demo, HostCheck, StructuredFixture


class ToolFixture(StructuredFixture):
    """本地模型夹具在真实 CLI 中触发指定的 Once 命令并观察工具回传。"""

    def output_item(self, request, number):
        model = self.server
        if model.commands:
            if model.call_id is not None:
                output = next((item for item in request.get("input", []) if isinstance(item, dict)
                              and item.get("type") == "function_call_output" and item.get("call_id") == model.call_id), None)
                marker = model.result_markers[model.command_index - 1]
                model.tool_results.append(output is not None and (marker is None or marker in json.dumps(output, ensure_ascii=False)))
            if model.command_index < len(model.commands):
                if not any(tool.get("name") == "exec_command" for tool in request.get("tools", [])):
                    raise RuntimeError("Codex shell tool unavailable")
                if model.command_index == 0:
                    model.initial_description = "Add a new boolean experiment flag" in json.dumps(request, ensure_ascii=False)
                command = model.commands[model.command_index]
                model.command_index += 1
                model.call_id = f"once_call_{number}"
                return {"type": "function_call", "id": f"once_function_{number}", "call_id": model.call_id,
                        "name": "exec_command", "arguments": json.dumps(command), "status": "completed"}
        return super().output_item(request, number)


class ReuseHost(HostCheck):
    def __init__(self, root, model):
        super().__init__(root, model)
        self.reuse_skill = next(name for name in self.skills() if name.endswith(":once-add-boolean-flag"))
        self.executions = []
        self.structured = []

    def respond(self, **arguments):
        start = len(self.model.observations)
        answer = super().respond(**arguments)
        observed = self.model.observations[start:]
        if not observed or not all(item["schema"] and item["skill_content"] for item in observed):
            raise RuntimeError("Codex structured schema or explicit Skill body unavailable")
        self.structured.extend(observed)
        return answer

    def execute(self, data, arguments, prompt, *, body=None, explicit=True, skill=None, marker=None):
        model = self.model
        parts = [sys.executable, "-B", str(self.probe.installed_path / "scripts" / "once_cli.py"),
                 "--data-dir", str(data), *arguments]
        command = shlex.join(parts)
        if body is not None:
            command = shlex.join(["printf", "%s", json.dumps(body, ensure_ascii=False)]) + " | " + command
        model.commands = [{"cmd": command}]
        model.result_markers = [None]
        if not explicit:
            skill_path = self.probe.installed_path / "skills" / "once-add-boolean-flag" / "SKILL.md"
            model.commands.insert(0, {"cmd": shlex.join(["cat", str(skill_path)])})
            model.result_markers.insert(0, "Add a new boolean experiment flag")
        model.command_index = 0
        model.call_id = None
        model.tool_results = []
        model.schema = None
        selected_skill = skill or self.reuse_skill
        model.marker = (marker or "每个逻辑请求生成一个稳定 request-id") if explicit else selected_skill
        model.answer = {"state": "observed"}
        start = len(model.observations)
        try:
            instruction = f"${selected_skill}\n{prompt}" if explicit else prompt
            raw = self.probe.run("exec", "--json", "--skip-git-repo-check", "--ephemeral", "--no-subagents",
                                 "-s", "workspace-write", "--add-dir", str(data), instruction,
                                 cwd=self.probe.workspace)
            events = [json.loads(line) for line in raw.splitlines()]
            commands = [event["item"] for event in events if event["type"] == "item.completed"
                        and event.get("item", {}).get("type") == "command_execution"]
            if len(commands) != len(model.commands) or any(item["exit_code"] != 0 for item in commands):
                raise RuntimeError("Codex Once tool did not complete")
            if (not any(event["type"] == "turn.completed" for event in events)
                    or model.tool_results != [True] * len(model.commands)):
                raise RuntimeError("Codex did not return the Once tool result")
            if not model.observations[start]["skill_content"]:
                raise RuntimeError("Once Skill metadata or explicit body missing from host request")
            result = json.loads(commands[-1]["aggregated_output"])
            self.executions.append({"command": arguments[0], "explicit_skill": explicit,
                                    "skill_seen_in_initial_request": True, "description_in_initial_request": model.initial_description,
                                    "skill_read_via_tool": not explicit, "tool_result_forwarded": True,
                                    "state": result["state"]})
            return result
        finally:
            model.commands = []


class M3Demo(Demo):
    def base(self, draft):
        return ("demo", draft["capability_id"], str(draft["version"]), "--workspace", str(self.workspace))

    def project(self):
        return ("demo", "--workspace", str(self.workspace))

    def revision(self):
        return self.call("capabilities", *self.project())["capabilities"][0]["revision"]

    def teaching(self, module, value):
        session = f"teach-{module}"
        event = self.event("UserPromptSubmit", session=session)
        base = ("demo", event, "--workspace", str(self.workspace))
        packet = self.call("teach-prepare", *base)
        answer = {"ticket": packet["ticket"], "module": module, "value": value, "explicit_wins": True}
        if self.host:
            answer = self.host.respond(schema=packet["response_schema"], answer=answer,
                       prompt=f"以后 {module} 默认 {'开启' if value else '关闭'}，显式值优先。",
                       skill=self.host.learning_skill, marker="用户原话留在宿主")
        result = self.call("teach-submit", *base, body=answer)
        self.event("Stop", session=session)
        return {"module": module, "value": value, "source_ref": result["evidence_id"]}

    def discover(self, key, **extra):
        return self.call("discover", *self.project(), body={"intent": "add_boolean_flag", "key": key} | extra)

    def plan(self, draft, key, request_id, **extra):
        return self.call("plan-run", *self.project(), "--request-id", request_id, "--version", str(draft["version"]),
                         "--digest", draft["manifest_digest"], body={"intent": "add_boolean_flag", "key": key} | extra)

    def run_base(self, plan):
        return ("demo", plan["run_id"], "--workspace", str(self.workspace))

    def confirm(self, draft, plan, *, error=None):
        return self.call("confirm-run", *self.run_base(plan), "--digest", draft["manifest_digest"], expected_error=error)

    def exercise(self, draft, key, value, request_id, *, actual_host=False):
        source = self.workspace / "flags.json"
        before = source.read_bytes()
        if self.host and actual_host:
            plan = self.host.execute(self.data, ("plan-run", *self.project(), "--request-id", request_id,
                                     "--version", str(draft["version"]), "--digest", draft["manifest_digest"]),
                                     f"为新增 {key} 布尔实验生成预览，等待确认。",
                                     body={"intent": "add_boolean_flag", "key": key})
        else:
            plan = self.plan(draft, key, request_id)
        assert plan["preview"]["add"] == {key: value}
        assert not plan["write_authorized"]
        args = self.run_base(plan)
        self.call("apply-run", *args, expected_error="not_confirmed")
        self.confirm(draft, plan, error="write_not_granted")
        assert source.read_bytes() == before
        assert self.call("authorize-write", *self.base(draft), "--digest", draft["manifest_digest"])["state"] == "granted"
        assert self.confirm(draft, plan)["state"] == "confirmed"
        if self.host and actual_host:
            result = self.host.execute(self.data, ("apply-run", *args),
                                  f"已批准这个合成工作区的计划。执行 {key} 并返回验证结果。")
        else:
            result = self.call("apply-run", *args)
        assert result["state"] == "succeeded" and result["verification"]["outcome"] == "passed"
        after = source.read_bytes()
        original = json.loads(before)
        assert json.loads(after) == (original | {"flags": original["flags"] | {key: value}})
        assert self.call("apply-run", *args)["state"] == "succeeded" and source.read_bytes() == after
        return self.call("run-status", *args)

    def correct(self, draft, rule):
        session = "correct-mobile"
        event = self.event("UserPromptSubmit", session=session)
        base = (*self.base(draft)[:3], event, "--workspace", str(self.workspace))
        packet = self.call("correction-prepare", *base)
        answer = {"ticket": packet["ticket"], "module": rule["module"], "source_ref": rule["source_ref"],
                  "value": not rule["value"], "explicit_wins": True}
        if self.host:
            answer = self.host.respond(schema=packet["response_schema"], answer=answer,
                     prompt="纠正一下，以后 mobile 实验没给值时默认开启，显式指定仍然优先。",
                     skill=self.host.learning_skill, marker="旧来源保留用于审计")
        result = self.call("correction-submit", *base, body=answer)
        self.event("Stop", session=session)
        assert result["state"] == "recorded"
        return {"module": rule["module"], "value": answer["value"], "source_ref": result["replacement_ref"]}

    def run(self, output):
        task = self.training_task()
        source = self.workspace / "flags.json"
        v1 = self.learn(task)
        report1 = self.validate_and_activate(v1)
        assert self.discover("mobile.share")["preview"]["reason"] == "missing_default"
        mobile, web = self.teaching("mobile", False), self.teaching("web", True)
        v2 = self.learn(task, [mobile, web])
        report2 = self.validate_and_activate(v2)

        if self.host:
            match = self.host.execute(self.data, ("discover", *self.project()), "帮我新增 mobile.share 布尔实验。",
                                  body={"intent": "add_boolean_flag", "key": "mobile.share"}, explicit=False)
        else:
            match = self.discover("mobile.share")
        assert match["state"] == "matched" and match["match"]["version"] == v2["version"]
        run2 = self.exercise(v2, "mobile.share", False, "heldout-2", actual_host=True)
        pending = self.plan(v2, "mobile.pending", "pending-old-default")
        assert self.confirm(v2, pending)["state"] == "confirmed"
        before_correction = source.read_bytes()
        replacement = self.correct(v2, mobile)
        assert self.discover("mobile.pending")["preview"]["reason"] == "pending_correction"
        assert self.discover("mobile.pending", default=False)["preview"]["add"] == {"mobile.pending": False}
        assert self.discover("web.feedback")["preview"]["add"] == {"web.feedback": True}
        self.call("apply-run", *self.run_base(pending), expected_error="stale_plan")
        assert source.read_bytes() == before_correction

        v3 = self.learn(task, [replacement, web])
        report3 = self.validate_and_activate(v3)
        assert self.discover("mobile.feedback")["preview"]["add"] == {"mobile.feedback": True}
        assert self.discover("mobile.feedback", default=False)["preview"]["add"] == {"mobile.feedback": False}
        assert self.discover("web.feedback")["preview"]["add"] == {"web.feedback": True}
        assert self.discover("mobilex.feedback")["preview"]["reason"] == "missing_default"
        run3 = self.exercise(v3, "mobile.feedback", True, "heldout-3", actual_host=True)

        drift = self.plan(v3, "web.drift", "drifted-task")
        assert self.confirm(v3, drift)["state"] == "confirmed"
        source.write_bytes(source.read_bytes() + b"\n")
        preserved = source.read_bytes()
        assert self.call("apply-run", *self.run_base(drift))["reason"] == "workspace_drift"
        assert source.read_bytes() == preserved
        self.call("rollback-capability", *self.base(v2), "--digest", v2["manifest_digest"],
                  "--expected-revision", str(self.revision()), expected_error="superseded_version")
        rolled_back = self.call("rollback-capability", *self.base(v1), "--digest", v1["manifest_digest"],
                                "--expected-revision", str(self.revision()))
        assert rolled_back["state"] == "enabled" and self.discover("mobile.next")["preview"]["reason"] == "missing_default"
        assert source.read_bytes() == preserved
        paused = self.call("pause-capability", *self.base(v1), "--expected-revision", str(self.revision()))
        assert paused["state"] == "paused" and self.discover("mobile.next", default=True)["reason"] == "no_enabled_capability"
        assert self.call("activate-capability", *self.base(v1), "--digest", v1["manifest_digest"],
                         "--expected-revision", str(paused["revision"]))["state"] == "enabled"
        assert self.call("plan-run", *self.project(), "--request-id", "after-rollback",
                         body={"intent": "add_boolean_flag", "key": "mobile.next", "default": True})["write_authorized"] is False
        audit = self.call("corrections", *self.project())
        assert audit["corrections"][0]["candidate_version"] == v3["version"]
        summary = {"host": "codex_cli_loopback_fixture" if self.host else "structured_fixture",
                   "validation_cases": {f"v{draft['version']}": report["passed"] for draft, report in
                                        ((v1, report1), (v2, report2), (v3, report3))},
                   "heldout_task_2": {"key": "mobile.share", "value": False, "state": run2["state"]},
                   "heldout_task_3": {"key": "mobile.feedback", "value": True, "state": run3["state"]},
                   "old_implicit_plan_blocked": True, "other_module_unaffected": True, "explicit_override": True,
                   "retries_preserved_bytes": True, "drift_preserved_bytes": True, "rollback_restored_question": True,
                   "rollback_preserved_business_changes": True, "pause_resume": True, "write_grant_not_inherited": True}
        if self.host:
            summary.update(reuse_skill=self.host.reuse_skill, host_tool_calls=self.host.executions,
                           structured_host_responses=len(self.host.structured),
                           structured_schemas_forwarded=all(item["schema"] for item in self.host.structured),
                           explicit_learning_skill_bodies_seen=all(item["skill_content"] for item in self.host.structured))
        if output is not None:
            output.mkdir(parents=True)
            try:
                for draft, report in ((v1, report1), (v2, report2), (v3, report3)):
                    self.export(draft, output / f"v{draft['version']}")
                    (output / f"validation-v{draft['version']}.json").write_text(json.dumps(report, indent=2) + "\n")
                for name, item in (("summary", summary), ("run-v2", run2), ("run-v3", run3), ("corrections", audit),
                                   ("registry-after", json.loads(preserved))):
                    (output / f"{name}.json").write_text(json.dumps(item, ensure_ascii=False, indent=2) + "\n")
            except Exception:
                shutil.rmtree(output)
                raise
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-check", action="store_true")
    parser.add_argument("--output", type=Path, help="将合成版本、运行步骤和报告导出到新目录")
    args = parser.parse_args()
    if args.output is not None and (args.output.exists() or args.output.is_symlink()):
        raise SystemExit("output_exists")
    with tempfile.TemporaryDirectory(prefix="once-m3-demo-") as temporary:
        root = Path(temporary).resolve()
        if args.host_check:
            with ThreadingHTTPServer(("127.0.0.1", 0), ToolFixture) as model:
                model.observations = []
                model.commands = []
                thread = threading.Thread(target=model.serve_forever, daemon=True)
                thread.start()
                try:
                    host_root = root / "host"
                    host_root.mkdir()
                    host = ReuseHost(host_root, model)
                    try:
                        result = M3Demo(root, host.probe.workspace, host).run(args.output)
                    finally:
                        host.close()
                finally:
                    model.shutdown()
                    thread.join()
        else:
            workspace = root / "workspace"
            workspace.mkdir()
            result = M3Demo(root, workspace, None).run(args.output)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

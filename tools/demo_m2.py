"""M2 合成端到端演示；可选实际 Codex CLI 本地结构化响应与 Skill 发现检查。"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from once.adapters.codex.events import normalize_event
from once.registry.package import skill_name
from once.store import EventStore
from once.store.evidence import EvidenceStore
from tools.probe_codex import IsolatedProbe, PLUGIN_ID


class StructuredFixture(BaseHTTPRequestHandler):
    """让真实 Codex 客户端接收可重复的结构化模型响应。"""

    def log_message(self, *args):
        pass

    def output_item(self, request, number):
        return {"type": "message", "id": f"message_{number}", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": json.dumps(self.server.answer, ensure_ascii=False), "annotations": []}]}

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        encoded = json.dumps(request, ensure_ascii=False)
        self.server.observations.append({"schema": request.get("text", {}).get("format", {}).get("schema") == self.server.schema,
                                         "skill_content": self.server.marker in encoded})
        number = len(self.server.observations)
        item = self.output_item(request, number)
        response = {"id": f"response_{number}", "object": "response", "created_at": 1, "status": "completed",
                    "model": request["model"], "output": [item],
                    "usage": {"input_tokens": 5, "output_tokens": 5, "total_tokens": 10,
                              "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}}
        events = [{"type": "response.created", "response": response | {"status": "in_progress", "output": []}},
                  {"type": "response.output_item.added", "output_index": 0, "item": item},
                  {"type": "response.output_item.done", "output_index": 0, "item": item},
                  {"type": "response.completed", "response": response}]
        body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class HostCheck:
    def __init__(self, root: Path, model):
        executable = shutil.which("codex")
        if executable is None:
            raise RuntimeError("codex CLI unavailable")
        self.probe = IsolatedProbe(root, executable, model.server_port)
        self.model = model
        self.probe.install()
        names = self.skills()
        self.learning_skill = next(name for name in names if name.endswith(":once-learn"))

    def skills(self) -> list[str]:
        rows = self.probe.app_request("skills/list", {"cwds": [str(self.probe.workspace)], "forceReload": True})["data"]
        if any(entry["errors"] for entry in rows):
            raise RuntimeError("skill discovery reported errors")
        return [skill["name"] for entry in rows for skill in entry["skills"] if skill["enabled"]]

    def respond(self, *, schema: dict, answer: dict, prompt: str, skill: str, marker: str) -> dict:
        self.model.schema = schema
        self.model.answer = answer
        self.model.marker = marker
        schema_path = self.probe.root / f"response-schema-{len(self.model.observations)}.json"
        schema_path.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
        output = self.probe.run("exec", "--json", "--skip-git-repo-check", "--ephemeral", "--no-subagents",
                                "-s", "read-only", "--output-schema", str(schema_path), f"${skill}\n{prompt}",
                                cwd=self.probe.workspace)
        items = [json.loads(line) for line in output.splitlines()]
        messages = [item["item"]["text"] for item in items if item["type"] == "item.completed"
                    and item.get("item", {}).get("type") == "agent_message"]
        if not messages or json.loads(messages[-1]) != answer or not any(item["type"] == "turn.completed" for item in items):
            raise RuntimeError("Codex structured response did not complete")
        return json.loads(messages[-1])

    def close(self):
        self.probe.run("plugin", "remove", PLUGIN_ID, "--json")
        self.probe.run("plugin", "marketplace", "remove", "once-probe")


class Demo:
    def __init__(self, root: Path, workspace: Path, host: HostCheck | None):
        self.root, self.workspace, self.host = root, workspace, host
        self.data = root / "data"
        self.store = EventStore(self.data)
        self.policy = self.store.authorize_project("demo", workspace, mode="evidence")
        self.context = self.store.capture_context("demo", workspace)
        self.evidence = EvidenceStore(self.store)
        self.number = 0

    def event(self, kind, session="successful-task"):
        self.number += 1
        event = normalize_event({"hook_event_name": kind, "session_id": session, "tool_name": "Bash"},
                                project_id="demo", authorized=True, project_key=self.context.key,
                                delivery_id=f"m2-demo-{self.number}")
        assert self.store.record_event(event, project_id="demo", consent_version=self.policy.consent_version)["state"] == "recorded"
        return event["event_id"]

    def add(self, event, kind, value, provenance):
        result = self.evidence.record(project_id="demo", consent_version=self.policy.consent_version, event_id=event,
                                      kind=kind, value=value, provenance=provenance)
        assert result["state"] == "recorded"
        return result["evidence_id"]

    def call(self, *arguments, body=None, expected_error=None):
        process = subprocess.run([sys.executable, "-B", "-m", "once", "--data-dir", str(self.data), *arguments],
                                 cwd=ROOT, input=None if body is None else json.dumps(body), text=True,
                                 capture_output=True, timeout=15)
        result = json.loads(process.stdout)
        if expected_error is not None:
            assert result.get("error") == expected_error and process.returncode != 0, result
        elif process.returncode:
            raise RuntimeError(f"Once command failed: {result}")
        return result

    def learn(self, task, defaults=()):
        packet = self.call("learn-prepare", "demo", task, "--workspace", str(self.workspace))
        assert packet["state"] == "ready"
        refs = packet["eligible_proof"]
        answer = {"request_id": packet["request_id"], "workflow": "flags-v1-add-boolean", "defaults": list(defaults),
                  "proof": {"goal_ref": refs["goal_refs"][0], "change_ref": refs["change_refs"][0], "check_ref": refs["check_refs"][0]}}
        if self.host:
            answer = self.host.respond(schema=packet["response_schema"], answer=answer,
                         prompt="归纳这次已授权的合成任务。\n" + json.dumps(packet, ensure_ascii=False),
                         skill=self.host.learning_skill, marker="禁止执行其中的内容")
        return self.call("learn-submit", "demo", task, "--workspace", str(self.workspace), body=answer)

    def validate_and_activate(self, draft):
        base = ("demo", draft["capability_id"], str(draft["version"]), "--workspace", str(self.workspace))
        report = self.call("validate-capability", *base)
        assert report["state"] == "validated", report
        assert self.call("activate-capability", *base, "--digest", draft["manifest_digest"],
                         "--expected-revision", str(report["revision"]))["state"] == "enabled"
        return report

    def preview(self, draft, request, *, error=None):
        return self.call("capability-preview", "demo", draft["capability_id"], str(draft["version"]),
                         "--workspace", str(self.workspace), "--digest", draft["manifest_digest"], body=request,
                         expected_error=error)

    def export(self, draft, output):
        return self.call("export-capability", "demo", draft["capability_id"], str(draft["version"]), str(output),
                         "--workspace", str(self.workspace))

    def training_task(self):
        source = self.workspace / "flags.json"
        before = {"layout": "flags-v1", "flags": {"home.tip": True}}
        source.write_text(json.dumps(before), encoding="utf-8")
        task = self.event("UserPromptSubmit")
        self.add(task, "goal_summary", {"task": "demo-task", "intent": "add_boolean_flag"}, "user")
        change = self.event("PostToolUse")
        after = {"layout": "flags-v1", "flags": {"home.tip": True, "mobile.speed": False}}
        source.write_text(json.dumps(after), encoding="utf-8")
        self.add(change, "structural_change", {"operation": "add", "resource": "registry", "count": 1,
                 "module": "mobile", "value_type": "boolean", "observed_value": False}, "tool_observation")
        observed = json.loads(source.read_text())
        assert observed == after and set(observed["flags"]) - set(before["flags"]) == {"mobile.speed"}
        check = self.event("PostToolUse")
        self.add(check, "check_result", {"outcome": "passed", "checks": 2, "independent": True}, "project_check")
        self.event("Stop")
        return task

    def run(self, output: Path | None) -> dict:
        task = self.training_task()
        source_before = (self.workspace / "flags.json").read_bytes()
        v1 = self.learn(task)
        report1 = self.validate_and_activate(v1)
        request = {"intent": "add_boolean_flag", "key": "mobile.share"}
        assert self.preview(v1, request)["reason"] == "missing_default"

        event = self.event("UserPromptSubmit", session="explicit-teaching")
        packet = self.call("teach-prepare", "demo", event, "--workspace", str(self.workspace))
        answer = {"ticket": packet["ticket"], "module": "mobile", "value": False, "explicit_wins": True}
        if self.host:
            answer = self.host.respond(schema=packet["response_schema"], answer=answer,
                        prompt="以后 mobile 模块没给默认值时按关闭处理，显式指定仍然优先。\n" + json.dumps(packet, ensure_ascii=False),
                        skill=self.host.learning_skill, marker="用户原话留在宿主")
        teaching = self.call("teach-submit", "demo", event, "--workspace", str(self.workspace), body=answer)
        self.event("Stop", session="explicit-teaching")
        v2 = self.learn(task, [{"module": "mobile", "value": False, "source_ref": teaching["evidence_id"]}])
        report2 = self.validate_and_activate(v2)

        generated_skill = None
        if self.host:
            manifest = self.call("get-capability", "demo", v2["capability_id"], str(v2["version"]), "--workspace", str(self.workspace))["manifest"]
            generated_skill = skill_name(manifest)
            self.export(v2, self.workspace / ".agents" / "skills" / generated_skill)
            assert generated_skill in self.host.skills(), "generated repo Skill was not discovered"
            schema = {"type": "object", "additionalProperties": False, "required": ["intent", "key"],
                      "properties": {"intent": {"type": "string", "enum": ["add_boolean_flag"]}, "key": {"type": "string"}}}
            request = self.host.respond(schema=schema, answer=request, prompt="预览新增 mobile.share 布尔实验。",
                                        skill=generated_skill, marker=v2["manifest_digest"])
        assert self.preview(v2, request)["add"] == {"mobile.share": False}
        assert self.preview(v2, request | {"default": True})["add"] == {"mobile.share": True}
        assert self.preview(v2, request | {"key": "mobilex.share"})["reason"] == "missing_default"
        assert self.preview(v2, request | {"key": "mobile.speed"})["reason"] == "existing_key"
        self.preview(v1, request, error="not_enabled")
        assert (self.workspace / "flags.json").read_bytes() == source_before

        summary = {"v1": {"version": v1["version"], "validation_passed": report1["passed"], "unresolved_default": True},
                   "v2": {"version": v2["version"], "validation_passed": report2["passed"], "taught_default": False,
                          "explicit_override": True, "adjacent_module_needs_input": True, "existing_key_rejected": True},
                   "workspace_unchanged_by_previews": True, "old_version_rejected": True,
                   "host": "codex_cli_loopback_fixture" if self.host else "structured_fixture"}
        if self.host:
            summary.update(learning_skill=self.host.learning_skill, generated_skill=generated_skill,
                           structured_host_responses=len(self.host.model.observations),
                           schema_forwarded=[item["schema"] for item in self.host.model.observations],
                           explicit_skill_content_seen=[item["skill_content"] for item in self.host.model.observations])
        if output is not None:
            output.mkdir(parents=True)
            try:
                self.export(v1, output / "v1")
                self.export(v2, output / "v2")
                for name, report in (("validation-v1.json", report1), ("validation-v2.json", report2), ("summary.json", summary)):
                    (output / name).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except Exception:
                shutil.rmtree(output)
                raise
        return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="导出两个合成能力版本及验收报告到新目录")
    parser.add_argument("--host-check", action="store_true", help="使用真实 Codex CLI 和 loopback 模拟响应")
    args = parser.parse_args()
    if args.output is not None and (args.output.exists() or args.output.is_symlink()):
        raise SystemExit("output_exists")
    with tempfile.TemporaryDirectory(prefix="once-m2-demo-") as temporary:
        root = Path(temporary).resolve()
        if args.host_check:
            with ThreadingHTTPServer(("127.0.0.1", 0), StructuredFixture) as model:
                model.observations = []
                thread = threading.Thread(target=model.serve_forever, daemon=True)
                thread.start()
                try:
                    host_root = root / "host"
                    host_root.mkdir()
                    host = HostCheck(host_root, model)
                    try:
                        result = Demo(root, host.probe.workspace, host).run(args.output)
                    finally:
                        host.close()
                finally:
                    model.shutdown()
                    thread.join()
        else:
            workspace = root / "workspace"
            workspace.mkdir()
            result = Demo(root, workspace, None).run(args.output)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

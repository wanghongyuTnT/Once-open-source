"""使用一次性配置和 loopback Messages 夹具验证真实 Claude Code。"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from once.adapters.claude.plugin import build_plugin
from once.bridge.execution import ExecutionService
from once.scheduler.service import SchedulerService
from once.store import EventStore
from once.store.evidence import utc_time
from once.store.queue import EventQueue
from tools.demo_m3 import M3Demo
from tools.probe_codex import linux_container_isolated


class MessagesFixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/v1/messages/count_tokens":
            self._json({"input_tokens": 5})
            return
        if path != "/v1/messages":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = self.server
        number = model.requests
        model.requests += 1
        block, stop_reason = self.output_block(request, number)
        usage = {"input_tokens": 5, "output_tokens": 5, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        message = {"id": f"msg_once_{number}", "type": "message", "role": "assistant", "model": request["model"],
                   "content": [block], "stop_reason": stop_reason, "stop_sequence": None, "usage": usage}
        if not request.get("stream"):
            self._json(message)
            return
        start_block = dict(block)
        if block["type"] == "tool_use":
            start_block["input"] = {}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        else:
            start_block["text"] = ""
            delta = {"type": "text_delta", "text": block["text"]}
        events = [
            {"type": "message_start", "message": message | {"content": [], "stop_reason": None, "usage": usage | {"output_tokens": 0}}},
            {"type": "content_block_start", "index": 0, "content_block": start_block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None}, "usage": {"output_tokens": 5}},
            {"type": "message_stop"},
        ]
        body = "".join(f"event: {item['type']}\ndata: {json.dumps(item)}\n\n" for item in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def output_block(self, request, number):
        model = self.server
        content = json.dumps(request, ensure_ascii=False)
        model.skill_seen |= "once:once-learn" in content or "once-learn" in content
        tools = request.get("tools", [])
        if model.command is not None and not model.sent and any(tool.get("name") == "Bash" for tool in tools):
            model.sent = True
            model.tool_id = f"toolu_once_{number:06d}"
            block = {"type": "tool_use", "id": model.tool_id, "name": "Bash",
                     "input": {"command": model.command, "description": "Run the synthetic Once check"}}
            stop_reason = "tool_use"
        else:
            if model.sent:
                model.result_seen |= model.tool_id in content and "tool_result" in content
                model.marker_seen |= model.marker is None or any(
                    item.get("type") == "tool_result" and item.get("tool_use_id") == model.tool_id
                    and model.marker in json.dumps(item.get("content"), ensure_ascii=False)
                    for message in request.get("messages", []) if isinstance(message.get("content"), list)
                    for item in message["content"] if isinstance(item, dict))
            block = {"type": "text", "text": "once synthetic turn complete"}
            stop_reason = "end_turn"
        return block, stop_reason

    def _json(self, value):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ClaudeProbe:
    def __init__(self, root, model):
        self.root, self.model = root, model
        self.claude = shutil.which("claude")
        if not self.claude:
            raise RuntimeError("Claude Code unavailable")
        self.prefix = []
        if sys.platform == "darwin":
            self.prefix = self._macos_isolation(model.server_port)
        elif not linux_container_isolated():
            raise RuntimeError("Use macOS or a disposable Linux Docker container with --network none")
        self.workspace, self.outside, self.home, self.config = (root / name for name in ("workspace", "outside", "home", "config"))
        for path in (self.workspace, self.outside, self.home, self.config):
            path.mkdir()
        self.data = root / "data"
        self.plugin = build_plugin(root / "plugin")
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.config),
                    "TMPDIR": str(root), "LANG": "en_US.UTF-8", "TERM": "dumb", "ONCE_DATA_DIR": str(self.data),
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{model.server_port}",
                    "ANTHROPIC_AUTH_TOKEN": "once-loopback-fixture", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1", "DISABLE_AUTOUPDATER": "1"}

    @staticmethod
    def _macos_isolation(port):
        sandbox = shutil.which("sandbox-exec")
        if sandbox is None:
            raise RuntimeError("macOS sandbox-exec unavailable")
        actual_home = Path.home().resolve()
        # 限制实际 CLI 到本地模型端口，并禁止访问当前用户的 Claude 配置与钥匙串。
        restricted = [actual_home / ".claude", actual_home / ".claude.json", actual_home / "Library" / "Keychains"]
        blocked_reads = " ".join("(subpath " + json.dumps(str(path)) + ")" for path in restricted)
        profile = (
            "(version 1) (allow default) (deny network*) "
            f'(allow network-outbound (remote ip "localhost:{port}")) '
            '(deny mach-lookup (global-name "com.apple.securityd") (global-name "com.apple.SecurityServer")) '
            f"(deny file-write* (subpath {json.dumps(str(actual_home))})) "
            f"(deny file-read* {blocked_reads})"
        )
        return [sandbox, "-p", profile]

    def run(self, arguments, cwd):
        result = subprocess.run([*self.prefix, self.claude, *arguments], cwd=cwd, env=self.env,
                                stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=30)
        if result.returncode:
            # 仅输出固定合成测试的错误类别，无会话正文。
            diagnostic = next((line for line in result.stderr.splitlines() if line.strip()), "")
            raise RuntimeError(f"Claude isolated CLI failed ({result.returncode}): {diagnostic[:200]}")
        return result.stdout

    def turn(self, *, enabled=True, directory=None, session=None, resume=False, command="printf once-claude-probe",
             marker=None, setting_sources="project"):
        model = self.model
        model.command, model.sent, model.result_seen, model.skill_seen = command, False, False, False
        model.marker, model.marker_seen = marker, False
        args = ["-p", "--output-format", "stream-json", "--verbose", "--setting-sources", setting_sources,
                "--strict-mcp-config", "--model", "claude-sonnet-4-6", "--permission-mode", "dontAsk",
                "--tools", "Bash", "--allowedTools", "Bash(printf *)", "Bash(false)", "Bash(python3 *)"]
        if enabled:
            args.extend(("--plugin-dir", str(self.plugin)))
        if session:
            args.extend(("--resume" if resume else "--session-id", session))
        args.extend(("--", "Run the authorized synthetic Once check."))
        raw = self.run(args, directory or self.workspace)
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
        initial = next(row for row in records if row.get("type") == "system" and row.get("subtype") == "init")
        final = next(row for row in reversed(records) if row.get("type") == "result")
        if final.get("is_error") is True or not model.sent or not model.result_seen:
            raise RuntimeError("actual Claude tool turn incomplete")
        if marker is not None and not model.marker_seen:
            raise RuntimeError("Once result marker not observed in Claude tool output")
        skills = initial.get("skills", []) + initial.get("slash_commands", [])
        skill_discovered = any(isinstance(name, str) and "once-learn" in name for name in skills) or model.skill_seen
        return final["session_id"], skill_discovered

    def lifecycle(self):
        store = EventStore(self.data)
        store.authorize_project("demo", self.workspace, mode="evidence")
        queue = EventQueue(store)
        self.turn(enabled=False)
        if queue.pending_count("demo"):
            raise RuntimeError("disabled Claude plugin captured events")
        initial, skill = self.turn(session=str(uuid.uuid4()))
        first = queue.drain()
        if first["recorded"] != 3 or not skill:
            raise RuntimeError(f"Claude plugin observation incomplete: events={first['recorded']}, skill={skill}")
        self.turn(session=initial, resume=True)
        if queue.drain()["recorded"] != 3:
            raise RuntimeError("Claude resumed events missing")
        self.turn(session=str(uuid.uuid4()), command="false")
        if queue.drain()["recorded"] != 3:
            raise RuntimeError("Claude failed tool observation missing")
        rows = store.list_events("demo")
        if len(rows) != 9 or {row["host"] for row in rows} != {"claude-code"}:
            raise RuntimeError("unexpected Claude event mapping")
        if len({row["session_ref"] for row in rows}) != 2 or len({row["session_ref"] for row in rows[:6]}) != 1:
            raise RuntimeError("Claude session correlation failed")
        self.turn(directory=self.outside)
        if queue.pending_count("demo"):
            raise RuntimeError("unapproved Claude project captured events")
        offline = store.database.path.with_suffix(".offline")
        store.database.path.rename(offline)
        try:
            self.turn()
        finally:
            offline.rename(store.database.path)
        self.turn(enabled=False)
        if queue.pending_count("demo") or len(store.list_events("demo")) != 9:
            raise RuntimeError("Claude observation remained after plugin removal or outage")
        return {"installed_per_session": True, "skill_discovered": True, "events": 9, "sessions": 2,
                "resumed_session_correlated": True, "failed_tool_observed": True, "outside_events": 0,
                "disabled_events": 0, "service_outage_turn_completed": True, "plugin_removed_next_session": True}

    def once_command(self, *arguments, body=None, marker):
        command = shlex.join(["python3", "-B", str(self.plugin / "scripts" / "once_cli.py"),
                              "--data-dir", str(self.data), *arguments])
        if body is not None:
            command = shlex.join(["printf", "%s", json.dumps(body)]) + " | " + command
        self.turn(command=command, marker=marker)

    def cross_host(self):
        # 在同一个数据目录中生成含 Codex 来源的已验证能力，再交给 Claude Code 领取。
        demo = M3Demo(self.root, self.workspace, None)
        task = demo.training_task()
        rule = demo.teaching("mobile", False)
        draft = demo.learn(task, [rule])
        demo.validate_and_activate(draft)
        scheduler = SchedulerService(demo.store)
        scope = {"project_id": "demo", "workspace": self.workspace}
        request = {"intent": "add_boolean_flag", "key": "mobile.claude"}
        created = scheduler.create(**scope, schedule_id="claude-job", request={
            "host": "claude-code", "trigger": {"type": "timer", "at": utc_time().isoformat()}, "ttl_seconds": 600,
            "task": {"kind": "reuse_flag", "request": request}})
        assert created["state"] == "created" and scheduler.tick()["queued"] == 1
        pending = scheduler.list(**scope)["tasks"][0]
        identity = pending["task_id"]
        common = ("demo", "--workspace", str(self.workspace))
        self.once_command("schedule-inbox", *common, "--host", "claude-code", marker=identity)
        self.once_command("schedule-claim", "demo", identity, "--workspace", str(self.workspace), "--host", "claude-code",
                          "--consumer-id", "claude-fixture-consumer", marker="claimed")
        execution = ExecutionService(demo.store)
        claim = scheduler.claim(**scope, task_id=identity, host="claude-code", consumer_id="claude-fixture-consumer")
        assert claim["state"] == "claimed"
        self.once_command("plan-run", *common, "--request-id", identity, "--version", str(draft["version"]),
                          "--digest", draft["manifest_digest"], body=request, marker="planned")
        plan = execution.plan(**scope, request_id=identity, request=request)
        assert plan["state"] == "planned"
        grant = execution.grant_write(**scope, capability_id=draft["capability_id"], version=draft["version"],
                                      manifest_digest=draft["manifest_digest"])
        assert grant["state"] == "granted"
        assert execution.confirm(**scope, run_id=plan["run_id"], manifest_digest=draft["manifest_digest"])["state"] == "confirmed"
        self.once_command("apply-run", "demo", plan["run_id"], "--workspace", str(self.workspace), marker="succeeded")
        self.once_command("schedule-complete", "demo", identity, "--workspace", str(self.workspace),
                          body={"ticket": claim["ticket"], "outcome": "succeeded", "run_id": plan["run_id"]}, marker="completed")
        final = scheduler.list(**scope)["tasks"][0]
        assert final["state"] == "completed"
        assert json.loads((self.workspace / "flags.json").read_text())["flags"]["mobile.claude"] is False
        assert {row["host"] for row in demo.store.list_events("demo")} == {"codex", "claude-code"}
        return {"shared_data": True, "codex_learned_claude_reused": True, "scheduled_task": final["state"],
                "output": {"mobile.claude": False}, "actual_host_tool_calls": 5}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="once-claude-probe-") as temporary:
        root = Path(temporary).resolve()
        with ThreadingHTTPServer(("127.0.0.1", 0), MessagesFixture) as model:
            model.requests = 0
            thread = threading.Thread(target=model.serve_forever, daemon=True)
            thread.start()
            try:
                probe = ClaudeProbe(root, model)
                version = probe.run(["--version"], root).strip()
                report = probe.lifecycle()
                cross = probe.cross_host()
                print(json.dumps({"claude": version, "model": "loopback_fixture", "requests": model.requests}
                                 | report | {"cross_host": cross}, indent=2))
            finally:
                model.shutdown()
                thread.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

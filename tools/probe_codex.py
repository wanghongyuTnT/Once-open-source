"""在一次性配置中验证本地 Codex CLI；--run-hooks 运行已审查的合成生命周期。"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from once.adapters.codex.plugin import build_marketplace
from once.store import EventStore
from once.store.queue import EventQueue


PLUGIN_ID = "once@once-probe"


def linux_container_isolated():
    return (sys.platform == "linux" and Path("/.dockerenv").is_file()
            and {name for _, name in socket.if_nameindex()} == {"lo"})


class MockResponses(BaseHTTPRequestHandler):
    """只在 loopback 返回预设工具调用和完成消息，无外部模型请求。"""

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        number = self.server.total
        self.server.total += 1
        if self.server.turn_requests == 0:
            if not any(tool.get("name") == "exec_command" for tool in request.get("tools", [])):
                self.send_error(400)
                return
            item = {"type": "function_call", "id": f"fc_{number}", "call_id": f"call_{number}",
                    "name": "exec_command", "arguments": '{"cmd":"printf once-probe"}', "status": "completed"}
        else:
            item = {"type": "message", "id": f"msg_{number}", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": "probe complete", "annotations": []}]}
        self.server.turn_requests += 1
        response = {"id": f"response_{number}", "object": "response", "created_at": 1,
                    "status": "completed", "model": request["model"], "output": [item],
                    "usage": {"input_tokens": 5, "output_tokens": 5, "total_tokens": 10,
                              "input_tokens_details": {"cached_tokens": 0},
                              "output_tokens_details": {"reasoning_tokens": 0}}}
        events = [
            {"type": "response.created", "response": response | {"output": [], "status": "in_progress"}},
            {"type": "response.output_item.added", "output_index": 0, "item": item},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": response},
        ]
        body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class IsolatedProbe:
    def __init__(self, root: Path, codex: str, port: int, *, use_container_isolation=False):
        if use_container_isolation and not linux_container_isolated():
            raise RuntimeError("Use a disposable Linux Docker container with --network none")
        # Nested user namespaces may be disabled by Docker. This fixture runs
        # only its fixed synthetic command inside the network-isolated container.
        self.sandbox_mode = "danger-full-access" if use_container_isolation else "read-only"
        self.root = root
        self.codex = codex
        self.home = root / "home"
        self.codex_home = root / "codex"
        self.workspace = root / "workspace"
        self.outside = root / "outside"
        self.marketplace = root / "marketplace"
        for path in (self.home, self.codex_home, self.workspace, self.outside):
            path.mkdir()
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "CODEX_HOME": str(self.codex_home),
                    "TMPDIR": str(root), "LANG": "en_US.UTF-8", "TERM": "dumb"}
        (self.codex_home / "config.toml").write_text(f'''model = "once-fixture-model"
model_provider = "once_mock"
approval_policy = "never"
sandbox_mode = "{self.sandbox_mode}"
web_search = "disabled"
cli_auth_credentials_store = "file"
[analytics]
enabled = false
[model_providers.once_mock]
name = "Once synthetic loopback"
base_url = "http://127.0.0.1:{port}/v1"
wire_api = "responses"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
''', encoding="utf-8")

    def run(self, *arguments, cwd=None):
        process = subprocess.run([self.codex, *arguments], cwd=cwd or self.root, env=self.env,
                                 stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=30)
        if process.returncode:
            raise RuntimeError(f"codex {arguments[0]} failed: {process.returncode}\n{process.stderr[:800]}")
        return process.stdout

    def install(self):
        build_marketplace(self.marketplace, name="once-probe")
        self.run("plugin", "marketplace", "add", str(self.marketplace), "--json")
        metadata = json.loads(self.run("plugin", "add", PLUGIN_ID, "--json"))
        if metadata["pluginId"] != PLUGIN_ID or not Path(metadata["installedPath"]).is_dir():
            raise RuntimeError("plugin installation not observed")
        self.installed_path = Path(metadata["installedPath"]).resolve()

    def app_request(self, method: str, parameters: dict) -> dict:
        server = subprocess.Popen([self.codex, "app-server", "--listen", "stdio://"], cwd=self.workspace,
                                  env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, bufsize=0)
        buffer = bytearray()

        def send(message):
            server.stdin.write((json.dumps(message) + "\n").encode())
            server.stdin.flush()

        def read_for(identifier):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if b"\n" in buffer:
                    line, _, remaining = buffer.partition(b"\n")
                    buffer[:] = remaining
                    result = json.loads(line)
                    if result.get("id") == identifier:
                        return result["result"]
                    continue
                ready, _, _ = select.select([server.stdout], [], [], max(0, deadline - time.monotonic()))
                chunk = os.read(server.stdout.fileno(), 65536) if ready else b""
                if not chunk:
                    break
                buffer.extend(chunk)
            raise RuntimeError("app-server response missing")

        try:
            send({"method": "initialize", "id": 1, "params": {"clientInfo": {"name": "once_probe", "version": "0.1.0"},
                  "capabilities": {"experimentalApi": True}}})
            read_for(1)
            send({"method": "initialized", "params": {}})
            send({"method": method, "id": 2, "params": parameters})
            return read_for(2)
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
            server.stdin.close()
            server.stdout.close()

    def hooks(self) -> list[dict]:
        entries = self.app_request("hooks/list", {"cwds": [str(self.workspace)]})["data"]
        if any(entry["errors"] for entry in entries):
            raise RuntimeError("hook discovery reported errors")
        return [hook for entry in entries for hook in entry["hooks"]]

    def turn(self, model, *, approved: bool, directory=None, resume: str | None = None):
        model.turn_requests = 0
        args = ["exec", "--json", "--skip-git-repo-check"]
        if resume is None:
            args.extend(("--no-subagents", "-s", self.sandbox_mode))
        if approved:
            # 仅用于用户已审查的、一次性隔离测试；没有持久化 Hook 信任。
            args.append("--dangerously-bypass-hook-trust")
        if resume:
            args.extend(("resume", resume))
        args.append("Run the synthetic once-probe check.")
        before = time.monotonic()
        events = [json.loads(line) for line in self.run(*args, cwd=directory or self.workspace).splitlines()]
        duration = round((time.monotonic() - before) * 1000)
        if not any(event["type"] == "turn.completed" for event in events) or model.turn_requests != 2:
            raise RuntimeError("synthetic turn did not complete")
        if not any((event.get("item") or {}).get("type") == "command_execution"
                   and event["item"].get("exit_code") == 0 for event in events):
            raise RuntimeError("synthetic Bash call did not complete")
        thread_id = next(event["thread_id"] for event in events if event["type"] == "thread.started")
        return thread_id, duration

    def lifecycle(self, model) -> dict:
        # 已在 0.179.0 的隔离执行中实测，该版本 legacy 插件使用此目录布局。
        data = self.codex_home / "plugins" / "data" / "once-once-probe"
        store = EventStore(data)
        store.authorize_project("demo", self.workspace)
        queue = EventQueue(store)
        _, baseline_ms = self.turn(model, approved=False)
        if queue.pending_count("demo") != 0:
            raise RuntimeError("untrusted hook wrote events")
        thread_id, approved_ms = self.turn(model, approved=True)
        if queue.drain()["recorded"] != 3:
            raise RuntimeError("expected three real host events")
        recorded = store.list_events("demo")
        if [(row["kind"], row["tool"]) for row in recorded] != [
            ("request", None), ("tool_finished", "shell"), ("checkpoint", None)
        ] or len({row["session_ref"] for row in recorded}) != 1:
            raise RuntimeError("unexpected real host event mapping")
        resumed_id, _ = self.turn(model, approved=True, resume=thread_id)
        if resumed_id != thread_id or queue.drain()["recorded"] != 3:
            raise RuntimeError("expected resumed turn events")
        if len({row["session_ref"] for row in store.list_events("demo")}) != 1:
            raise RuntimeError("resumed session lost correlation")
        self.turn(model, approved=True)
        if queue.drain()["recorded"] != 3 or len({row["session_ref"] for row in store.list_events("demo")}) != 2:
            raise RuntimeError("new session was not isolated")
        self.turn(model, approved=True, directory=self.outside)
        if queue.pending_count("demo") != 0:
            raise RuntimeError("unapproved workspace captured events")
        offline = store.database.path.with_suffix(".offline")
        store.database.path.rename(offline)
        try:
            self.turn(model, approved=True)
            if store.database.path.exists():
                raise RuntimeError("hook recreated unavailable service")
        finally:
            offline.rename(store.database.path)
        if len(store.list_events("demo")) != 9 or queue.pending_count("demo") != 0:
            raise RuntimeError("unexpected capture after outage")
        return {"untrusted_events": 0, "approved_events": 9, "sessions": 2,
                "resumed_turn_correlated": True, "unapproved_events": 0, "service_outage_turn_completed": True,
                "baseline_turn_ms": baseline_ms, "approved_turn_ms": approved_ms,
                "model": "loopback_fixture", "trust": "reviewed_one_off"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-hooks", action="store_true", help="运行已授权的隔离 Hook 生命周期验证")
    args = parser.parse_args()
    codex = shutil.which("codex")
    if codex is None:
        raise SystemExit("codex CLI is unavailable")
    with tempfile.TemporaryDirectory(prefix="once-codex-probe-") as temporary:
        root = Path(temporary).resolve()
        with ThreadingHTTPServer(("127.0.0.1", 0), MockResponses) as model:
            model.total = 0
            model.turn_requests = 0
            thread = threading.Thread(target=model.serve_forever, daemon=True)
            thread.start()
            try:
                probe = IsolatedProbe(root, codex, model.server_port)
                version = probe.run("--version").strip()
                probe.install()
                try:
                    hooks = probe.hooks()
                    if len(hooks) != 3 or any(hook.get("pluginId") != PLUGIN_ID for hook in hooks):
                        raise RuntimeError("unexpected hook sources in isolated configuration")
                    if {hook["eventName"] for hook in hooks} != {"userPromptSubmit", "postToolUse", "stop"}:
                        raise RuntimeError("expected three plugin hooks")
                    if any(hook["trustStatus"] != "untrusted" for hook in hooks):
                        raise RuntimeError("unexpected initial trust status")
                    expected_command = f'python3 -B "{probe.installed_path / "hooks" / "observe.py"}"'
                    if any(hook.get("command") != expected_command or hook["timeoutSec"] != 3 for hook in hooks):
                        raise RuntimeError("hook definition differs from reviewed command")
                    report = {"codex": version, "installed": True, "hooks": sorted(hook["eventName"] for hook in hooks),
                              "initial_trust": "untrusted"}
                    if args.run_hooks:
                        report.update(probe.lifecycle(model))
                finally:
                    probe.run("plugin", "remove", PLUGIN_ID, "--json")
                    probe.run("plugin", "marketplace", "remove", "once-probe")
                if any(hook.get("pluginId") == PLUGIN_ID for hook in probe.hooks()):
                    raise RuntimeError("plugin hooks remained after uninstall")
                report["uninstalled"] = True
                report["loopback_model_requests"] = model.total
                print(json.dumps(report, ensure_ascii=False, indent=2))
            finally:
                model.shutdown()
                thread.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

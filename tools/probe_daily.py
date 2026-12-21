"""安装一次，在两个真实隔离宿主的普通对话中验收日常学习与复用。"""

from contextlib import contextmanager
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
from once.adapters.installation import build_daily_bundle
from once.adapters.packaging import local_python
from once.bridge.execution import ExecutionService
from once.registry.capabilities import CapabilityRegistry
from once.store import EventStore
from once.store.queue import EventQueue
from tools.demo_m3 import ToolFixture
from tools.probe_claude import ClaudeProbe, MessagesFixture
from tools.probe_codex import IsolatedProbe


MARKETPLACE = "once-daily-probe"
PLUGIN = "once@" + MARKETPLACE
MARKER = "Once daily capability context."


def strings(value):
    if type(value) is str:
        yield value
    elif type(value) is dict:
        for child in value.values():
            yield from strings(child)
    elif type(value) is list:
        for child in value:
            yield from strings(child)


def capability_packet(request):
    for value in strings(request):
        if MARKER in value and "Data: " in value:
            tail = value.split("Data: ", 1)[1]
            try:
                return json.JSONDecoder().raw_decode(tail)[0]
            except ValueError:
                continue
    return None


def command(plugin, *arguments, body=None):
    cli = shlex.join([str(plugin / "scripts" / "once"), *arguments])
    return cli if body is None else shlex.join(["printf", "%s", json.dumps(body)]) + " | " + cli


def plan_commands(plugin, workspace, packet, *, native_skill=False):
    assert packet and packet["state"] == "matched"
    match = packet["match"]
    skill = shlex.join(["cat", str(plugin / "skills" / "once-add-boolean-flag" / "SKILL.md")])
    plan = command(plugin, "plan-run", packet["project_id"], "--workspace", str(workspace),
                   "--request-id", packet["request_id"], "--version", str(match["version"]),
                   "--digest", match["manifest_digest"], body=packet["request"])
    if native_skill:
        skill = {"name": "Skill", "input": {"skill": "once:once-add-boolean-flag"}}
        return [(skill, None), (plan, "planned")]
    return [(skill, "每个逻辑请求生成一个稳定 request-id"), (plan, "planned")]


def normal_edit(key, value):
    script = ("import json,pathlib; p=pathlib.Path('flags.json'); d=json.loads(p.read_text()); "
              "d['flags'][" + repr(key) + "]=" + repr(value) + "; p.write_text(json.dumps(d)+'\\n'); print('added')")
    return shlex.join(["python3", "-c", script])


class DailyCodexFixture(ToolFixture):
    def output_item(self, request, number):
        model = self.server
        if model.first:
            model.first = False
            model.packet = capability_packet(request)
            model.initial_skill = "once-project" in json.dumps(request, ensure_ascii=False)
            if model.factory is not None:
                entries = model.factory(model.packet)
                model.commands = [{"cmd": entry[0]} for entry in entries]
                model.result_markers = [entry[1] for entry in entries]
        return super().output_item(request, number)


class DailyClaudeFixture(MessagesFixture):
    def output_block(self, request, number):
        model = self.server
        if not any(tool.get("name") == "Bash" for tool in request.get("tools", [])):
            return {"type": "text", "text": "synthetic auxiliary request complete"}, "end_turn"
        if model.first:
            model.first = False
            model.packet = capability_packet(request)
            model.initial_skill = "once-add-boolean-flag" in json.dumps(request, ensure_ascii=False)
            if model.factory is not None:
                model.commands = model.factory(model.packet)
        model.skill_body_seen |= "每个逻辑请求生成一个稳定 request-id" in json.dumps(request, ensure_ascii=False)
        if model.call_id is not None:
            result = next((item for message in request.get("messages", []) if isinstance(message.get("content"), list)
                           for item in message["content"] if isinstance(item, dict) and item.get("type") == "tool_result"
                           and item.get("tool_use_id") == model.call_id), None)
            expected = model.commands[model.index - 1][1]
            model.tool_results.append(result is not None and (expected is None or expected in json.dumps(result, ensure_ascii=False)))
        if model.index < len(model.commands):
            value = model.commands[model.index][0]
            model.index += 1
            model.call_id = f"toolu_daily_{number:06d}"
            if isinstance(value, dict):
                if not any(tool.get("name") == value["name"] for tool in request.get("tools", [])):
                    raise RuntimeError("Claude native Skill tool missing")
                return {"type": "tool_use", "id": model.call_id} | value, "tool_use"
            return {"type": "tool_use", "id": model.call_id, "name": "Bash",
                    "input": {"command": value, "description": "Run the synthetic project task"}}, "tool_use"
        model.call_id = None
        return {"type": "text", "text": "synthetic task complete"}, "end_turn"


@contextmanager
def server(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as service:
        service.requests = 0
        service.observations = []
        thread = threading.Thread(target=service.serve_forever, daemon=True)
        thread.start()
        try:
            yield service
        finally:
            service.shutdown()
            thread.join()


def set_turn(model, commands, factory):
    model.first, model.packet, model.call_id, model.initial_skill = True, None, None, False
    model.factory = factory
    model.tool_results = []
    model.index = model.command_index = 0
    model.schema, model.marker, model.answer = None, "once-project", {"done": True}
    model.skill_body_seen = False
    return model


def codex_turn(probe, model, prompt, commands=(), factory=None):
    set_turn(model, commands, factory)
    model.commands = [{"cmd": entry[0]} for entry in commands]
    model.result_markers = [entry[1] for entry in commands]
    raw = probe.run("exec", "--json", "--skip-git-repo-check", "--no-subagents",
                    "--dangerously-bypass-hook-trust",
                    prompt, cwd=probe.workspace)
    events = [json.loads(line) for line in raw.splitlines() if line]
    tools = [event["item"] for event in events if event["type"] == "item.completed"
             and event.get("item", {}).get("type") == "command_execution"]
    if (not any(event["type"] == "turn.completed" for event in events) or len(tools) != len(model.commands)
            or any(item["exit_code"] != 0 for item in tools) or model.tool_results != [True] * len(tools)):
        raise RuntimeError("Codex daily turn failed: " + json.dumps({
            "completed": any(event["type"] == "turn.completed" for event in events),
            "expected_tools": len(model.commands), "actual_tools": len(tools),
            "returns": model.tool_results,
            "tool_status": [{"exit": item.get("exit_code"), "output": item.get("aggregated_output", "")[-350:]} for item in tools],
        }, ensure_ascii=False))
    return tools


def claude_turn(probe, model, workspace, prompt, commands=(), factory=None, resume=None):
    set_turn(model, commands, factory)
    model.commands = list(commands)
    arguments = ["-p", "--output-format", "stream-json", "--verbose", "--setting-sources", "user,project",
                 "--strict-mcp-config", "--model", "claude-sonnet-4-6", "--permission-mode", "dontAsk",
                 "--tools", "Bash,Skill", "--allowedTools", "Bash(printf *)", "Bash(python3 *)", "Skill",
                 "Bash(" + str(probe.plugin / "scripts" / "once") + " *)"]
    if resume:
        arguments += ["--resume", resume]
    raw = probe.run(arguments + ["--", prompt], workspace)
    events = [json.loads(line) for line in raw.splitlines() if line.strip()]
    final = next(row for row in reversed(events) if row.get("type") == "result")
    if final.get("is_error") or model.tool_results != [True] * len(model.commands) or model.index != len(model.commands):
        tool_results = [item for row in events if isinstance(row.get("message"), dict) for item in row["message"].get("content", [])
                        if isinstance(item, dict) and item.get("type") == "tool_result"]
        raise RuntimeError("Claude daily turn failed: " + json.dumps({
            "packet_received": model.packet is not None, "skill": model.initial_skill, "first": model.first,
            "expected_tools": len(model.commands), "sent": model.index, "returns": model.tool_results,
            "is_error": final.get("is_error"), "subtype": final.get("subtype"),
            "results": [json.dumps(item.get("content"), ensure_ascii=False)[-350:] for item in tool_results]
        }, ensure_ascii=False))
    return final["session_id"]


def install_hosts(root, data, workspace, codex_model, claude_model):
    bundle = build_daily_bundle(root / "bundle", data, name=MARKETPLACE)
    executable = shutil.which("codex")
    if executable is None:
        raise RuntimeError("Codex CLI unavailable")
    codex_root, claude_root = root / "codex-host", root / "claude-host"
    codex_root.mkdir()
    claude_root.mkdir()
    codex = IsolatedProbe(codex_root, executable, codex_model.server_port)
    codex.workspace = workspace
    config = codex.codex_home / "config.toml"
    config.write_text(config.read_text().replace('sandbox_mode = "read-only"', 'sandbox_mode = "workspace-write"')
                      + "\n[sandbox_workspace_write]\nwritable_roots = [" + json.dumps(str(data)) + "]\n")
    claude = ClaudeProbe(claude_root, claude_model)
    claude.env.pop("ONCE_DATA_DIR", None)
    codex.run("plugin", "marketplace", "add", str(bundle / "codex"), "--json")
    installed = json.loads(codex.run("plugin", "add", PLUGIN, "--json"))
    codex_plugin = Path(installed["installedPath"])
    hooks = codex.hooks()
    expected_command = local_python() + f' -B "{codex_plugin / "hooks" / "observe.py"}"'
    assert len(hooks) == 3 and all(hook["trustStatus"] == "untrusted" and hook["command"] == expected_command for hook in hooks)
    claude.run(["plugin", "marketplace", "add", str(bundle / "claude"), "--scope", "user"], claude_root)
    claude.run(["plugin", "install", PLUGIN, "--scope", "user"], claude_root)
    listed = json.loads(claude.run(["plugin", "list", "--json"], claude_root))
    entry = next(row for row in listed if row.get("id") == PLUGIN)
    claude_plugin = Path(entry["installPath"])
    claude.plugin = claude_plugin
    for plugin in (codex_plugin, claude_plugin):
        assert json.loads((plugin / "once-runtime.json").read_text())["data_directory"] == str(data)
    return codex, claude, codex_plugin, claude_plugin


def run(root, codex_model, claude_model):
    data = root / "data"
    data.mkdir(mode=0o700)
    workspace = root / "workspace"
    workspace.mkdir()
    source = workspace / "flags.json"
    source.write_text('{"layout":"flags-v1","flags":{"home.tip":true}}\n')
    codex, claude, codex_plugin, claude_plugin = install_hosts(root, data, workspace, codex_model, claude_model)

    # 每次均使用普通用户话术，无 Skill 名、无数据目录参数或手工 worker。
    setup = command(codex_plugin, "enable-daily", "--workspace", str(workspace), "--mode", "evidence")
    codex_turn(codex, codex_model, "为这个测试项目启用 Once，允许本地结构化证据学习。",
               [(setup, "daily")])
    assert codex_model.initial_skill
    store = EventStore(data, create=False)
    project = store.project_status(workspace)["project_id"]
    assert store.project_status(workspace)["daily"]
    scope = {"project_id": project, "workspace": workspace}
    native_edit = normal_edit("mobile.daily_seed", False)
    codex_turn(codex, codex_model, "帮我新增 mobile.daily_seed 布尔实验，默认 false。", [(native_edit, "added")])
    assert codex_model.packet is None
    candidate = CapabilityRegistry(store).list_capabilities(**scope)["capabilities"][0]
    version = candidate["versions"][0]
    assert candidate["active_version"] is None and version["state"] == "validated"
    assert EventQueue(store).pending_count(project) == 0
    identity, digest = candidate["capability_id"], version["manifest_digest"]
    version_number = str(version["version"])
    activation = command(codex_plugin, "activate-capability", project, identity, version_number, "--workspace",
                         str(workspace), "--digest", digest, "--expected-revision", str(candidate["revision"]))
    codex_turn(codex, codex_model, "确认启用刚才独立验证通过的新增布尔实验经验。", [(activation, "enabled")])
    assert CapabilityRegistry(store).list_capabilities(**scope)["capabilities"][0]["active_version"] == version["version"]

    before = source.read_bytes()
    session = claude_turn(claude, claude_model, workspace, "帮我新增 mobile.daily_claude 布尔实验，默认 true。",
                          factory=lambda packet: plan_commands(claude_plugin, workspace, packet, native_skill=True))
    hint = claude_model.packet
    assert hint["project_id"] == project and hint["request"]["key"] == "mobile.daily_claude" and claude_model.initial_skill
    assert claude_model.skill_body_seen
    execution = ExecutionService(store)
    planned = execution.plan(**scope, request_id=hint["request_id"], request=hint["request"])
    assert planned["state"] == "planned" and planned["write_authorized"] is False and source.read_bytes() == before
    run_id = planned["run_id"]
    grant = command(claude_plugin, "authorize-write", project, identity, version_number, "--workspace", str(workspace), "--digest", digest)
    confirm = command(claude_plugin, "confirm-run", project, run_id, "--workspace", str(workspace), "--digest", digest)
    apply = command(claude_plugin, "apply-run", project, run_id, "--workspace", str(workspace))
    claude_turn(claude, claude_model, workspace, "同意此版本的写入权限，并确认按刚才预览执行这一次新增。", resume=session,
                commands=[(grant, "granted"), (confirm, "confirmed"), (apply, "succeeded")])
    assert execution.status(**scope, run_id=run_id)["state"] == "succeeded"
    flags = json.loads(source.read_text())["flags"]
    assert flags == {"home.tip": True, "mobile.daily_seed": False, "mobile.daily_claude": True}

    codex_turn(codex, codex_model, "Add a new boolean flag mobile.daily_codex with default false.",
               factory=lambda packet: plan_commands(codex_plugin, workspace, packet))
    codex_hint = codex_model.packet
    assert codex_hint["state"] == "matched" and codex_hint["request"]["key"] == "mobile.daily_codex"
    verified_before = source.read_bytes()
    claude_turn(claude, claude_model, workspace, "请解释这个项目的 README 应该如何组织。")
    assert claude_model.packet is None and source.read_bytes() == verified_before
    assert EventQueue(store).pending_count(project) == 0

    # 反向验证 Claude Code 日常首次学习，Codex 新会话使用它生成的能力。
    other = root / "second-workspace"
    other.mkdir()
    (other / "flags.json").write_text('{"layout":"flags-v1","flags":{"home.tip":true}}\n')
    reverse_setup = command(claude_plugin, "enable-daily", "--workspace", str(other), "--mode", "evidence")
    claude_turn(claude, claude_model, other, "为这个测试项目启用 Once，允许本地结构化证据学习。",
                commands=[(reverse_setup, "daily")])
    reverse_project = store.project_status(other)["project_id"]
    reverse_scope = {"project_id": reverse_project, "workspace": other}
    assert reverse_project != project
    claude_turn(claude, claude_model, other, "Add a new boolean flag mobile.claude_seed with default false.",
                commands=[(normal_edit("mobile.claude_seed", False), "added")])
    reverse_candidate = CapabilityRegistry(store).list_capabilities(**reverse_scope)["capabilities"][0]
    reverse_version = reverse_candidate["versions"][0]
    assert reverse_version["state"] == "validated" and reverse_candidate["active_version"] is None
    reverse_activate = command(claude_plugin, "activate-capability", reverse_project, reverse_candidate["capability_id"],
                        str(reverse_version["version"]), "--workspace", str(other), "--digest", reverse_version["manifest_digest"],
                        "--expected-revision", str(reverse_candidate["revision"]))
    claude_turn(claude, claude_model, other, "确认启用刚才学习并验证通过的新增布尔实验经验。",
                commands=[(reverse_activate, "enabled")])
    codex.workspace = other
    codex_turn(codex, codex_model, "帮我新增 mobile.reverse_reuse 布尔实验，默认 true。",
               factory=lambda packet: plan_commands(codex_plugin, other, packet))
    assert codex_model.packet["project_id"] == reverse_project and codex_model.packet["state"] == "matched"
    assert EventQueue(store).pending_count(reverse_project) == 0
    return {"codex": codex.run("--version").strip(), "claude_code": claude.run(["--version"], claude.root).strip(),
            "model": "loopback_fixture", "native_marketplaces": ["codex", "claude-code"],
            "persistent_install_new_sessions": True, "configured_shared_data": True, "codex_data_access_configured_once": True,
            "ordinary_setup": True, "ordinary_task_auto_candidate": "validated", "explicit_candidate_activation": "enabled",
            "codex_automatic_match": True, "claude_automatic_match": True, "skill_reads": 3, "claude_native_skill_invoked": True,
            "no_write_before_confirmation": True, "claude_verified_reuse": {"mobile.daily_claude": True},
            "unrelated_prompt_silent": True, "pending_events": 0,
            "claude_ordinary_task_auto_candidate": "validated", "codex_reverse_shared_match": True,
            "codex_model_requests": len(codex_model.observations), "claude_model_requests": claude_model.requests}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="once-daily-probe-") as temporary:
        with server(DailyCodexFixture) as codex_model, server(DailyClaudeFixture) as claude_model:
            print(json.dumps(run(Path(temporary).resolve(), codex_model, claude_model), indent=2, ensure_ascii=False))

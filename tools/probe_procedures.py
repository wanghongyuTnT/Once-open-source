"""Exercise advisory check memories in actual isolated Codex and Claude Code sessions."""

import json
from pathlib import Path
import shlex
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from once.procedures.service import ProcedureService
from once.store import EventStore
from tools.probe_daily import (DailyClaudeFixture, DailyCodexFixture, claude_turn, codex_turn,
                               command, install_hosts, server, strings)


MARKER = "Once procedure context."


def packet(request):
    for value in strings(request):
        if MARKER in value and "Data: " in value:
            try:
                return json.JSONDecoder().raw_decode(value.split(MARKER, 1)[1].split("Data: ", 1)[1])[0]
            except ValueError:
                pass
    return None


class ProcedureCodexFixture(DailyCodexFixture):
    def output_item(self, request, number):
        if self.server.first:
            self.server.procedure_packet = packet(request)
        return super().output_item(request, number)


class ProcedureClaudeFixture(DailyClaudeFixture):
    def output_block(self, request, number):
        if self.server.first and any(tool.get("name") == "Bash" for tool in request.get("tools", [])):
            self.server.procedure_packet = packet(request)
        self.server.procedure_body_seen = getattr(self.server, "procedure_body_seen", False) or (
            "两者均属于历史观察" in json.dumps(request, ensure_ascii=False))
        return super().output_block(request, number)


def from_memory(model, *, use_skill=False):
    recalled = model.procedure_packet
    assert recalled is not None and recalled["procedures"][0]["kind"] == "test", "Procedure context did not reach host"
    argv = recalled["procedures"][0]["steps"][0]["argv"]
    commands = [(shlex.join(argv), "OK")]
    if use_skill:
        commands.insert(0, ({"name": "Skill", "input": {"skill": "once:once-procedures"}}, None))
    return commands


def run(root, codex_model, claude_model):
    data, work = root / "data", root / "workspace"
    data.mkdir(mode=0o700)
    work.mkdir()
    (work / "tests").mkdir()
    (work / "tests" / "test_example.py").write_text(
        "import unittest\n\nclass Example(unittest.TestCase):\n    def test_addition(self):\n        self.assertEqual(2 + 2, 4)\n")
    codex, claude, codex_plugin, _ = install_hosts(root, data, work, codex_model, claude_model)
    setup = command(codex_plugin, "enable-daily", "--workspace", str(work), "--mode", "evidence")
    codex_turn(codex, codex_model, "为这个合成项目启用 Once，允许本地结构化证据学习。", [(setup, "daily")])
    codex_turn(codex, codex_model, "请按项目情况进行验收。", [("python3 -m unittest discover -s tests -q", "OK")])
    store = EventStore(data, create=False)
    services = ProcedureService(store)
    learned = services.recall(workspace=work, query="tests")
    assert learned["state"] == "matched", "Codex completed test report was not captured"
    assert learned["procedures"][0]["source"] == "reported_success"

    claude_turn(claude, claude_model, work, "帮我跑一遍单测。",
                factory=lambda _: from_memory(claude_model, use_skill=True))
    assert claude_model.procedure_packet["match"] == "lexical"
    assert claude_model.procedure_body_seen
    assert services.recall(workspace=work, query="test")["procedures"][0]["source"] == "host_success"
    claude_turn(claude, claude_model, work, "Run the test suite and show detailed output.",
                commands=[("python3 -m unittest discover -s tests -v", "OK")])
    learned = services.recall(workspace=work, query="test")["procedures"][0]
    assert learned["source_host"] == "claude-code" and learned["steps"][0]["argv"][-1] == "-v"
    codex_turn(codex, codex_model, "Please verify the tests again.", factory=lambda _: from_memory(codex_model))
    assert codex_model.procedure_packet["procedures"][0]["steps"][0]["argv"][-1] == "-v"
    claude_turn(claude, claude_model, work, "请解释这个 README 的结构。")
    assert claude_model.procedure_packet is None
    return {"codex": codex.run("--version").strip(), "claude": claude.run(["--version"], claude.root).strip(),
            "model": "loopback_fixture", "codex_report_learned": True, "claude_native_skill_invoked": True,
            "claude_recalled_codex": True, "codex_recalled_claude": True, "lexical_match": True,
            "unrelated_prompt_silent": True, "actual_commands_completed": 4,
            "remembered_source_distinguished": True}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="once-procedure-probe-") as temporary:
        with server(ProcedureCodexFixture) as codex_model, server(ProcedureClaudeFixture) as claude_model:
            print(json.dumps(run(Path(temporary).resolve(), codex_model, claude_model), indent=2))

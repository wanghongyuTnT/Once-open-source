import io
import json
from pathlib import Path
import tempfile
import unittest

from once.adapters.claude.hook import observe as claude_observe
from once.adapters.codex.hook import observe as codex_observe
from once.procedures.commands import recognize, recognize_scoped
from once.procedures.service import ProcedureService
from once.store import EventStore
from once.store.maintenance import MaintenanceService


class CheckCommandTest(unittest.TestCase):
    def test_only_literal_python_bytecode_options_share_the_check_identity(self):
        expected = recognize("python3 -m unittest discover -s tests -q")
        self.assertEqual(recognize("python3 -B -m unittest discover -s tests -q"), expected)
        self.assertEqual(recognize_scoped("cd module && PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -q"),
                         (expected, "module"))
        for command in (
            "PYTHONPATH=/outside python3 -m unittest discover -s tests -q",
            "PYTHONDONTWRITEBYTECODE=1 npm test",
            "PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -q && printf hi",
            "'PYTHONDONTWRITEBYTECODE=1' python3 -m unittest discover -s tests -q",
            "python3 -B -c 'print(1)'",
        ):
            with self.subTest(command=command):
                self.assertIsNone(recognize(command))


class ProcedureTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.data = self.root / "data"
        self.store = EventStore(self.data)
        self.store.authorize_project("demo", self.workspace, mode="evidence", daily=True)
        self.service = ProcedureService(self.store)
        self.number = 0

    def hook(self, name, *, host="codex", session="a", turn="one", prompt=None, command=None, response=None,
             workspace=None, tool_id=None):
        self.number += 1
        workspace = workspace or self.workspace
        payload = {"session_id": session, "hook_event_name": name, "cwd": str(workspace)}
        if host == "codex":
            payload["turn_id"] = turn
        if name == "UserPromptSubmit":
            payload["prompt"] = prompt
        if name in ("PostToolUse", "PostToolUseFailure"):
            payload.update(tool_name="Bash", tool_use_id=tool_id or f"call-{self.number}",
                           tool_input={"command": command}, tool_response=response)
        observer = codex_observe if host == "codex" else claude_observe
        return observer(io.BytesIO(json.dumps(payload).encode()), self.data, workspace)

    def train(self, *, host="codex", session="a", turn="one"):
        self.hook("UserPromptSubmit", host=host, session=session, turn=turn, prompt="修复合成项目并执行必要校验 PRIVATE_PROMPT")
        response = "Ran 2 tests in 0.001s\n\nOK\n" if host == "codex" else {
            "stdout": "", "stderr": "PRIVATE_OUTPUT", "interrupted": False, "isImage": False,
        }
        self.hook("PostToolUse", host=host, session=session, turn=turn, command="python3 -m unittest discover -s tests -q",
                  response=response)
        self.hook("Stop", host=host, session=session, turn=turn)

    def recall(self, query):
        return self.service.recall(workspace=self.workspace, query=query)

    def test_observed_check_is_recalled_by_reworded_request_in_other_host(self):
        self.train()
        result = self.recall("run the unit test suite")
        self.assertEqual(result["state"], "matched")
        self.assertEqual(result["procedures"][0]["kind"], "test")
        self.assertEqual(result["procedures"][0]["steps"][0]["argv"], ["python3", "-m", "unittest", "discover", "-s", "tests", "-q"])
        self.assertEqual(result["procedures"][0]["source"], "reported_success")
        self.assertEqual(len(result["procedures"][0]["evidence_refs"]), 2)
        response = self.hook("UserPromptSubmit", host="claude-code", session="b", prompt="帮我跑一下单测")
        self.assertIn("Once procedure context", response["hook_context"])
        self.assertIn("unittest", response["hook_context"])
        self.assertNotIn("PRIVATE", str(response))
        self.assertNotIn(b"PRIVATE_PROMPT", self.store.database.path.read_bytes())

    def test_claude_success_and_negative_or_unrelated_requests(self):
        self.train(host="claude-code")
        self.assertEqual(self.recall("tests")["procedures"][0]["source"], "host_success")
        self.assertNotIn(b"PRIVATE_OUTPUT", self.store.database.path.read_bytes())
        for query in ("don't run tests", "不要执行测试", "explain the README", "contest rules", "查看文档"):
            self.assertEqual(self.recall(query)["state"], "no_match", query)

    def test_unknown_failure_and_arbitrary_commands_do_not_become_recipes(self):
        self.hook("UserPromptSubmit", prompt="run checks")
        for command, response in (("npm test", "finished"), ("python3 -m unittest discover -s tests -q", "Ran 1 test in 0.0s\nFAILED (failures=1)"),
                                  ("python3 -m unittest discover -s tests -q; echo PRIVATE_TOKEN", "Ran 1 test in 0.0s\nOK")):
            self.hook("PostToolUse", command=command, response=response)
        self.hook("Stop")
        self.assertEqual(self.recall("test")["state"], "no_match")
        self.assertNotIn(b"PRIVATE_TOKEN", self.store.database.path.read_bytes())

    def test_wrong_turn_and_metadata_do_not_learn(self):
        self.hook("UserPromptSubmit", prompt="tests")
        self.hook("PostToolUse", turn="other", command="python3 -m unittest discover -s tests -q",
                  response="Ran 2 tests in 0.001s\n\nOK")
        self.hook("Stop")
        self.assertEqual(self.recall("tests")["state"], "no_match")
        self.store.authorize_project("demo", self.workspace, mode="metadata", daily=True)
        self.train(session="b")
        self.assertNotEqual(self.recall("tests").get("state"), "matched")

    def test_manifest_drift_pause_resume_and_forget(self):
        self.train()
        item = self.recall("test")["procedures"][0]
        self.assertEqual(self.service.set_enabled(workspace=self.workspace, kind="test", enabled=False,
                         expected_revision=item["revision"])["state"], "paused")
        self.train(session="b")
        self.assertEqual(self.recall("tests")["state"], "no_match")
        paused = self.service.list(workspace=self.workspace)["procedures"][0]
        self.assertEqual(self.service.set_enabled(workspace=self.workspace, kind="test", enabled=True,
                         expected_revision=paused["revision"])["state"], "ready")
        (self.workspace / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = '-q'\n")
        self.assertEqual(self.recall("tests")["state"], "no_match")
        self.train(session="c")
        self.assertEqual(self.recall("tests")["state"], "matched")
        maintenance = MaintenanceService(self.store)
        preview = maintenance.preview_forget(project_id="demo", workspace=self.workspace)
        result = maintenance.forget(project_id="demo", workspace=self.workspace, ticket=preview["ticket"])
        self.assertTrue(all(value == 0 for value in result["remaining"].values()))
        self.assertEqual(result["remaining"]["procedures"], 0)

    def test_project_scope_and_multiple_successful_checks(self):
        self.hook("UserPromptSubmit", host="claude-code", prompt="检查这个项目")
        for command in ("npm run lint", "npm run typecheck", "npm test"):
            self.hook("PostToolUse", host="claude-code", command=command,
                      response={"stdout": "", "stderr": "", "interrupted": False, "isImage": False})
        self.hook("Stop", host="claude-code")
        result = self.recall("run all checks")
        self.assertEqual({item["kind"] for item in result["procedures"]}, {"test", "lint", "typecheck"})
        other = self.root / "other"
        other.mkdir()
        self.store.authorize_project("other", other, mode="evidence", daily=True)
        self.assertEqual(self.service.recall(workspace=other, query="test")["state"], "no_match")

    def test_failed_check_stops_prior_advice_and_success_recovers(self):
        self.train(host="claude-code")
        self.hook("UserPromptSubmit", host="claude-code", session="b", prompt="rerun tests")
        self.hook("PostToolUseFailure", host="claude-code", session="b",
                  command="python3 -m unittest discover -s tests -q")
        self.hook("Stop", host="claude-code", session="b")
        self.assertEqual(self.recall("tests")["state"], "no_match")
        self.assertEqual(self.service.list(workspace=self.workspace)["procedures"][0]["state"], "stale")
        self.train(host="claude-code", session="c")
        self.assertEqual(self.recall("tests")["state"], "matched")

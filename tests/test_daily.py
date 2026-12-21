import io
import json
from pathlib import Path
import tempfile
import unittest

from once.adapters.claude.hook import observe as claude_observe
from once.adapters.codex.hook import observe as codex_observe
from once.bridge.execution import ExecutionService
from once.registry.capabilities import CapabilityRegistry
from once.registry.publication import PublicationService
from once.store import EventStore
from once.store.evidence import EvidenceStore
from once.store.maintenance import MaintenanceService
from once.store.queue import EventQueue


class DailyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.data = self.root / "data"
        self.store = EventStore(self.data)
        self.store.authorize_project("demo", self.workspace, mode="evidence", daily=True)
        self.scope = {"project_id": "demo", "workspace": self.workspace}
        self.registry = CapabilityRegistry(self.store)
        self.path = self.workspace / "flags.json"
        self.write_flags({"home.tip": True})
        self.queue = EventQueue(self.store)
        self.number = 0

    def write_flags(self, flags):
        self.path.write_text(json.dumps({"layout": "flags-v1", "flags": flags}))

    def hook(self, name, *, host="codex", session="session-a", turn="turn-a", prompt=None, workspace=None):
        self.number += 1
        workspace = workspace or self.workspace
        payload = {"session_id": session, "hook_event_name": name, "cwd": str(workspace)}
        if host == "codex":
            payload["turn_id"] = turn
        if name == "UserPromptSubmit":
            payload["prompt"] = prompt
        if name in ("PostToolUse", "PostToolUseFailure"):
            payload.update(tool_name="Bash", tool_use_id=f"tool-{self.number}", tool_input={"command": "PRIVATE_FIXTURE"})
        observer = codex_observe if host == "codex" else claude_observe
        return observer(io.BytesIO(json.dumps(payload).encode()), self.data, workspace)

    def training(self, *, host="codex"):
        prompt = self.hook("UserPromptSubmit", host=host, prompt="帮我新增 mobile.daily_fixture_81 布尔实验，默认 false。")
        self.assertNotIn("hook_context", prompt)
        self.write_flags({"home.tip": True, "mobile.daily_fixture_81": False})
        self.hook("PostToolUse", host=host)
        stop = self.hook("Stop", host=host)
        self.assertNotIn("hook_context", stop)
        result = self.registry.list_capabilities(**self.scope)["capabilities"]
        self.assertEqual(len(result), 1)
        item = result[0]
        self.assertIsNone(item["active_version"])
        self.assertEqual(item["versions"][0]["state"], "validated")
        self.assertEqual(item["versions"][0]["version"], 1)
        return item

    def activate(self, item):
        version = item["versions"][0]
        self.assertEqual(PublicationService(self.store).activate(**self.scope, capability_id=item["capability_id"],
                         version=version["version"], manifest_digest=version["manifest_digest"],
                         expected_revision=item["revision"])["state"], "enabled")

    def test_normal_work_learns_and_other_host_receives_active_match(self):
        item = self.training()
        self.assertEqual(self.queue.pending_count("demo"), 0)
        self.assertEqual(len(self.store.list_events("demo")), 3)
        evidence = EvidenceStore(self.store).list_for_learning("demo")
        self.assertEqual({row["type"] for row in evidence}, {"goal_summary", "structural_change", "check_result"})
        manifest = self.registry.get_version(**self.scope, capability_id=item["capability_id"], version=1)["manifest"]
        self.assertEqual(manifest["defaults"], [])
        self.assertNotIn(b"mobile.daily_fixture_81", self.store.database.path.read_bytes())
        self.assertNotIn(b"PRIVATE_FIXTURE", self.store.database.path.read_bytes())
        self.activate(item)
        matched = self.hook("UserPromptSubmit", host="claude-code", session="session-b",
                            prompt="Add a new boolean flag mobile.share with default true.")
        self.assertIn("once-add-boolean-flag", matched["hook_context"])
        self.assertIn("matched", matched["hook_context"])
        self.assertIn("mobile.share", matched["hook_context"])
        self.assertIn("confirm-run", matched["hook_context"])
        self.assertNotIn("PRIVATE_FIXTURE", matched["hook_context"])
        run = ExecutionService(self.store).plan(**self.scope, request_id="actual-request",
              request={"intent": "add_boolean_flag", "key": "mobile.share", "default": True})
        self.assertFalse(run["write_authorized"])
        self.assertEqual(self.path.read_text(), json.dumps({"layout": "flags-v1", "flags": {"home.tip": True, "mobile.daily_fixture_81": False}}))
        self.hook("Stop", host="claude-code", session="session-b")
        unrelated = self.hook("UserPromptSubmit", session="another", prompt="帮我看看 README 有什么问题")
        self.assertNotIn("hook_context", unrelated)

    def test_offer_candidate_once_and_preserve_completed_task_across_normal_turns(self):
        item = self.training(host="claude-code")
        first = self.hook("UserPromptSubmit", host="claude-code", turn="b", prompt="新增 web.share 布尔实验，默认 true")
        self.assertIn("candidate", first["hook_context"])
        self.hook("Stop", host="claude-code", turn="b")
        again = self.hook("UserPromptSubmit", host="claude-code", turn="c", prompt="新增 web.next 布尔实验，默认 true")
        self.assertNotIn("hook_context", again)
        self.hook("Stop", host="claude-code", turn="c")
        self.activate(item)

    def test_ambiguous_existing_or_unrelated_tasks_do_not_learn(self):
        for index, prompt in enumerate(("不要新增 mobile.speed 布尔实验", "帮我修改已有的 home.tip 开关",
                                        "新增 home.tip 布尔实验", "新增 mobile.speed 和 mobile.other 布尔实验", "解释什么是布尔实验")):
            session = f"unmatched-{index}"
            self.assertNotIn("hook_context", self.hook("UserPromptSubmit", session=session, prompt=prompt))
            self.hook("PostToolUse", session=session)
            self.hook("Stop", session=session)
        self.assertEqual(self.registry.list_capabilities(**self.scope)["capabilities"], [])
        self.assertEqual(EvidenceStore(self.store).list_for_learning("demo"), [])

    def test_needs_input_hint_and_explicit_teaching_reference(self):
        item = self.training()
        self.activate(item)
        hint = self.hook("UserPromptSubmit", turn="turn-b", prompt="添加布尔实验 mobile.unresolved")
        self.assertIn("needs_input", hint["hook_context"])
        self.assertIn("missing_default", hint["hook_context"])
        self.hook("Stop", turn="turn-b")
        teaching = self.hook("UserPromptSubmit", turn="turn-c", prompt="以后 mobile 模块新增实验默认关闭，显式值优先。")
        self.assertIn("once-learn", teaching["hook_context"])
        self.assertIn(teaching["event_id"], teaching["hook_context"])

    def test_mismatched_turn_and_wrong_explicit_value_do_not_create_proof(self):
        self.hook("UserPromptSubmit", prompt="新增 mobile.speed 布尔实验，默认 false")
        self.write_flags({"home.tip": True, "mobile.speed": False})
        self.hook("PostToolUse")
        self.hook("Stop", turn="wrong-turn")
        self.hook("UserPromptSubmit", turn="turn-b", prompt="新增 mobile.other 布尔实验，默认 false")
        self.write_flags({"home.tip": True, "mobile.speed": False, "mobile.other": True})
        self.hook("PostToolUse", turn="turn-b")
        self.hook("Stop", turn="turn-b")
        self.assertEqual(self.registry.list_capabilities(**self.scope)["capabilities"], [])
        self.assertEqual(EvidenceStore(self.store).list_for_learning("demo"), [])

    def test_same_native_codex_turn_is_idempotent(self):
        prompt = "新增 mobile.speed 布尔实验，默认 false"
        first = self.hook("UserPromptSubmit", prompt=prompt)
        again = self.hook("UserPromptSubmit", prompt=prompt)
        self.assertEqual(first["event_id"], again["event_id"])
        self.assertEqual(again["state"], "duplicate")
        self.write_flags({"home.tip": True, "mobile.speed": False})
        self.hook("PostToolUse")
        self.hook("Stop")
        self.assertEqual(len(self.store.list_events("demo")), 3)
        self.assertEqual(self.registry.list_capabilities(**self.scope)["capabilities"][0]["versions"][0]["state"], "validated")

    def test_wrong_delta_or_concurrent_request_or_revocation_do_not_learn(self):
        self.hook("UserPromptSubmit", prompt="新增 mobile.speed 布尔实验，默认 false")
        self.write_flags({"home.tip": False, "mobile.speed": False})
        self.hook("PostToolUse")
        self.hook("Stop")
        self.assertEqual(self.registry.list_capabilities(**self.scope)["capabilities"], [])
        self.hook("UserPromptSubmit", turn="turn-b", prompt="新增 mobile.share 布尔实验，默认 true")
        self.hook("UserPromptSubmit", host="claude-code", session="other", prompt="检查设置文件")
        self.write_flags({"home.tip": False, "mobile.speed": False, "mobile.share": True})
        self.hook("PostToolUse", turn="turn-b")
        self.hook("Stop", turn="turn-b")
        self.hook("Stop", host="claude-code", session="other")
        self.assertEqual(self.registry.list_capabilities(**self.scope)["capabilities"], [])
        self.hook("UserPromptSubmit", turn="turn-c", prompt="新增 mobile.feedback 布尔实验，默认 true")
        self.store.revoke_project("demo")
        self.write_flags({"home.tip": False, "mobile.speed": False, "mobile.share": True, "mobile.feedback": True})
        self.assertEqual(self.hook("Stop", turn="turn-c"), {"error": "not_authorized"})
        self.store.authorize_project("demo", self.workspace, mode="evidence")
        self.assertEqual(self.registry.list_capabilities(**self.scope)["capabilities"], [])

    def test_metadata_and_unenrolled_projects_do_not_infer_evidence(self):
        self.store.authorize_project("demo", self.workspace, mode="metadata", daily=True)
        self.hook("UserPromptSubmit", prompt="新增 mobile.speed 布尔实验，默认 false")
        self.write_flags({"home.tip": True, "mobile.speed": False})
        self.hook("PostToolUse")
        self.hook("Stop")
        self.assertEqual(self.queue.pending_count("demo"), 0)
        self.store.authorize_project("demo", self.workspace, mode="evidence")
        self.hook("UserPromptSubmit", turn="turn-b", prompt="新增 mobile.share 布尔实验，默认 true")
        self.assertEqual(self.queue.pending_count("demo"), 1)
        self.assertEqual(EvidenceStore(self.store).list_for_learning("demo"), [])

    def test_forget_removes_daily_registration_and_transient_observation(self):
        self.hook("UserPromptSubmit", prompt="新增 mobile.speed 布尔实验，默认 false")
        service = MaintenanceService(self.store)
        plan = service.preview_forget(**self.scope)
        result = service.forget(**self.scope, ticket=plan["ticket"])
        self.assertEqual(result["state"], "forgotten")
        self.assertEqual(result["remaining"]["daily_projects"], 0)
        self.assertEqual(result["remaining"]["daily_turns"], 0)

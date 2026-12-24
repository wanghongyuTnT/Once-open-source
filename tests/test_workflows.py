import io
from datetime import timedelta
import json
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from once.adapters.claude.hook import observe as claude_observe
from once.adapters.codex.hook import observe as codex_observe
from once.adapters.installation import build_daily_bundle
from once.adapters.codex.hook import capture_event
from once.adapters.observation import _codex_delivery
from once.procedures.workflows import WorkflowService
from once.store import EventStore
from once.store.evidence import utc_time
from once.store.maintenance import MaintenanceService
from once.store.health import project_health
from once.store.queue import EventQueue


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.work = root / "work"
        self.work.mkdir()
        (self.work / "source.py").write_text("value = 1\n")
        self.data = root / "data"
        self.store = EventStore(self.data)
        self.store.authorize_project("demo", self.work, mode="evidence", daily=True)
        self.service = WorkflowService(self.store)
        self.number = 0

    def hook(self, name, *, prompt=None, command=None, response=None, host="codex", session="a", turn="one",
             tool="Bash", workdir=None, tool_id=None):
        self.number += 1
        payload = {"session_id": session, "hook_event_name": name, "cwd": str(self.work)}
        if host == "codex":
            payload["turn_id"] = turn
        if prompt is not None:
            payload["prompt"] = prompt
        if name.startswith("PostTool"):
            payload.update(tool_name=tool, tool_use_id=tool_id or f"call-{self.number}",
                           tool_input={"command": command}, tool_response=response)
            if workdir is not None:
                payload["tool_input"]["workdir"] = str(workdir)
        observer = codex_observe if host == "codex" else claude_observe
        return observer(io.BytesIO(json.dumps(payload).encode()), self.data, self.work)

    def observe(self, *, host="codex", session="a", prompt="Fix validation handling", turn="one"):
        opts = {"host": host, "session": session, "turn": turn}
        request = self.hook("UserPromptSubmit", prompt=prompt, **opts)
        self.assertIn("Once workflow context", request["hook_context"])
        first = self.hook("PostToolUse", command="cat source.py", response="PRIVATE_OUTPUT", **opts)
        second = self.hook("PostToolUse", command="python3 -c 'print(1)'", response="", **opts)
        check_response = "Ran 2 tests in 0.001s\nOK" if host == "codex" else {
            "stdout": "", "stderr": "", "interrupted": False, "isImage": False}
        last = self.hook("PostToolUse", command="python3 -m unittest discover -s tests -q",
                         response=check_response, **opts)
        draft = {"topics": ["validation", "参数校验"], "preconditions": ["existing_tests"],
                 "steps": [{"action": "inspect", "resource": "source", "anchor": "source.py", "event_id": first["event_id"]},
                           {"action": "edit", "resource": "source", "anchor": "source.py", "event_id": second["event_id"]},
                           {"action": "verify", "resource": "tests", "event_id": last["event_id"]}]}
        return request["event_id"], draft, opts

    def submit(self, request, draft):
        return self.service.submit(workspace=self.work, request_id=request, proposal=draft)

    def recall(self, query):
        return self.service.recall(workspace=self.work, query=query)

    def learn_topics(self, session, topics):
        request, draft, opts = self.observe(session=session)
        draft["topics"] = topics
        self.assertEqual(self.submit(request, draft)["state"], "staged")
        self.hook("Stop", **opts)

    def test_duplicate_codex_tool_delivery_does_not_discard_a_verified_workflow(self):
        request = self.hook("UserPromptSubmit", prompt="Fix validation")["event_id"]
        edit = self.hook("PostToolUse", command="edit source.py", tool_id="fixture-edit")["event_id"]
        check = {"command": "python3 -m unittest discover -s tests -q", "tool_id": "fixture-check",
                 "response": "Ran 2 tests in 0.001s\nOK"}
        observed = self.hook("PostToolUse", **check)
        repeated = self.hook("PostToolUse", **check)
        self.assertEqual(repeated["state"], "duplicate")
        self.assertEqual(repeated["event_id"], observed["event_id"])
        proposal = {"topics": ["validation"], "preconditions": ["existing_tests"], "steps": [
            {"action": "edit", "resource": "source", "anchor": "source.py", "event_id": edit},
            {"action": "verify", "resource": "tests", "event_id": observed["event_id"]},
        ]}
        self.assertEqual(self.submit(request, proposal)["state"], "staged")
        self.hook("Stop")
        self.assertEqual(self.recall("Fix validation")["state"], "matched")
        next_turn = self.hook("PostToolUse", turn="two", **check)
        self.assertNotEqual(next_turn["event_id"], observed["event_id"])

    def test_tool_observation_failure_rolls_back_delivery_and_marks_evidence_gap(self):
        request = self.hook("UserPromptSubmit", prompt="Fix validation")["event_id"]
        with patch.object(WorkflowService, "observe", side_effect=RuntimeError("synthetic observation failure")):
            failed = self.hook("PostToolUse", command="python3 -m unittest discover -s tests -q",
                               response="Ran 2 tests in 0.001s\nOK")
        self.assertEqual(failed, {"error": "unavailable"})
        queue = EventQueue(self.store)
        self.assertEqual(queue.pending_count("demo"), 0)
        self.assertEqual(queue.unattributed_losses("demo"), 1)
        with self.store.database.transaction() as connection:
            count = connection.execute("SELECT count(*) FROM procedure_observations").fetchone()[0]
        self.assertEqual(count, 0)
        self.assertEqual(self.service.evidence(workspace=self.work, request_id=request)["error"], "unavailable_request")
        self.hook("Stop")
        self.assertEqual(self.service.list(workspace=self.work)["workflows"], [])

        # Once a fresh request is durably captured, later complete evidence can learn.
        self.learn_topics("recovered-session", ["validation"])
        self.assertEqual(self.recall("Fix validation")["state"], "matched")
        self.assertEqual(queue.unattributed_losses("demo"), 1)

    def test_legacy_loss_marker_without_a_reliable_boundary_stays_conservative(self):
        queue = EventQueue(self.store)
        queue.loss_directory.mkdir(mode=0o700)
        marker = queue.loss_directory / "demo"
        marker.write_bytes(b"1")
        marker.chmod(0o600)
        request, proposal, opts = self.observe(session="legacy-gap")
        self.assertEqual(self.submit(request, proposal)["error"], "unavailable_request")
        self.hook("Stop", **opts)
        self.assertEqual(self.recall("Fix validation")["state"], "no_match")

    def test_tool_retry_completes_an_already_pending_delivery(self):
        request = self.hook("UserPromptSubmit", prompt="Fix validation")["event_id"]
        payload = {"cwd": str(self.work), "session_id": "a", "turn_id": "one", "hook_event_name": "PostToolUse",
                   "tool_name": "Bash", "tool_use_id": "existing-check", "tool_input": {
                       "command": "python3 -m unittest discover -s tests -q"},
                   "tool_response": "Ran 2 tests in 0.001s\nOK"}
        context = self.store.find_context(self.work)
        original = capture_event(EventQueue(self.store), payload, context, delivery_id=_codex_delivery(payload, context.key))
        self.assertEqual(original["state"], "queued")
        retry = codex_observe(io.BytesIO(json.dumps(payload).encode()), self.data, self.work)
        self.assertEqual(retry, {"state": "duplicate", "event_id": original["event_id"]})
        evidence = self.service.evidence(workspace=self.work, request_id=request)
        check, = evidence["observations"]
        self.assertEqual(check["event_id"], original["event_id"])
        self.assertEqual(check["result"], "reported_success")

    def test_replayed_request_returns_the_existing_prepared_plan(self):
        self.learn_topics("training", ["validation"])
        opts = {"session": "replayed-prompt", "prompt": "Fix validation"}
        first = self.hook("UserPromptSubmit", **opts)
        retry = self.hook("UserPromptSubmit", **opts)
        self.assertEqual(retry["state"], "duplicate")
        self.assertEqual(retry["event_id"], first["event_id"])
        original = json.loads(first["hook_context"].split("Data: ", 1)[1])
        repeated = json.loads(retry["hook_context"].split("Data: ", 1)[1])
        self.assertEqual(repeated["reuse_ticket"], original["reuse_ticket"])
        different = self.hook("UserPromptSubmit", session=opts["session"], prompt="Explain the structure of README.md")
        self.assertNotIn("hook_context", different)
        self.hook("PostToolUse", session=opts["session"], command="cat source.py")
        self.assertNotIn("hook_context", self.hook("UserPromptSubmit", **opts))

    def test_codex_offers_learning_after_first_verified_check_following_an_edit(self):
        request = self.hook("UserPromptSubmit", prompt="Fix validation")
        command = "python3 -m unittest discover -s tests -q"
        success = "Ran 2 tests in 0.001s\nOK"
        baseline = self.hook("PostToolUse", command=command, response=success)
        self.assertNotIn("hook_context", baseline)
        self.hook("PostToolUse", tool="apply_patch")
        failed = self.hook("PostToolUse", command=command, response="FAILED (failures=1)")
        self.assertNotIn("hook_context", failed)
        verified = self.hook("PostToolUse", command=command, response=success, tool_id="check")
        self.assertEqual(verified["hook_event"], "PostToolUse")
        self.assertIn(request["event_id"], verified["hook_context"])
        self.assertIn("workflow-evidence", verified["hook_context"])
        self.assertIn("workflow-submit", verified["hook_context"])
        packet = json.loads(verified["hook_context"].split("Data: ", 1)[1])
        self.assertEqual(packet["request_id"], request["event_id"])
        self.assertEqual(packet["steps"][-1], {"action": "verify", "event_id": verified["event_id"]})
        self.assertEqual(packet["steps"][-2]["action"], "edit")
        self.assertNotIn("argv", str(packet))
        self.assertLessEqual(len(verified["hook_context"].encode("utf-8")), 1024)
        self.assertNotIn("hook_context", self.hook("PostToolUse", command=command, response=success, tool_id="check"))
        self.assertNotIn("hook_context", self.hook("PostToolUse", command=command, response=success))
        self.assertEqual(self.service.list(workspace=self.work)["workflows"], [])
        self.hook("Stop")

    def test_learning_packet_uses_latest_patch_and_is_available_in_claude(self):
        opts = {"host": "claude-code", "session": "latest-edit"}
        self.hook("UserPromptSubmit", prompt="Fix validation", **opts)
        self.hook("PostToolUse", tool="Edit", **opts)
        edited = self.hook("PostToolUse", tool="Edit", **opts)
        verified = self.hook("PostToolUse", command="python3 -m unittest discover -s tests -q",
                             response={"stdout": "", "stderr": "", "interrupted": False, "isImage": False}, **opts)
        packet = json.loads(verified["hook_context"].split("Data: ", 1)[1])
        self.assertIn({"action": "edit", "event_id": edited["event_id"]}, packet["steps"])
        proposal = {"topics": ["validation"], "preconditions": ["existing_tests"],
                    "steps": [packet["steps"][0] | {"resource": "source", "anchor": "source.py"},
                              packet["steps"][1] | {"resource": "tests"}]}
        self.assertEqual(self.submit(packet["request_id"], proposal)["state"], "staged")
        self.hook("Stop", **opts)
        self.assertEqual(self.service.list(workspace=self.work)["workflows"][0]["source_host"], "claude-code")

    def test_learning_packet_does_not_publish_when_more_edits_follow_its_check(self):
        opts = {"session": "after-learning-packet"}
        self.hook("UserPromptSubmit", prompt="Fix validation", **opts)
        self.hook("PostToolUse", tool="apply_patch", **opts)
        verified = self.hook("PostToolUse", command="python3 -m unittest discover -s tests -q",
                             response="Ran 2 tests in 0.001s\nOK", **opts)
        packet = json.loads(verified["hook_context"].split("Data: ", 1)[1])
        proposal = {"topics": ["validation"], "preconditions": ["existing_tests"],
                    "steps": [packet["steps"][0] | {"resource": "source", "anchor": "source.py"},
                              packet["steps"][1] | {"resource": "tests"}]}
        self.assertEqual(self.submit(packet["request_id"], proposal)["state"], "staged")
        self.hook("PostToolUse", tool="apply_patch", **opts)
        self.hook("Stop", **opts)
        self.assertEqual(self.service.list(workspace=self.work)["workflows"], [])

    def test_codex_learning_reminder_requires_complete_turn_and_skips_confirmed_reuse(self):
        self.learn_topics("training", ["validation"])
        request = self.hook("UserPromptSubmit", prompt="Fix validation", session="reuse")["event_id"]
        plan = self.service.reuse(workspace=self.work, request_id=request, action="plan")
        approval = {"ticket": plan["ticket"], "preconditions": ["existing_tests"], "approved": True}
        self.assertEqual(self.service.reuse(workspace=self.work, request_id=request, action="confirm", body=approval)["state"], "confirmed")
        command = "python3 -m unittest discover -s tests -q"
        success = "Ran 2 tests in 0.001s\nOK"
        self.hook("PostToolUse", tool="apply_patch", session="reuse")
        self.assertNotIn("hook_context", self.hook("PostToolUse", command=command, response=success, session="reuse"))
        self.hook("Stop", session="reuse")
        self.hook("UserPromptSubmit", prompt="Fix validation", session="gap")
        self.hook("PostToolUse", tool="apply_patch", session="gap")
        policy = self.store.get_project("demo")
        EventQueue(self.store).note_unattributed_loss("demo", key_ref=policy.key_ref)
        self.assertNotIn("hook_context", self.hook("PostToolUse", command=command, response=success, session="gap"))

    def test_health_identifies_old_data_and_explicit_retention_removes_it(self):
        self.learn_topics("training", ["validation"])
        later = utc_time() + timedelta(days=31)
        health = project_health(self.store, self.work, now=later)
        self.assertIn("retention_due", health["issues"])
        self.assertEqual(health["retention"]["expired_workflows"], 1)
        self.assertGreater(health["retention"]["old_events"], 0)
        result = MaintenanceService(self.store).prune(project_id="demo", workspace=self.work, days=30, now=later)
        self.assertEqual(result["state"], "pruned")
        health = project_health(self.store, self.work, now=later)
        self.assertEqual(health["counts"]["workflows"], 0)
        self.assertEqual(health["retention"]["old_events"], 0)

    def test_natural_memory_questions_route_to_read_only_inspection(self):
        self.learn_topics("training", ["validation"])
        before = self.service.list(workspace=self.work)
        questions = (("codex", "Once 为什么推荐这条经验？"),
                     ("claude-code", "Show my saved Once workflows"),
                     ("codex", "Why has Once not learned anything?"),
                     ("claude-code", "Once 保存了哪些流程？"),
                     ("codex", "为什么 Once 没有学到经验？"))
        for index, (host, question) in enumerate(questions):
            session = f"management-{index}"
            result = self.hook("UserPromptSubmit", prompt=question, host=host, session=session)
            self.assertIn("Once memory context", result["hook_context"])
            self.assertNotIn(question, result["hook_context"])
            self.assertEqual(self.service.evidence(workspace=self.work, request_id=result["event_id"])["error"],
                             "unavailable_request")
            self.hook("Stop", host=host, session=session)
        self.assertEqual(self.service.list(workspace=self.work), before)
        result = self.hook("UserPromptSubmit", prompt="Explain validation", session="ordinary")
        self.assertNotIn("hook_context", result)

    def test_memory_management_keeps_correction_and_ordinary_development_intents(self):
        self.learn_topics("training", ["validation"])
        for index, prompt in enumerate((
            "Correct the saved workflow for validation: inspect the status before editing.",
            "纠正已保存的流程，修复参数校验前先查看状态。",
            "Fix validation and update Once status rendering",
            "Fix validation; why does it crash once every hour?",
        )):
            result = self.hook("UserPromptSubmit", prompt=prompt, session=f"intent-{index}")
            self.assertIn("Once workflow context.", result["hook_context"], prompt)
            self.assertNotIn("Once memory context.", result["hook_context"], prompt)
            packet = json.loads(result["hook_context"].split("Data: ", 1)[1])
            self.assertEqual(packet["correction"], index < 2)
            if index < 2:
                self.assertIn("Submit the replacement with the existing ID and revision", result["hook_context"])

    def test_inspection_explains_expiry_pause_and_configuration_without_changing_revision(self):
        self.learn_topics("training", ["validation"])
        item = self.recall("Fix validation")["workflows"][0]
        args = {"workspace": self.work, "workflow_id": item["workflow_id"]}
        inspected = self.service.inspect(**args)
        self.assertEqual(inspected["eligibility"], "available")
        self.assertEqual(inspected["workflow"]["revision"], item["revision"])
        expired = self.service.inspect(**args, now=utc_time() + timedelta(days=31))
        self.assertEqual(expired["eligibility"], "expired")
        (self.work / "pyproject.toml").write_text("[tool.fixture]\nchanged = true\n")
        self.assertEqual(self.service.inspect(**args)["eligibility"], "configuration_changed")
        (self.work / "pyproject.toml").unlink()
        self.service.set_enabled(**args, revision=item["revision"], enabled=False)
        self.assertEqual(self.service.inspect(**args)["eligibility"], "paused")
        other = self.work.parent / "other"
        other.mkdir()
        self.store.authorize_project("other", other, mode="evidence", daily=True)
        self.assertEqual(self.service.inspect(workspace=other, workflow_id=item["workflow_id"])["error"], "unknown_workflow")

    def test_both_packaged_launchers_inspect_the_same_memory(self):
        self.learn_topics("training", ["validation"])
        item = self.recall("Fix validation")["workflows"][0]
        bundle = build_daily_bundle(self.work.parent / "plugins", self.data)
        for host in ("codex", "claude"):
            launcher = bundle / host / "plugins" / "once" / "scripts" / "once"
            result = subprocess.run([str(launcher), "--data-dir", str(self.data), "workflow-inspect", item["workflow_id"],
                                     "--workspace", str(self.work)], capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            observed = json.loads(result.stdout)
            self.assertEqual(observed["eligibility"], "available")
            self.assertEqual(observed["workflow"], item)

    def test_module_check_is_bound_to_its_workdir_and_configuration(self):
        module = self.work / "apps" / "module"
        module.mkdir(parents=True)
        (module.parent / "package.json").write_text('{"name":"apps"}')
        (module / "pyproject.toml").write_text("[project]\nname = 'fixture'\n")
        req = self.hook("UserPromptSubmit", prompt="Fix validation in module")["event_id"]
        edit = self.hook("PostToolUse", command="edit source", workdir=module)["event_id"]
        check = self.hook("PostToolUse", command="python3 -m unittest discover -s tests -q", workdir=module,
                          response="Ran 2 tests in 0.001s\nOK")["event_id"]
        draft = {"topics": ["validation"], "preconditions": ["existing_tests"], "steps": [
            {"action": "edit", "resource": "source", "event_id": edit, "anchor": "source.py"},
            {"action": "verify", "resource": "tests", "event_id": check}]}
        self.assertEqual(self.submit(req, draft)["state"], "staged")
        self.hook("Stop")
        item = self.recall("Fix validation")["workflows"][0]
        self.assertEqual(item["steps"][-1]["cwd"], "apps/module")
        from once.procedures.service import ProcedureService
        self.assertEqual(ProcedureService(self.store).recall(workspace=self.work, query="tests")["state"], "no_match")
        opts = {"session": "reuse", "host": "claude-code"}
        req = self.hook("UserPromptSubmit", prompt="Fix validation", **opts)["event_id"]
        call = {"workspace": self.work, "request_id": req}
        plan = self.service.reuse(**call, action="plan")
        approval = {"ticket": plan["ticket"], "preconditions": ["existing_tests"], "approved": True}
        self.assertEqual(self.service.reuse(**call, action="confirm", body=approval)["state"], "confirmed")
        response = {"stdout": "", "stderr": "", "interrupted": False, "isImage": False}
        self.hook("PostToolUse", command="python3 -m unittest discover -s tests -q", response=response, **opts)
        self.assertEqual(self.service.reuse(**call, action="verify", body={"ticket": plan["ticket"]})["error"],
                         "checks_unverified")
        self.hook("PostToolUse", command="cd apps/module && python3 -m unittest discover -s tests -q", response=response, **opts)
        self.assertEqual(self.service.reuse(**call, action="verify", body={"ticket": plan["ticket"]})["state"],
                         "checks_verified")
        self.hook("Stop", **opts)
        (module.parent / "package.json").write_text('{"name":"changed"}')
        self.assertEqual(self.recall("Fix validation")["state"], "no_match")

    def test_workdir_in_independently_registered_project_invalidates_parent_turn(self):
        module = self.work / "module"
        module.mkdir()
        self.store.authorize_project("private-child", module, mode="metadata")
        request = self.hook("UserPromptSubmit", prompt="Fix validation")["event_id"]
        self.hook("PostToolUse", command="python3 -m unittest discover", workdir=module,
                  response="Ran 2 tests in 0.001s\nOK")
        self.assertEqual(self.service.evidence(workspace=self.work, request_id=request)["error"], "unavailable_request")
        request = self.hook("UserPromptSubmit", prompt="Fix validation", session="shell-child")["event_id"]
        self.hook("PostToolUse", command="cd module && python3 -m unittest discover", session="shell-child",
                  response="Ran 2 tests in 0.001s\nOK")
        self.assertEqual(self.service.evidence(workspace=self.work, request_id=request)["error"], "unavailable_request")

    def test_guarded_reuse_checks_baseline_approval_and_fresh_check(self):
        self.learn_topics("training", ["validation"])
        opts = {"session": "reuse"}
        request = self.hook("UserPromptSubmit", prompt="Fix validation again", **opts)["event_id"]
        call = {"workspace": self.work, "request_id": request}
        plan = self.service.reuse(**call, action="plan")
        self.assertEqual(plan["state"], "planned")
        ticket = plan["ticket"]
        self.assertEqual(self.service.reuse(**call, action="confirm", body={"ticket": ticket,
                         "preconditions": [], "approved": True})["error"], "approval_required")
        path = self.work / "source.py"
        path.write_text("value = 2\n")
        approval = {"ticket": ticket, "preconditions": ["existing_tests"], "approved": True}
        self.assertEqual(self.service.reuse(**call, action="confirm", body=approval)["error"], "workspace_changed")
        plan = self.service.reuse(**call, action="plan")
        approval["ticket"] = plan["ticket"]
        self.assertEqual(self.service.reuse(**call, action="confirm", body=approval)["state"], "confirmed")
        self.assertEqual(self.service.reuse(**call, action="verify", body={"ticket": plan["ticket"]})["error"],
                         "checks_unverified")
        path.write_text("value = 3\n")
        self.hook("PostToolUse", command="python3 -m unittest discover -s tests -q",
                  response="Ran 2 tests in 0.001s\nOK", **opts)
        path.write_text("value = 4\n")
        self.assertEqual(self.service.reuse(**call, action="verify", body={"ticket": plan["ticket"]})["error"],
                         "checks_unverified")
        self.hook("PostToolUse", command="python3 -m unittest discover -s tests -q",
                  response="Ran 2 tests in 0.001s\nOK", **opts)
        self.assertEqual(self.service.reuse(**call, action="verify", body={"ticket": plan["ticket"]})["state"],
                         "checks_verified")
        self.hook("Stop", **opts)
        self.assertEqual(self.service.reuse(**call, action="plan")["error"], "unavailable_request")
        feedback = self.service.feedback(workspace=self.work)["feedback"]
        self.assertEqual([(item["outcome"], item["source_host"]) for item in feedback], [("passed", "codex")])
        self.hook("Stop", **opts)
        self.assertEqual(self.service.feedback(workspace=self.work)["feedback"], feedback)

    def test_prompt_prepares_reuse_with_one_explicit_confirmation(self):
        self.learn_topics("training", ["validation"])
        opts = {"session": "prompt-plan"}
        request = self.hook("UserPromptSubmit", prompt="Fix validation again", **opts)
        packet = json.loads(request["hook_context"].split("Data: ", 1)[1])
        call = {"workspace": self.work, "request_id": request["event_id"]}
        payload = {"ticket": packet["reuse_ticket"], "preconditions": packet["workflows"][0]["preconditions"],
                   "approved": False}
        self.assertEqual(self.service.reuse(**call, action="confirm", body=payload)["error"], "approval_required")
        self.assertEqual(self.service.reuse(**call, action="verify", body={"ticket": packet["reuse_ticket"]})["error"],
                         "approval_required")
        payload["approved"] = True
        (self.work / "source.py").write_text("value = 2\n")
        self.assertEqual(self.service.reuse(**call, action="confirm", body=payload)["error"], "workspace_changed")
        (self.work / "source.py").write_text("value = 1\n")
        self.assertEqual(self.service.reuse(**call, action="confirm", body=payload)["state"], "confirmed")
        self.hook("PostToolUse", command="python3 -m unittest discover -s tests -q",
                  response="Ran 2 tests in 0.001s\nOK", **opts)
        self.hook("Stop", **opts)
        receipt, = self.service.feedback(workspace=self.work)["feedback"]
        self.assertEqual(receipt["outcome"], "passed")

    def test_prompt_reuse_ticket_cannot_be_used_after_revoke_or_in_another_turn(self):
        self.learn_topics("training", ["validation"])
        first = self.hook("UserPromptSubmit", prompt="Fix validation", session="first")
        second = self.hook("UserPromptSubmit", prompt="Fix validation", session="second")
        packet = json.loads(first["hook_context"].split("Data: ", 1)[1])
        payload = {"ticket": packet["reuse_ticket"], "preconditions": packet["workflows"][0]["preconditions"],
                   "approved": True}
        call = {"workspace": self.work, "request_id": second["event_id"]}
        self.assertEqual(self.service.reuse(**call, action="confirm", body=payload)["error"], "invalid_ticket")
        self.store.revoke_project("demo")
        self.assertEqual(self.service.reuse(workspace=self.work, request_id=first["event_id"],
                                            action="confirm", body=payload)["error"], "not_authorized")

    def test_portable_import_is_deduplicated_and_has_no_recall_authority(self):
        self.learn_topics("training", ["validation"])
        bundle = self.service.export_workflows(workspace=self.work)
        serialized = json.dumps(bundle)
        for private in ("source.py", "argv", "event_id", "workflow_id", str(self.work)):
            self.assertNotIn(private, serialized)
        other = self.work.parent / "other"
        other.mkdir()
        self.store.authorize_project("other", other, mode="evidence", daily=True)
        self.assertEqual(self.service.import_workflows(workspace=other, bundle=bundle)["added"], 1)
        self.assertEqual(self.service.import_workflows(workspace=other, bundle=bundle)["duplicates"], 1)
        self.assertEqual(self.service.recall(workspace=other, query="Fix validation")["state"], "no_match")
        self.assertEqual(len(self.service.imported_workflows(workspace=other)["drafts"]), 1)
        bundle["workflows"][0]["steps"][0]["argv"] = ["unexpected"]
        self.assertEqual(self.service.import_workflows(workspace=other, bundle=bundle)["error"], "invalid_bundle")
        maintenance = MaintenanceService(self.store)
        preview = maintenance.preview_forget(project_id="other", workspace=other)
        result = maintenance.forget(project_id="other", workspace=other, ticket=preview["ticket"])
        self.assertEqual(result["removed"]["workflow_imports"], 1)

    def test_failed_check_feedback_expires_and_does_not_revise_the_workflow(self):
        self.learn_topics("training", ["validation"])
        opts = {"session": "failed", "host": "claude-code"}
        request = self.hook("UserPromptSubmit", prompt="Fix validation again", **opts)["event_id"]
        args = {"workspace": self.work, "request_id": request}
        plan = self.service.reuse(**args, action="plan")
        approval = {"ticket": plan["ticket"], "approved": True, "preconditions": plan["workflow"]["preconditions"]}
        self.assertEqual(self.service.reuse(**args, action="confirm", body=approval)["state"], "confirmed")
        failed = self.hook("PostToolUseFailure", command="python3 -m unittest discover -s tests -q", **opts)
        self.hook("Stop", **opts)
        feedback, = self.service.feedback(workspace=self.work)["feedback"]
        self.assertEqual((feedback["outcome"], feedback["check_event_id"]), ("failed", failed["event_id"]))
        self.assertEqual(self.recall("Fix validation")["workflows"][0]["revision"], plan["workflow"]["revision"])
        later = utc_time() + timedelta(days=31)
        self.assertEqual(self.service.feedback(workspace=self.work, now=later)["feedback"], [])
        removed = MaintenanceService(self.store).prune(project_id="demo", workspace=self.work, days=90, now=later)
        self.assertEqual(removed["removed"]["workflow_feedback"], 1)

    def test_guarded_reuse_cancel_closes_the_turn_plan(self):
        self.learn_topics("training", ["validation"])
        request = self.hook("UserPromptSubmit", host="claude-code", session="reuse",
                            prompt="Fix validation again")["event_id"]
        call = {"workspace": self.work, "request_id": request}
        plan = self.service.reuse(**call, action="plan")
        body = {"ticket": plan["ticket"]}
        self.assertEqual(self.service.reuse(**call, action="cancel", body=body)["state"], "cancelled")
        self.assertEqual(self.service.reuse(**call, action="plan")["error"], "reuse_closed")

    def test_stop_verifies_reuse_without_a_separate_tool_call(self):
        self.learn_topics("training", ["validation"])
        request = self.hook("UserPromptSubmit", session="automatic", prompt="Fix validation")["event_id"]
        call = {"workspace": self.work, "request_id": request}
        plan = self.service.reuse(**call, action="plan")
        self.service.reuse(**call, action="confirm", body={"ticket": plan["ticket"], "approved": True,
                                                         "preconditions": plan["workflow"]["preconditions"]})
        self.hook("PostToolUse", session="automatic", command="python3 -m unittest discover -s tests -q",
                  response="Ran 2 tests in 0.001s\nOK")
        self.assertEqual(self.service.feedback(workspace=self.work)["feedback"], [])
        self.hook("Stop", session="automatic")
        self.assertEqual(self.service.feedback(workspace=self.work)["feedback"][0]["outcome"], "passed")

    def test_stop_keeps_completed_reuse_when_an_additional_supported_check_passes(self):
        self.learn_topics("training", ["validation"])
        opts = {"session": "additional-check"}
        request = self.hook("UserPromptSubmit", prompt="Fix validation", **opts)["event_id"]
        call = {"workspace": self.work, "request_id": request}
        plan = self.service.reuse(**call, action="plan")
        approval = {"ticket": plan["ticket"], "approved": True, "preconditions": plan["workflow"]["preconditions"]}
        self.assertEqual(self.service.reuse(**call, action="confirm", body=approval)["state"], "confirmed")
        self.hook("PostToolUse", command="python3 -m unittest discover -s tests -q",
                  response="Ran 2 tests in 0.001s\nOK", **opts)
        self.hook("PostToolUse", command="python3 -m unittest discover -s tests",
                  response="Ran 2 tests in 0.001s\nOK", **opts)
        self.hook("Stop", **opts)
        feedback, = self.service.feedback(workspace=self.work)["feedback"]
        self.assertEqual(feedback["outcome"], "passed")
        opts = {"session": "additional-failure"}
        request = self.hook("UserPromptSubmit", prompt="Fix validation", **opts)["event_id"]
        call["request_id"] = request
        plan = self.service.reuse(**call, action="plan")
        approval["ticket"] = plan["ticket"]
        self.assertEqual(self.service.reuse(**call, action="confirm", body=approval)["state"], "confirmed")
        self.hook("PostToolUse", command="python3 -m unittest discover -s tests -q",
                  response="Ran 2 tests in 0.001s\nOK", **opts)
        self.hook("PostToolUse", command="python3 -m unittest discover -s tests",
                  response="FAILED (failures=1)", **opts)
        self.hook("Stop", **opts)
        self.assertEqual(len(self.service.feedback(workspace=self.work)["feedback"]), 1)

    def test_reuse_recognizes_python_checks_with_bytecode_disabled(self):
        self.learn_topics("training", ["validation"])
        opts = {"session": "bytecode-disabled"}
        request = self.hook("UserPromptSubmit", prompt="Fix validation", **opts)["event_id"]
        call = {"workspace": self.work, "request_id": request}
        plan = self.service.reuse(**call, action="plan")
        approval = {"ticket": plan["ticket"], "approved": True, "preconditions": plan["workflow"]["preconditions"]}
        self.assertEqual(self.service.reuse(**call, action="confirm", body=approval)["state"], "confirmed")
        self.hook("PostToolUse", command="PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -q",
                  response="Ran 2 tests in 0.001s\nOK", **opts)
        self.hook("Stop", **opts)
        feedback, = self.service.feedback(workspace=self.work)["feedback"]
        self.assertEqual(feedback["outcome"], "passed")

    def test_stop_discards_early_verification_when_workspace_changes(self):
        self.learn_topics("training", ["validation"])
        request = self.hook("UserPromptSubmit", session="drift", prompt="Fix validation")["event_id"]
        call = {"workspace": self.work, "request_id": request}
        plan = self.service.reuse(**call, action="plan")
        self.service.reuse(**call, action="confirm", body={"ticket": plan["ticket"], "approved": True,
                                                         "preconditions": plan["workflow"]["preconditions"]})
        self.hook("PostToolUse", session="drift", command="python3 -m unittest discover -s tests -q",
                  response="Ran 2 tests in 0.001s\nOK")
        self.assertEqual(self.service.reuse(**call, action="verify", body={"ticket": plan["ticket"]})["state"],
                         "checks_verified")
        (self.work / "source.py").write_text("changed after verification\n")
        self.hook("Stop", session="drift")
        self.assertEqual(self.service.feedback(workspace=self.work)["feedback"], [])

    def test_stop_uses_last_check_after_manual_verification(self):
        self.learn_topics("training", ["validation"])
        opts = {"session": "last-check", "host": "claude-code"}
        request = self.hook("UserPromptSubmit", prompt="Fix validation", **opts)["event_id"]
        call = {"workspace": self.work, "request_id": request}
        plan = self.service.reuse(**call, action="plan")
        self.service.reuse(**call, action="confirm", body={"ticket": plan["ticket"], "approved": True,
                                                         "preconditions": plan["workflow"]["preconditions"]})
        self.hook("PostToolUse", command="python3 -m unittest discover -s tests -q",
                  response={"exit_code": 0}, **opts)
        self.assertEqual(self.service.reuse(**call, action="verify", body={"ticket": plan["ticket"]})["state"],
                         "checks_verified")
        failed = self.hook("PostToolUseFailure", command="python3 -m unittest discover -s tests -q", **opts)
        self.hook("Stop", **opts)
        item, = self.service.feedback(workspace=self.work)["feedback"]
        self.assertEqual((item["outcome"], item["check_event_id"]), ("failed", failed["event_id"]))

    def test_confirmation_retry_keeps_check_boundary_and_preview_can_be_cancelled(self):
        self.learn_topics("training", ["validation"])
        request = self.hook("UserPromptSubmit", session="retry", prompt="Fix validation")["event_id"]
        call = {"workspace": self.work, "request_id": request}
        plan = self.service.reuse(**call, action="plan")
        body = {"ticket": plan["ticket"]}
        approval = body | {"approved": True, "preconditions": plan["workflow"]["preconditions"]}
        self.assertEqual(self.service.reuse(**call, action="status", body=body)["verification"], "approval_required")
        self.service.reuse(**call, action="confirm", body=approval)
        (self.work / "source.py").write_text("changed within confirmed scope\n")
        self.assertEqual(self.service.reuse(**call, action="confirm", body=approval)["state"], "confirmed")
        self.hook("PostToolUse", session="retry", command="python3 -m unittest discover -s tests -q",
                  response="Ran 2 tests in 0.001s\nOK")
        self.assertEqual(self.service.reuse(**call, action="confirm", body=approval)["state"], "confirmed")
        self.assertEqual(self.service.reuse(**call, action="status", body=body)["verification"], "checks_verified")
        self.assertEqual(self.service.reuse(**call, action="verify", body=body)["state"], "checks_verified")
        self.assertEqual(self.service.reuse(**call, action="cancel", body=body)["state"], "cancelled")
        self.assertEqual(self.service.reuse(**call, action="status", body=body)["state"], "cancelled")
        self.hook("Stop", session="retry")
        self.assertEqual(self.service.feedback(workspace=self.work)["feedback"], [])

    def test_guarded_reuse_rejects_paused_revision_and_unmatched_turn(self):
        self.learn_topics("training", ["validation"])
        unmatched = self.hook("UserPromptSubmit", session="other", prompt="Fix pagination")["event_id"]
        self.assertEqual(self.service.reuse(workspace=self.work, request_id=unmatched, action="plan")["error"],
                         "no_selected_workflow")
        request = self.hook("UserPromptSubmit", session="candidate", prompt="Fix validation")["event_id"]
        call = {"workspace": self.work, "request_id": request}
        plan = self.service.reuse(**call, action="plan")
        item = plan["workflow"]
        self.assertEqual(self.service.set_enabled(workspace=self.work, workflow_id=item["workflow_id"],
                                                 revision=item["revision"], enabled=False)["state"], "paused")
        approval = {"ticket": plan["ticket"], "preconditions": item["preconditions"], "approved": True}
        self.assertEqual(self.service.reuse(**call, action="confirm", body=approval)["error"], "stale_workflow")
        self.assertEqual(self.service.reuse(**call, action="cancel", body={"ticket": plan["ticket"]})["state"],
                         "cancelled")

    def test_direct_topics_beat_newer_partial_matches_and_id_lookup_is_exact(self):
        self.learn_topics("older", ["validation", "pagination"])
        self.learn_topics("newer", ["validation"])
        ranked = self.recall("Fix validation in pagination")["workflows"]
        self.assertEqual([len(item["topics"]) for item in ranked], [2, 1])
        exact = self.recall(ranked[0]["workflow_id"])
        self.assertEqual(exact["workflows"], ranked[:1])
        self.assertEqual(self.recall("a" * 64)["state"], "no_match")

    def test_explicit_paths_disambiguate_and_equal_matches_do_not_select_a_plan(self):
        self.learn_topics("api", ["validation", "api"])
        (self.work / "view.py").write_text("value = 1\n")
        request, draft, opts = self.observe(session="ui")
        draft["topics"] = ["validation", "ui"]
        for step in draft["steps"][:2]:
            step["anchor"] = "view.py"
        self.assertEqual(self.submit(request, draft)["state"], "staged")
        self.hook("Stop", **opts)
        self.assertEqual(self.recall("Fix validation")["state"], "ambiguous")
        req = self.hook("UserPromptSubmit", prompt="Fix validation", session="ambiguous")["event_id"]
        self.assertEqual(self.service.reuse(workspace=self.work, request_id=req, action="plan")["error"],
                         "no_selected_workflow")
        result = self.recall("Fix validation in view.py")
        self.assertEqual(result["state"], "matched")
        self.assertEqual(result["workflows"][0]["topics"], ["ui", "validation"])
        self.assertEqual(self.recall("Fix validation in unrelated.py")["state"], "no_match")
        self.assertEqual(self.recall("Fix validation in ../external.py")["state"], "no_match")
        self.assertEqual(self.recall("Fix validation in /tmp/source.py")["state"], "no_match")
        self.assertEqual(self.recall(f"Fix validation in {self.work / 'view.py'}")["state"], "matched")

    def test_natural_bug_report_can_recall_but_explanation_remains_silent(self):
        self.learn_topics("training", ["validation"])
        self.assertEqual(self.recall("Validation is broken")["state"], "matched")
        self.assertEqual(self.recall("Explain why validation is broken")["state"], "no_match")

    def test_compound_topic_can_match_a_partial_term_with_the_exact_edit_file(self):
        request, proposal, options = self.observe(session="build-training", prompt="Fix build output paths")
        proposal["topics"] = ["build-paths"]
        self.assertEqual(self.submit(request, proposal)["state"], "staged")
        self.hook("Stop", **options)
        recall = dict(workspace=self.work, semantic=True)
        query = "Fix build manifest output in source.py"
        result = self.service.recall(**recall, query=query)
        self.assertEqual(result["state"], "matched")
        self.assertEqual(result["workflows"][0]["topics"], ["build-paths"])
        for unrelated in ("Fix build manifest output", "Fix build manifest output in other.py",
                          "Add a build manifest in source.py", "Fix keyboard navigation in source.py",
                          "Explain why build manifest output fails in source.py"):
            self.assertEqual(self.service.recall(**recall, query=unrelated)["state"], "no_match", unrelated)
        self.assertEqual(self.recall(query)["state"], "no_match")
        packet = self.hook("UserPromptSubmit", prompt=query, session="build-holdout")
        plan = self.service.reuse(workspace=self.work, request_id=packet["event_id"], action="plan")
        self.assertEqual(plan["workflow"]["workflow_id"], result["workflows"][0]["workflow_id"])

    def test_file_name_alone_does_not_count_as_a_workflow_topic(self):
        request, proposal, opts = self.observe(session="filename-training", prompt="Fix source parsing")
        proposal["topics"] = ["parsing"]
        anchor = self.work / "parsing.py"
        anchor.write_text("value = 1\n")
        for step in proposal["steps"][:2]:
            step["anchor"] = anchor.name
        self.assertEqual(self.submit(request, proposal)["state"], "staged")
        self.hook("Stop", **opts)
        match = self.service.recall(workspace=self.work, query="Fix parsing in parsing.py", semantic=True)
        self.assertEqual(match["state"], "matched")
        for prompt in ("Fix padding in parsing.py", "Fix padding in ./parsing.py",
                       f"Fix padding in {anchor}"):
            result = self.service.recall(workspace=self.work, query=prompt, semantic=True)
            self.assertEqual(result["state"], "no_match", prompt)

    def test_capacity_is_reported_before_staging_and_explicit_removal_frees_slot(self):
        with patch("once.procedures.workflows.MAX_WORKFLOWS", 2):
            self.learn_topics("existing", ["validation"])
            first, draft, first_opts = self.observe(session="first")
            draft["topics"] = ["pagination"]
            self.assertEqual(self.submit(first, draft)["state"], "staged")
            second, other, second_opts = self.observe(session="second")
            other["topics"] = ["caching"]
            self.assertEqual(self.submit(second, other)["error"], "workflow_capacity")
            self.hook("Stop", **first_opts)
            items = self.service.list(workspace=self.work)["workflows"]
            self.assertEqual(len(items), 2)
            old = next(item for item in items if item["topics"] == ["validation"])
            self.assertEqual(self.service.remove(workspace=self.work, workflow_id=old["workflow_id"],
                                                 revision=old["revision"] + 1)["error"], "conflict")
            self.assertEqual(self.service.remove(workspace=self.work, workflow_id=old["workflow_id"],
                                                 revision=old["revision"])["state"], "removed")
            self.assertEqual(self.submit(second, other)["state"], "staged")
            self.hook("Stop", **second_opts)
            self.assertEqual(len(self.service.list(workspace=self.work)["workflows"]), 2)
            self.assertEqual(self.recall("Fix validation")["state"], "no_match")
            self.assertEqual(self.recall("Fix caching")["state"], "matched")

    def test_remove_clears_pending_refresh_and_invalidates_selected_reuse(self):
        self.learn_topics("training", ["validation"])
        item = self.recall("Fix validation")["workflows"][0]
        request = self.hook("UserPromptSubmit", prompt="Fix validation", session="reuse")["event_id"]
        self.assertEqual(self.service.reuse(workspace=self.work, request_id=request, action="plan")["state"], "planned")
        refresh, draft, options = self.observe(session="refresh")
        draft["topics"] = ["validation"]
        self.assertEqual(self.submit(refresh, draft)["state"], "staged")
        self.assertEqual(self.service.remove(workspace=self.work, workflow_id=item["workflow_id"],
                                             revision=item["revision"])["state"], "removed")
        self.assertEqual(self.service.reuse(workspace=self.work, request_id=request, action="plan")["error"], "no_selected_workflow")
        self.hook("Stop", **options)
        self.assertEqual(self.recall("Fix validation")["state"], "no_match")

    def test_local_semantic_recall_is_opt_in_and_below_literal_matches(self):
        self.learn_topics("older", ["validation", "参数校验"])
        for query in ("Fix input checking", "修复输入验证", "Fix input checks"):
            with self.subTest(query=query):
                self.assertEqual(self.recall(query)["state"], "no_match")
                result = self.service.recall(workspace=self.work, query=query, semantic=True)
                self.assertEqual(result["workflows"][0]["topics"], ["validation", "参数校验"])
        self.learn_topics("newer", ["input-checking"])
        result = self.service.recall(workspace=self.work, query="Fix input checking", semantic=True)
        self.assertEqual(result["workflows"][0]["topics"], ["input-checking"])
        for query in ("Explain how to fix input checking", "请说明如何修复输入验证",
                      "Do not fix input checking", "别修复输入验证", "Fix input checking in another project",
                      "Correct the remembered workflow for unrelated caching"):
            with self.subTest(query=query):
                self.assertEqual(self.service.recall(workspace=self.work, query=query, semantic=True)["state"], "no_match")

    def test_hook_recall_uses_compact_bounded_context_and_excludes_query_text(self):
        self.learn_topics("a", ["validation", "参数校验"])
        result = self.hook("UserPromptSubmit", host="claude-code", session="b",
                           prompt="Fix validation and run all checks. PRIVATE_QUERY")
        context = result["hook_context"]
        self.assertLessEqual(len(context.encode()), 2048)
        self.assertIn("Once procedure context.", context)
        self.assertIn("source.py", context)
        self.assertNotIn("checkpoint_ref", context)
        self.assertNotIn("PRIVATE_QUERY", context)

    def test_oversized_workflow_context_keeps_a_resolvable_revision_reference(self):
        self.learn_topics("a", ["validation"])
        with patch("once.procedures.workflows.WORKFLOW_CONTEXT_BYTES", 480):
            result = self.hook("UserPromptSubmit", host="claude-code", session="large",
                               prompt="Fix validation again")
        context = result["hook_context"]
        self.assertLessEqual(len(context.encode()), 480)
        packet = json.loads(context.split("Data: ", 1)[1])
        self.assertEqual(packet["workflows"], [])
        self.assertNotIn("reuse_ticket", packet)
        reference = packet["workflow_ref"]
        item = self.recall(reference["workflow_id"])["workflows"][0]
        self.assertEqual(item["revision"], reference["revision"])
        self.assertIn("checkpoint_ref", item)

    def test_staged_multistep_candidate_finalizes_only_on_stop_and_recalls(self):
        request, draft, opts = self.observe()
        evidence = self.service.evidence(workspace=self.work, request_id=request)
        self.assertEqual(evidence["state"], "observed")
        self.assertEqual(len(evidence["observations"]), 3)
        self.assertEqual(self.submit(request, draft)["state"], "staged")
        self.assertEqual(self.recall("Fix validation again")["state"], "no_match")
        self.hook("Stop", **opts)
        result = self.recall("修复参数校验")
        self.assertEqual(result["state"], "matched")
        self.assertEqual(result["workflows"][0]["steps"][-1]["argv"], ["python3", "-m", "unittest", "discover", "-s", "tests", "-q"])
        self.assertEqual(result["workflows"][0]["source"], "host_summary")
        response = self.hook("UserPromptSubmit", host="claude-code", session="b", prompt="修复参数校验")
        self.assertIn("Once workflow context", response["hook_context"])
        self.assertIn("source.py", response["hook_context"])
        self.assertNotIn(b"PRIVATE_OUTPUT", self.store.database.path.read_bytes())

    def test_rejects_invalid_references_paths_and_unverified_check(self):
        request, draft, opts = self.observe()
        forged = json.loads(json.dumps(draft))
        forged["steps"][0]["event_id"] = "1" * 64
        self.assertIn("error", self.submit(request, forged))
        forged = json.loads(json.dumps(draft))
        forged["steps"][1]["anchor"] = "../outside.py"
        self.assertIn("error", self.submit(request, forged))
        forged = json.loads(json.dumps(draft))
        forged["steps"][-1]["event_id"] = draft["steps"][1]["event_id"]
        self.assertIn("error", self.submit(request, forged))
        self.hook("Stop", **opts)
        self.assertEqual(self.recall("fix validation")["state"], "no_match")

    def test_failure_after_submission_prevents_publication(self):
        request, draft, opts = self.observe(host="claude-code")
        self.assertEqual(self.submit(request, draft)["state"], "staged")
        self.hook("PostToolUseFailure", command="python3 -m unittest discover -s tests -q", **opts)
        self.hook("Stop", **opts)
        self.assertEqual(self.recall("fix validation")["state"], "no_match")

    def test_correction_requires_explicit_user_request_and_revision(self):
        request, draft, opts = self.observe()
        self.assertEqual(self.submit(request, draft)["state"], "staged")
        self.hook("Stop", **opts)
        before = self.recall("fix validation")["workflows"][0]
        request, newer, opts = self.observe(session="b", prompt="Fix validation again")
        newer["replaces"] = {"workflow_id": before["workflow_id"], "revision": before["revision"]}
        self.assertIn("error", self.submit(request, newer))
        self.hook("Stop", **opts)
        request, newer, opts = self.observe(host="claude-code", session="c",
            prompt="Correct the remembered workflow for validation: fix validation using tests first")
        newer["replaces"] = {"workflow_id": before["workflow_id"], "revision": before["revision"]}
        newer["preconditions"] = ["existing_tests", "review_current_changes"]
        self.assertEqual(self.submit(request, newer)["state"], "staged")
        self.hook("Stop", **opts)
        after = self.recall("fix validation")["workflows"][0]
        self.assertEqual(after["revision"], before["revision"] + 1)
        self.assertEqual(after["source_host"], "claude-code")
        self.assertEqual(after["supersedes"], before["checkpoint_ref"])

    def test_wrong_turn_pause_scope_and_forget(self):
        request, draft, opts = self.observe()
        self.assertEqual(self.submit(request, draft)["state"], "staged")
        self.hook("Stop", turn="wrong")
        self.assertEqual(self.recall("fix validation")["state"], "no_match")
        request, draft, opts = self.observe(session="b")
        self.assertEqual(self.submit(request, draft)["state"], "staged")
        self.hook("Stop", **opts)
        self.assertEqual(self.recall("do not fix validation")["state"], "no_match")
        self.assertEqual(self.recall("explain validation")["state"], "no_match")
        other = self.work.parent / "other"
        other.mkdir()
        self.store.authorize_project("other", other, mode="evidence", daily=True)
        self.assertEqual(self.service.recall(workspace=other, query="fix validation")["state"], "no_match")
        self.store.pause_project("demo")
        self.assertIn("error", self.recall("fix validation"))
        maintenance = MaintenanceService(self.store)
        preview = maintenance.preview_forget(project_id="demo", workspace=self.work)
        result = maintenance.forget(project_id="demo", workspace=self.work, ticket=preview["ticket"])
        self.assertTrue(all(value == 0 for value in result["remaining"].values()))

    def test_same_steps_refresh_after_configuration_change_and_pause_is_preserved(self):
        request, draft, opts = self.observe()
        self.assertEqual(self.submit(request, draft)["state"], "staged")
        self.hook("Stop", **opts)
        previous = self.recall("fix validation")["workflows"][0]
        (self.work / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
        self.assertEqual(self.recall("fix validation")["state"], "no_match")
        request, draft, opts = self.observe(host="claude-code", session="b")
        self.assertEqual(self.submit(request, draft)["state"], "staged")
        self.hook("Stop", **opts)
        item = self.recall("fix validation")["workflows"][0]
        self.assertEqual(item["workflow_id"], previous["workflow_id"])
        self.assertEqual(item["revision"], 2)
        self.assertEqual(self.service.set_enabled(workspace=self.work, workflow_id=item["workflow_id"], enabled=False,
                         revision=2)["state"], "paused")
        request, draft, opts = self.observe(session="c")
        self.assertEqual(self.submit(request, draft)["state"], "staged")
        self.hook("Stop", **opts)
        paused = self.service.list(workspace=self.work)["workflows"][0]
        self.assertEqual(paused["state"], "paused")
        self.assertEqual(self.recall("fix validation")["state"], "no_match")
        self.assertEqual(self.service.set_enabled(workspace=self.work, workflow_id=item["workflow_id"], enabled=True,
                         revision=paused["revision"])["state"], "ready")

    def test_wrong_native_tool_turn_and_disable_discard_pending_candidate(self):
        request, draft, opts = self.observe()
        self.hook("PostToolUse", turn="other", command="python3 -c 'print(1)'")
        self.assertIn("error", self.submit(request, draft))
        self.hook("Stop", **opts)
        request, draft, opts = self.observe(session="b")
        self.assertEqual(self.submit(request, draft)["state"], "staged")
        self.store.disable_daily("demo", self.work)
        self.store.authorize_project("demo", self.work, mode="evidence", daily=True)
        self.hook("Stop", **opts)
        self.assertEqual(self.recall("fix validation")["state"], "no_match")

    def test_anchor_disappearance_and_unverified_codex_check_are_fail_closed(self):
        request, draft, opts = self.observe()
        self.assertEqual(self.submit(request, draft)["state"], "staged")
        self.hook("Stop", **opts)
        (self.work / "source.py").unlink()
        self.assertEqual(self.recall("fix validation")["state"], "no_match")
        (self.work / "source.py").write_text("value = 1\n")
        request, draft, opts = self.observe(session="b")
        unknown = self.hook("PostToolUse", command="npm test", response="finished", **opts)
        draft["steps"][-1]["event_id"] = unknown["event_id"]
        self.assertIn("error", self.submit(request, draft))

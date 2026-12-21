from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from once.adapters.codex.events import normalize_event
from once.adapters.codex.hook import capture_event
from once.adapters.codex.history import import_history
from once.learning.tasks import TaskRepository
from once.store import EventStore
from once.store.evidence import EvidenceStore
from once.store.queue import EventQueue


NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
GOAL = {"intent": "add_boolean_flag", "task": "private-task-label"}
CHECK = {"outcome": "passed", "checks": 3, "independent": True}
TEACHING = {"task": "private-task-label", "module": "mobile", "parameter": "boolean_default",
            "value": False, "explicit_wins": True}


class EvidenceAndTasksTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.store = EventStore(root / "data")
        self.policy = self.store.authorize_project("demo", self.workspace, mode="evidence")
        self.evidence = EvidenceStore(self.store)
        self.tasks = TaskRepository(self.store)
        self.number = 0

    def event(self, name="UserPromptSubmit", *, session="session-a", source="live", project="demo", workspace=None):
        self.number += 1
        context = self.store.capture_context(project, workspace or self.workspace)
        event = normalize_event({"hook_event_name": name, "session_id": session, "tool_name": "Bash"},
                                project_id=project, authorized=True, project_key=context.key,
                                delivery_id=f"event-{self.number}")
        self.assertEqual(self.store.record_event(event, project_id=project,
                                               consent_version=context.policy.consent_version, source=source)["state"], "recorded")
        return event["event_id"]

    def add(self, event_id, kind, value, provenance="user", **overrides):
        return self.evidence.record(event_id=event_id, kind=kind, value=value, provenance=provenance,
                                    **({"project_id": "demo", "consent_version": self.policy.consent_version,
                                       "now": NOW} | overrides))

    def rebuild(self, now=NOW):
        return self.tasks.rebuild("demo", now=now)["tasks"]

    def goal(self, *, label=GOAL["task"], session="session-a", source="live"):
        event = self.event(session=session, source=source)
        self.assertEqual(self.add(event, "goal_summary", GOAL | {"task": label})["state"], "recorded")
        return event

    def check(self, *, provenance="project_check", value=CHECK, session="session-a"):
        event = self.event("PostToolUse", session=session)
        self.assertEqual(self.add(event, "check_result", value, provenance)["state"], "recorded")
        return event

    def test_explicit_evidence_and_independent_review(self):
        first = self.goal()
        change = self.event("PostToolUse")
        self.assertEqual(self.add(change, "structural_change", {"operation": "add", "resource": "registry",
                             "count": 1, "module": "mobile", "value_type": "boolean", "observed_value": False},
                             "tool_observation")["state"], "recorded")
        self.check()
        last = self.event("Stop")
        tasks = self.rebuild()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_id"], first)
        self.assertEqual(tasks[0]["state"], "ready_for_review")
        self.assertEqual(tasks[0]["event_ids"][-1], last)
        self.assertEqual(self.rebuild(), tasks)
        self.assertNotIn(b"private-task-label", self.store.database.path.read_bytes())

    def test_stop_alone_and_model_or_user_claim_do_not_confirm_success(self):
        self.goal()
        self.event("Stop")
        self.assertEqual(self.rebuild()[0]["state"], "incomplete")
        self.goal(label="another-task")
        self.check(provenance="user")
        self.event("Stop")
        self.assertEqual([task["state"] for task in self.rebuild()], ["incomplete", "incomplete"])

    def test_correction_after_stop_stays_with_task_and_requires_new_check(self):
        first = self.goal()
        self.check()
        self.event("Stop")
        original = self.rebuild()[0]
        correction = self.event()
        self.assertEqual(self.add(correction, "user_teaching", TEACHING)["state"], "recorded")
        self.event("Stop")
        tasks = self.rebuild()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_id"], first)
        self.assertEqual(tasks[0]["state"], "incomplete")
        self.assertGreater(tasks[0]["revision"], original["revision"])
        self.check()
        self.event("Stop")
        self.assertEqual(self.rebuild()[0]["state"], "ready_for_review")

    def test_new_goal_splits_and_unknown_request_stays_incomplete(self):
        first = self.goal()
        self.check()
        self.event("Stop")
        second = self.goal(label="different-task")
        self.event()
        self.check()
        self.event("Stop")
        tasks = self.rebuild()
        self.assertEqual([task["task_id"] for task in tasks], [first, second])
        self.assertEqual(tasks[0]["state"], "ready_for_review")
        self.assertIn("ambiguous_request", tasks[1]["gaps"])
        self.assertEqual(tasks[1]["state"], "incomplete")

    def test_evidence_authorization_type_and_scope(self):
        event = self.event()
        self.assertEqual(self.add(event, "goal_summary", GOAL | {"raw": "PRIVATE_FIXTURE"}),
                         {"error": "invalid_evidence"})
        self.assertEqual(self.add(event, "check_result", CHECK, "project_check"),
                         {"error": "invalid_evidence"})
        first = self.add(event, "goal_summary", GOAL)
        self.assertEqual(self.add(event, "goal_summary", GOAL)["state"], "duplicate")
        self.assertEqual(len(self.evidence.list_for_learning("demo", now=NOW)), 1)
        self.assertNotIn("private-task-label", str(first))
        other = self.workspace.parent / "second"
        other.mkdir()
        other_policy = self.store.authorize_project("other", other, mode="evidence")
        self.assertEqual(self.add(event, "goal_summary", GOAL, project_id="other",
                                  consent_version=other_policy.consent_version), {"error": "unknown_event"})
        metadata = self.store.authorize_project("demo", self.workspace, mode="metadata")
        self.assertEqual(self.add(event, "goal_summary", GOAL, consent_version=metadata.consent_version),
                         {"error": "not_authorized"})
        self.assertEqual(self.evidence.list_for_learning("demo", now=NOW), {"error": "not_authorized"})
        self.assertEqual(self.rebuild()[0]["state"], "incomplete")
        self.assertNotIn(b"PRIVATE_FIXTURE", self.store.database.path.read_bytes())

    def test_expired_evidence_invalidates_task_and_can_be_pruned(self):
        self.goal()
        self.check()
        self.event("Stop")
        self.assertEqual(self.rebuild()[0]["state"], "ready_for_review")
        expired = NOW + timedelta(days=8)
        self.assertEqual(self.rebuild(now=expired)[0]["state"], "incomplete")
        self.assertEqual(self.evidence.list_for_learning("demo", now=expired), [])
        self.assertEqual(self.evidence.prune_expired("demo", now=expired), 2)

    def test_gap_and_exclusion_disable_ready_state(self):
        self.goal()
        check = self.check()
        self.add(check, "exclusion", {"reason": "temporary_workaround"})
        self.event("Stop")
        self.assertEqual(self.rebuild()[0]["state"], "incomplete")
        self.check()
        self.event("Stop")
        self.assertEqual(self.rebuild()[0]["state"], "ready_for_review")
        context = self.store.capture_context("demo", self.workspace)
        queue = EventQueue(self.store, capacity=1)
        payload = {"hook_event_name": "Stop", "session_id": "session-a"}
        capture_event(queue, payload, context, delivery_id="gap-first")
        capture_event(queue, payload, context, delivery_id="gap-second")
        queue.drain()
        self.assertIn("capture_gap", self.rebuild()[0]["gaps"])
        self.assertEqual(self.rebuild()[0]["state"], "incomplete")

    def test_failed_check_and_later_tool_do_not_confirm(self):
        self.goal()
        self.check()
        self.event("PostToolUse")
        self.event("Stop")
        self.assertEqual(self.rebuild()[0]["state"], "incomplete")
        failed = self.check()
        self.add(failed, "tool_exit", {"exit_code": 1}, "tool_observation")
        self.event("Stop")
        self.assertEqual(self.rebuild()[0]["state"], "incomplete")

    def test_replay_does_not_create_learning_task(self):
        self.goal(source="replay")
        self.event("Stop", source="replay")
        self.assertEqual(self.rebuild(), [])

    def test_explicit_correction_can_resume_earlier_goal(self):
        first = self.goal()
        self.check()
        self.event("Stop")
        second = self.goal(label="other-task")
        self.check()
        self.event("Stop")
        correction = self.event()
        self.add(correction, "user_teaching", TEACHING)
        self.check()
        self.event("Stop")
        tasks = self.rebuild()
        self.assertEqual([task["task_id"] for task in tasks], [first, second])
        self.assertIn(correction, tasks[0]["event_ids"])
        self.assertNotIn(correction, tasks[1]["event_ids"])
        self.assertEqual([task["state"] for task in tasks], ["ready_for_review", "ready_for_review"])

    def test_excluded_goal_cannot_make_task_ready(self):
        event = self.goal()
        self.add(event, "exclusion", {"reason": "temporary_workaround"})
        self.check()
        self.event("Stop")
        task = self.rebuild()[0]
        self.assertIsNone(task["intent"])
        self.assertEqual(task["state"], "incomplete")

    def test_partial_history_remains_incomplete_even_with_check_evidence(self):
        header = {"format": "once.codex.hook-export", "version": 1, "project_id": "demo", "export_id": "partial"}
        lines = [json.dumps(header), "bad line"]
        for name in ("UserPromptSubmit", "PostToolUse", "Stop"):
            lines.append(json.dumps({"record_id": name, "payload": {"hook_event_name": name,
                                     "session_id": "history-session", "tool_name": "Bash"}}))
        path = self.workspace / "selected.jsonl"
        path.write_text("\n".join(lines), encoding="utf-8")
        self.assertEqual(import_history(self.store, path, project_id="demo", workspace=self.workspace)["state"], "partial")
        request, tool, _ = self.store.list_events("demo")
        self.add(request["event_id"], "goal_summary", GOAL)
        self.add(tool["event_id"], "check_result", CHECK, "project_check")
        task = self.rebuild()[0]
        self.assertIn("incomplete_history", task["gaps"])
        self.assertEqual(task["state"], "incomplete")


if __name__ == "__main__":
    unittest.main()

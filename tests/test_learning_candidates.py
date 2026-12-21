from datetime import timedelta
import json

from m2_support import M2Fixture, NOW
from once.learning.extract import LearningService
from once.learning.teaching import TeachingService


class LearningCandidateTest(M2Fixture):
    def setUp(self):
        super().setUp()
        self.learning = LearningService(self.store)
        self.teaching = TeachingService(self.store)

    def prepare(self, task, **overrides):
        return self.learning.prepare(**({"project_id": "demo", "task_id": task["task_id"],
                                         "workspace": self.workspace, "now": NOW} | overrides))

    def propose(self, task, response, **overrides):
        return self.learning.propose(**({"project_id": "demo", "task_id": task["task_id"],
                                         "workspace": self.workspace, "response": response, "now": NOW} | overrides))

    def teach(self, module="mobile", value=False, *, session="session-a"):
        event = self.event(session=session)
        packet = self.teaching.prepare(project_id="demo", event_id=event, workspace=self.workspace)
        self.assertEqual(packet["state"], "ready")
        response = {"ticket": packet["ticket"], "module": module, "value": value, "explicit_wins": True}
        result = self.teaching.submit(project_id="demo", event_id=event, workspace=self.workspace, response=response, now=NOW)
        self.assertEqual(result["state"], "recorded")
        self.event("Stop", session=session)
        return result["evidence_id"]

    def test_task_packet_is_scoped_and_observation_does_not_create_default(self):
        task = self.successful_task()
        packet = self.prepare(task)
        self.assertEqual(packet["state"], "ready")
        self.assertEqual(packet["eligible_proof"]["change_refs"], [task["change"]])
        self.assertNotIn(str(self.workspace), json.dumps(packet))
        self.assertNotIn("PRIVATE_FIXTURE", json.dumps(packet))
        other = self.successful_task(session="other-session", label="other-task")
        packet = self.prepare(task)
        self.assertNotIn(other["goal"], json.dumps(packet))
        response = self.proposal(packet, task, [{"module": "mobile", "value": False, "source_ref": task["change"]}])
        draft = self.propose(task, response)["candidate"]
        self.assertEqual(draft["defaults"], [])
        self.assertEqual(draft["unresolved_defaults"], [{"module": "mobile", "reason": "unconfirmed_default"}])
        missing = self.propose(task, self.proposal(packet, task, [{"module": "mobile", "value": False, "source_ref": None}]))
        self.assertEqual(missing["candidate"]["defaults"], [])

    def test_proof_must_reference_current_task_and_correct_kind(self):
        first = self.successful_task()
        second = self.successful_task(session="different")
        packet = self.prepare(first)
        for ref in (second["change"], first["goal"], "f" * 64):
            proposal = self.proposal(packet, first)
            proposal["proof"]["change_ref"] = ref
            self.assertEqual(self.propose(first, proposal), {"error": "invalid_evidence"})

    def test_unknown_fields_or_workflow_are_not_executable(self):
        task = self.successful_task()
        packet = self.prepare(task)
        response = self.proposal(packet, task)
        self.assertEqual(self.propose(task, response | {"command": "PRIVATE_FIXTURE"}), {"error": "invalid_candidate"})
        self.assertEqual(self.propose(task, response | {"workflow": "arbitrary-shell"}), {"error": "invalid_candidate"})

    def test_ready_task_still_requires_observed_structural_change(self):
        task = self.successful_task(structural=False)
        self.assertEqual(self.prepare(task)["state"], "needs_evidence")
        self.assertIn("structural_change", self.prepare(task)["missing"])
        different = self.successful_task(session="build", intent="diagnose_build")
        self.assertEqual(self.prepare(different), {"error": "unsupported_intent"})

    def test_excluded_and_failed_events_are_not_positive_evidence(self):
        task = self.successful_task()
        self.add(task["change_event"], "exclusion", {"reason": "wrong_path"})
        self.assertEqual(self.prepare(task)["state"], "needs_evidence")
        another = self.successful_task(session="different")
        self.add(another["change_event"], "tool_exit", {"exit_code": 1}, "tool_observation")
        self.assertEqual(self.prepare(another)["state"], "needs_evidence")

    def test_teaching_is_project_scoped_and_explicit_value_has_grounding(self):
        task = self.successful_task()
        old_packet = self.prepare(task)
        source = self.teach()
        packet = self.prepare(task)
        self.assertEqual(packet["state"], "ready")
        self.assertNotEqual(old_packet["request_id"], packet["request_id"])
        response = self.proposal(packet, task, [{"module": "mobile", "value": False, "source_ref": source}])
        rule = self.propose(task, response)["candidate"]["defaults"][0]
        self.assertEqual(rule, {"module": "mobile", "field": "default", "value": False,
                               "overridable": True, "source_ref": source, "reason": "explicit_user_teaching"})
        for module, value in (("web", False), ("mobile", True)):
            forged = self.proposal(packet, task, [{"module": module, "value": value, "source_ref": source}])
            self.assertEqual(self.propose(task, forged), {"error": "invalid_default_scope"})
        self.assertEqual(self.propose(task, self.proposal(old_packet, task)), {"error": "stale_request"})

    def test_conflicting_confirmed_defaults_become_unresolved(self):
        task = self.successful_task()
        first = self.teach(value=False, session="teaching-one")
        self.teach(value=True, session="teaching-two")
        packet = self.prepare(task)
        response = self.proposal(packet, task, [{"module": "mobile", "value": False, "source_ref": first}])
        draft = self.propose(task, response)["candidate"]
        self.assertEqual(draft["defaults"], [])
        self.assertEqual(draft["unresolved_defaults"], [{"module": "mobile", "reason": "conflicting_default"}])

    def test_learning_packet_rejects_stale_and_unauthorized_scope(self):
        task = self.successful_task()
        packet = self.prepare(task)
        outside = self.root / "outside"
        outside.mkdir()
        self.assertEqual(self.prepare(task, workspace=outside), {"error": "not_authorized"})
        self.assertEqual(self.propose(task, self.proposal(packet, task), now=NOW + timedelta(days=8))["error"], "stale_request")
        self.store.pause_project("demo")
        self.assertEqual(self.propose(task, self.proposal(packet, task)), {"error": "not_authorized"})
        self.store.resume_project("demo")
        self.assertEqual(self.propose(task, self.proposal(packet, task)), {"error": "stale_request"})

    def test_teaching_missing_fields_and_duplicate_are_safe(self):
        event = self.event()
        packet = self.teaching.prepare(project_id="demo", event_id=event, workspace=self.workspace)
        response = {"ticket": packet["ticket"], "module": "mobile"}
        self.assertEqual(self.teaching.submit(project_id="demo", event_id=event, workspace=self.workspace,
                                              response=response, now=NOW),
                         {"state": "needs_input", "fields": ["value", "explicit_wins"]})
        response |= {"value": False, "explicit_wins": True}
        first = self.teaching.submit(project_id="demo", event_id=event, workspace=self.workspace, response=response, now=NOW)
        second = self.teaching.submit(project_id="demo", event_id=event, workspace=self.workspace, response=response, now=NOW)
        self.assertEqual(second, {"state": "duplicate", "evidence_id": first["evidence_id"]})
        self.assertNotIn(b"PRIVATE_FIXTURE", self.store.database.path.read_bytes())
        self.assertEqual(self.teaching.prepare(project_id="demo", event_id=self.event(source="replay"), workspace=self.workspace),
                         {"error": "invalid_teaching_event"})

    def test_source_must_be_latest_passed_check(self):
        task = self.successful_task()
        next_check = self.event("PostToolUse")
        current = self.add(next_check, "check_result", {"outcome": "passed", "checks": 2, "independent": True}, "project_check")
        self.event("Stop")
        packet = self.prepare(task)
        self.assertEqual(packet["eligible_proof"]["check_refs"], [current])
        self.assertEqual(self.propose(task, self.proposal(packet, task)), {"error": "invalid_evidence"})

    def test_multiple_registry_mutations_are_not_a_single_addition(self):
        task = self.successful_task()
        change = self.event("PostToolUse")
        self.add(change, "structural_change", {"operation": "modify", "resource": "registry", "count": 1},
                 "tool_observation")
        check = self.event("PostToolUse")
        self.add(check, "check_result", {"outcome": "passed", "checks": 2, "independent": True}, "project_check")
        self.event("Stop")
        self.assertEqual(self.prepare(task)["missing"], ["structural_change"])

    def test_expired_exclusion_does_not_revive_a_failed_path(self):
        task = self.successful_task()
        self.add(task["change_event"], "exclusion", {"reason": "wrong_path"}, now=NOW - timedelta(days=8))
        self.evidence.prune_expired("demo", now=NOW)
        self.assertEqual(self.prepare(task)["missing"], ["structural_change"])

    def test_modified_evidence_content_cannot_keep_original_reference(self):
        task = self.successful_task()
        with self.store.database.transaction(write=True) as connection:
            connection.execute("UPDATE evidence SET sanitized_value = ? WHERE project_id = 'demo' AND evidence_id = ?",
                               (json.dumps({"operation": "add", "resource": "registry", "count": 1,
                                            "value_type": "boolean", "observed_value": True}), task["change"]))
        self.assertEqual(self.prepare(task), {"error": "invalid_evidence"})

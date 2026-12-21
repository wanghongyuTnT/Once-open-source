from datetime import timedelta
import json
from unittest.mock import patch

from m2_support import M2Fixture, NOW
from once.learning.extract import LearningService
from once.learning.teaching import TeachingService
from once.registry.capabilities import CapabilityRegistry
from once.registry.publication import PublicationService


class PublicationGateTest(M2Fixture):
    def setUp(self):
        super().setUp()
        self.registry = CapabilityRegistry(self.store)
        self.learning = LearningService(self.store)
        self.release = PublicationService(self.store)
        self.registry_path = self.workspace / "flags.json"
        self.registry_path.write_text(json.dumps({"layout": "flags-v1", "flags": {"home.tip": True}}))

    def teach(self, *, module="mobile", value=False):
        event = self.event(session="teaching")
        service = TeachingService(self.store)
        packet = service.prepare(project_id="demo", event_id=event, workspace=self.workspace)
        return service.submit(project_id="demo", event_id=event, workspace=self.workspace, now=NOW,
                              response={"ticket": packet["ticket"], "module": module,
                                        "value": value, "explicit_wins": True})["evidence_id"]

    def freeze(self, task, defaults=()):
        packet = self.learning.prepare(project_id="demo", task_id=task["task_id"], workspace=self.workspace, now=NOW)
        response = self.proposal(packet, task, defaults)
        result = self.registry.submit(project_id="demo", task_id=task["task_id"], workspace=self.workspace, response=response, now=NOW)
        self.assertEqual(result["state"], "draft")
        return result

    def args(self, draft):
        return {"project_id": "demo", "capability_id": "demo.add-flag", "version": draft["version"], "workspace": self.workspace}

    def validate(self, draft, **kwargs):
        return self.release.validate(**self.args(draft), now=NOW, **kwargs)

    def activate(self, draft, revision, **overrides):
        return self.release.activate(**(self.args(draft) | {"manifest_digest": draft["manifest_digest"],
                                       "expected_revision": revision, "now": NOW} | overrides))

    def preview(self, draft, key="mobile.share", **overrides):
        request = {"intent": "add_boolean_flag", "key": key}
        values = self.args(draft) | {"manifest_digest": draft["manifest_digest"], "request": request, "now": NOW}
        return self.release.preview(**(values | overrides))

    def taught_draft(self):
        task = self.successful_task()
        source = self.teach()
        return self.freeze(task, [{"module": "mobile", "value": False, "source_ref": source}])

    def test_draft_cannot_activate_or_preview(self):
        draft = self.freeze(self.successful_task())
        self.assertEqual(self.activate(draft, draft["revision"]), {"error": "not_validated"})
        self.assertEqual(self.preview(draft), {"error": "not_enabled"})

    def test_isolated_suite_and_explicit_publish_only_preview(self):
        draft = self.taught_draft()
        result = self.validate(draft)
        self.assertEqual(result["state"], "validated")
        self.assertEqual(result["failed"], 0)
        self.assertGreaterEqual(result["passed"], 15)
        self.assertTrue(any(case["category"] == "holdout" and case["outcome"] == "passed" for case in result["cases"]))
        self.assertTrue(any(case["category"] == "negative" and case["outcome"] == "passed" for case in result["cases"]))
        self.assertEqual(self.preview(draft), {"error": "not_enabled"})
        enabled = self.activate(draft, result["revision"])
        self.assertEqual(enabled["state"], "enabled")
        self.assertEqual(self.activate(draft, result["revision"])["state"], "enabled")
        before = self.registry_path.read_bytes()
        self.assertEqual(self.preview(draft)["add"], {"mobile.share": False})
        self.assertEqual(self.preview(draft, request={"intent": "add_boolean_flag", "key": "mobile.share", "default": True})["add"],
                         {"mobile.share": True})
        self.assertEqual(self.preview(draft, "web.share")["reason"], "missing_default")
        self.assertEqual(self.registry_path.read_bytes(), before)
        report = self.release.report(**self.args(draft))
        self.assertEqual(report["manifest_digest"], draft["manifest_digest"])
        self.assertEqual(report["cases"], result["cases"])

    def test_wrong_package_blocks_new_version_and_preserves_active(self):
        task = self.successful_task()
        first = self.freeze(task)
        validated = self.validate(first)
        self.activate(first, validated["revision"])
        bundle = self.root / "v1"
        self.registry.export(**self.args(first), output=bundle)
        source = self.teach()
        second = self.freeze(task, [{"module": "mobile", "value": False, "source_ref": source}])
        failed = self.validate(second, package=bundle)
        self.assertEqual(failed["state"], "rejected")
        self.assertTrue(any(case["case_id"] == "V01-package" and case["outcome"] == "failed" for case in failed["cases"]))
        self.assertEqual(self.activate(second, failed["revision"]), {"error": "not_validated"})
        index = self.registry.list_capabilities(project_id="demo", workspace=self.workspace)["capabilities"][0]
        self.assertEqual(index["active_version"], 1)
        self.assertEqual(self.preview(first, request={"intent": "add_boolean_flag", "key": "mobile.share", "default": True})["state"], "preview")
        retry = self.validate(second)
        self.assertEqual(retry["state"], "validated")
        self.assertEqual(self.activate(second, retry["revision"])["state"], "enabled")
        self.assertEqual(self.preview(first), {"error": "not_enabled"})

    def test_revision_digest_and_stale_snapshot_gate(self):
        task = self.successful_task()
        draft = self.freeze(task)
        validated = self.validate(draft)
        self.assertEqual(self.activate(draft, validated["revision"], manifest_digest="0" * 64), {"error": "version_mismatch"})
        source = self.teach()
        newer = self.freeze(task, [{"module": "mobile", "value": False, "source_ref": source}])
        self.assertEqual(self.activate(draft, validated["revision"]), {"error": "conflict"})
        self.assertEqual(self.validate(draft), {"error": "stale_candidate"})
        self.assertEqual(self.activate(newer, newer["revision"]), {"error": "not_validated"})

    def test_active_sources_expire_and_revocation_does_not_revive(self):
        draft = self.taught_draft()
        result = self.validate(draft)
        self.activate(draft, result["revision"])
        self.assertEqual(self.preview(draft, now=NOW + timedelta(days=8)), {"error": "stale_evidence"})
        self.assertEqual(self.preview(draft), {"error": "not_enabled"})
        self.store.revoke_project("demo")
        self.store.authorize_project("demo", self.workspace, mode="evidence")
        self.assertEqual(self.preview(draft), {"error": "not_enabled"})

    def test_pause_learning_keeps_the_approved_preview_and_revoke_stops_it(self):
        draft = self.taught_draft()
        result = self.validate(draft)
        self.activate(draft, result["revision"])
        self.store.pause_project("demo")
        self.assertEqual(self.preview(draft)["state"], "preview")
        self.assertEqual(self.validate(draft), {"error": "not_authorized"})
        self.store.revoke_project("demo")
        self.assertEqual(self.preview(draft), {"error": "not_authorized"})
        self.store.authorize_project("demo", self.workspace, mode="evidence")
        self.assertEqual(self.preview(draft), {"error": "not_enabled"})

    def test_new_conflicting_rule_pauses_active_version(self):
        draft = self.taught_draft()
        result = self.validate(draft)
        self.activate(draft, result["revision"])
        self.teach(value=True)
        self.assertEqual(self.preview(draft), {"error": "stale_evidence"})
        self.assertEqual(self.preview(draft), {"error": "not_enabled"})

    def test_read_only_scope_rejects_symlink_and_wrong_workspace(self):
        draft = self.taught_draft()
        result = self.validate(draft)
        self.activate(draft, result["revision"])
        outside = self.root / "outside"
        outside.mkdir()
        self.assertEqual(self.preview(draft, workspace=outside), {"error": "not_authorized"})
        target = outside / "private.json"
        target.write_text('{"layout":"flags-v1","flags":{}}')
        self.registry_path.unlink()
        self.registry_path.symlink_to(target)
        self.assertEqual(self.preview(draft), {"state": "no_match", "reason": "invalid_registry"})
        self.assertEqual(target.read_text(), '{"layout":"flags-v1","flags":{}}')

    def test_independent_replay_failure_cannot_enable(self):
        draft = self.taught_draft()
        with patch("once.verification.flags.preview_workflow", side_effect=RuntimeError("PRIVATE_FIXTURE")):
            report = self.validate(draft)
        self.assertEqual(report["state"], "rejected")
        self.assertGreater(report["failed"], 0)
        self.assertNotIn("PRIVATE_FIXTURE", json.dumps(report))
        self.assertEqual(self.activate(draft, report["revision"]), {"error": "not_validated"})

    def test_passing_report_without_required_case_cannot_activate(self):
        draft = self.taught_draft()
        report = self.validate(draft)
        with self.store.database.transaction(write=True) as connection:
            connection.execute("DELETE FROM validations WHERE validation_id = ? AND case_id = 'F01-source'", (report["validation_id"],))
        self.assertEqual(self.activate(draft, report["revision"]), {"error": "not_validated"})

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from once.assistance.service import AssistanceService
from once.adapters.codex.plugin import build_plugin
from once.store import EventStore


REPORT = {"title": "切换后未刷新", "expected": "新布局", "actual": "旧布局",
          "steps": ["打开页面", "切换分组"], "revision": "fixture-v1", "observed_group": "new"}


def checks(digest_char, *, target="failed", regression="passed", failure="assertion_mismatch", suite_char="a"):
    return {"source": "project_check", "suite_digest": suite_char * 64, "source_digest": digest_char * 64,
            "results": [{"id": "switch_updates_layout", "outcome": target, "failure": failure if target != "passed" else None},
                        {"id": "initial_layout", "outcome": regression, "failure": "assertion_mismatch" if regression == "failed" else None}]}


class AssistanceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.store = EventStore(self.root / "data")
        self.store.authorize_project("demo", self.workspace, mode="evidence")
        self.service = AssistanceService(self.store)
        self.scope = {"project_id": "demo", "workspace": self.workspace}

    def diagnose(self, events, *, prefix_complete=True):
        return self.service.diagnose_build(**self.scope, request={"events": events, "prefix_complete": prefix_complete})

    def build_events(self):
        return [{"id": "b1", "stage": "prepare", "result": "ok"},
                {"id": "b2", "stage": "compile", "result": "failed",
                 "message": "Missing generated source DemoConfig"},
                {"id": "b3", "stage": "package", "result": "skipped", "blocked_by": "compile",
                 "message": "PRIVATE_FIXTURE follow-up"}]

    def prepare(self, before=None, report=None):
        return self.service.prepare_bug(**self.scope, request={"report": deepcopy(REPORT if report is None else report),
                          "reproduction_id": "switch_updates_layout", "regression_ids": ["initial_layout"],
                          "before": before if before is not None else checks("b")})

    def review(self, packet, *, after=None, **overrides):
        diff = {"before_digest": "b" * 64, "after_digest": "c" * 64, "changed_count": 1, "reviewed": True}
        return self.service.review_bug(**self.scope, request={"plan": packet["plan"], "ticket": packet["ticket"],
                    "after": after if after is not None else checks("c", target="passed"), "diff": diff} | overrides)

    def test_build_selects_first_observed_failure_and_drops_raw_message(self):
        events = self.build_events() + [{"id": "b4", "stage": "test", "result": "failed", "message": "other failure"}]
        result = self.diagnose(events)
        self.assertEqual(result["state"], "identified")
        self.assertEqual(result["first_failure"], "b2")
        self.assertEqual(result["evidence"]["classification"], "missing_generated_source")
        self.assertEqual(result["unknown"], ["why_source_missing"])
        self.assertNotIn("DemoConfig", str(result))
        self.assertNotIn("PRIVATE_FIXTURE", str(result))

    def test_skipped_stage_is_not_failure_evidence_and_partial_prefix_is_explicit(self):
        events = self.build_events()
        missing = self.diagnose([events[0], events[2]])
        self.assertEqual(missing["state"], "needs_evidence")
        self.assertEqual(missing["missing_stages"], ["compile"])
        partial = self.diagnose(events[1:], prefix_complete=False)
        self.assertEqual(partial["state"], "observed")
        self.assertIn("earlier_failures", partial["unknown"])
        self.assertEqual(self.diagnose([events[0]])["state"], "no_failure_observed")

    def test_build_rejects_duplicate_ids_and_unauthorized_scope(self):
        event = self.build_events()[0]
        self.assertEqual(self.diagnose([event, event]), {"error": "invalid_build_input"})
        outside = self.root / "outside"
        outside.mkdir()
        result = self.service.diagnose_build(project_id="demo", workspace=outside, request={"PRIVATE_FIXTURE": True})
        self.assertEqual(result, {"error": "not_authorized"})

    def test_bug_missing_report_fields_only_asks_for_missing_information(self):
        report = deepcopy(REPORT)
        report.update(steps=[], revision=None)
        del report["observed_group"]
        result = self.service.triage_bug(**self.scope, request={"report": report})
        self.assertEqual(result, {"state": "needs_input", "ask_for": ["steps", "revision", "observed_group"]})
        self.assertEqual(self.prepare(report=report)["state"], "needs_input")
        self.assertEqual(self.service.triage_bug(**self.scope, request={"report": REPORT})["state"], "ready_to_reproduce")

    def test_only_assertion_reproduction_with_passing_baseline_can_form_plan(self):
        self.assertEqual(self.prepare(checks("b", target="passed"))["reason"], "not_reproduced")
        self.assertEqual(self.prepare(checks("b", target="error", failure="execution_error"))["reason"], "not_reproduced")
        self.assertEqual(self.prepare(checks("b", regression="failed"))["reason"], "baseline_regression_failed")
        packet = self.prepare()
        self.assertEqual(packet["state"], "reproduced")
        self.assertNotIn(REPORT["title"], str(packet))

    def test_same_suite_target_and_regressions_required_for_review(self):
        packet = self.prepare()
        result = self.review(packet)
        self.assertEqual(result["state"], "review_ready")
        self.assertTrue(all(result["checks"].values()))
        self.assertEqual(self.review(packet, after=checks("c", target="passed", suite_char="d"))["reason"], "test_suite_changed")
        self.assertEqual(self.review(packet, after=checks("c", target="passed", regression="failed"))["reason"], "test_failed")
        self.assertEqual(self.review(packet, after=checks("b", target="passed"))["reason"], "source_unchanged")
        self.assertEqual(self.review(packet, diff={"before_digest": "b" * 64, "after_digest": "c" * 64,
                                                "changed_count": 1, "reviewed": False})["reason"], "diff_unreviewed")

    def test_plan_binding_and_consent_changes_stop_review(self):
        packet = self.prepare()
        tampered = deepcopy(packet["plan"])
        tampered["regression_ids"] = []
        self.assertEqual(self.review(packet, plan=tampered), {"error": "stale_plan"})
        self.store.pause_project("demo")
        self.assertEqual(self.review(packet), {"error": "not_authorized"})
        self.store.resume_project("demo")
        self.assertEqual(self.review(packet), {"error": "stale_plan"})

    def test_plugin_registers_both_assistance_entrypoints(self):
        plugin = build_plugin(self.root / "plugin")
        build_skill = (plugin / "skills" / "once-diagnose-build" / "SKILL.md").read_text()
        bug_skill = (plugin / "skills" / "once-bug-review" / "SKILL.md").read_text()
        self.assertIn("diagnose-build", build_skill)
        self.assertIn("bug-prepare", bug_skill)
        self.assertIn("bug-review", bug_skill)

    def test_qualified_test_ids_and_versioned_revision(self):
        report = REPORT | {"revision": "release/1.2.3"}
        before = checks("b")
        before["results"][0]["id"] = "Demo.LayoutTest#switch_updates_layout"
        before["results"][1]["id"] = "tests/test_layout.py::test_initial_layout"
        result = self.service.prepare_bug(**self.scope, request={"report": report, "before": before,
                    "reproduction_id": before["results"][0]["id"], "regression_ids": [before["results"][1]["id"]]})
        self.assertEqual(result["state"], "reproduced")

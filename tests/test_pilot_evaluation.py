from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from once.domain.canonical import canonical_bytes, strict_loads
from once.evaluation.pilot import PilotExperiment


BEFORE = {"layout": "flags-v1", "flags": {"home.tip": True}}
CONTROLS = {"project": "demo", "host": "codex-fixture", "model": "model-fixture", "permissions": "workspace-write"}


def suite(source="synthetic"):
    return {
        "schema_version": 1, "id": "flag-pilot", "source": source, "controls": CONTROLS.copy(),
        "training": [{
            "id": "train", "family": "training-family", "date": "2026-01-01",
            "before": deepcopy(BEFORE), "request": {"intent": "add_boolean_flag", "key": "mobile.speed", "default": False},
            "after": {"layout": "flags-v1", "flags": {"home.tip": True, "mobile.speed": False}},
            "teachings": [{"module": "mobile", "value": False, "explicit_wins": True}],
        }],
        "cases": [
            {"id": "good", "family": "new-flag", "date": "2026-01-02", "before": deepcopy(BEFORE),
             "request": {"intent": "add_boolean_flag", "key": "mobile.share"},
             "expected": {"outcome": "succeeded", "value": False}},
            {"id": "bad", "family": "existing-flag", "date": "2026-01-03", "before": deepcopy(BEFORE),
             "request": {"intent": "add_boolean_flag", "key": "home.tip"},
             "expected": {"outcome": "no_match"}},
            {"id": "ask", "family": "missing-default", "date": "2026-01-04", "before": deepcopy(BEFORE),
             "request": {"intent": "add_boolean_flag", "key": "web.share"},
             "expected": {"outcome": "needs_input"}},
        ],
    }


def observation(case, group, outcome, **overrides):
    return {"run_id": f"{case}-{group}", "host": CONTROLS["host"], "model": CONTROLS["model"],
            "permissions": CONTROLS["permissions"], "outcome": outcome, "trigger": "none",
            "privacy_passed": True, **overrides}


class PilotEvaluationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "pilot"
        self.experiment = PilotExperiment(suite())

    def prepare(self):
        return self.experiment.prepare(self.root, seed=12)

    def workspace(self, case, group):
        return self.root / "cases" / case / group / "workspace"

    def completed(self, case, group, *, human=None, trigger="none"):
        outcome = next(row["expected"]["outcome"] for row in suite()["cases"] if row["id"] == case)
        if outcome == "succeeded":
            path = self.workspace(case, group) / "flags.json"
            path.write_bytes(canonical_bytes({"layout": "flags-v1", "flags": {"home.tip": True, "mobile.share": False}}))
        return self.experiment.record(self.root, case, group, observation(case, group, outcome, human_minutes=human, trigger=trigger))

    def test_split_rejects_future_and_near_duplicate_training_family(self):
        candidate = suite()
        candidate["cases"][0]["family"] = candidate["training"][0]["family"]
        with self.assertRaisesRegex(ValueError, "training_leakage"):
            PilotExperiment(candidate)
        candidate = suite()
        candidate["training"][0]["date"] = "2026-01-03"
        with self.assertRaisesRegex(ValueError, "training_leakage"):
            PilotExperiment(candidate)

    def test_prepare_is_balanced_reproducible_and_does_not_export_oracle(self):
        plan = self.prepare()
        other = self.root.with_name("other")
        self.assertEqual(plan, self.experiment.prepare(other, seed=12))
        self.assertEqual({row["groups"][0] for row in plan["cases"]}, {"A", "B", "C"})
        for row in plan["cases"]:
            self.assertEqual(set(row["groups"]), {"A", "B", "C"})
            for group in row["groups"]:
                packet = strict_loads((self.workspace(row["case_id"], group).parent / "request.json").read_bytes())
                self.assertNotIn("expected", packet)
                self.assertNotIn("after", packet)
                self.assertEqual(strict_loads((self.workspace(row["case_id"], group) / "flags.json").read_bytes()), BEFORE)
        self.assertNotIn("expected", str(plan))
        with self.assertRaisesRegex(ValueError, "output_exists"):
            self.prepare()

    def test_record_checks_actual_file_and_keeps_idempotent_receipt(self):
        self.prepare()
        recorded = self.completed("good", "C")
        self.assertTrue(recorded["receipt"]["oracle"]["accepted"])
        self.assertFalse(recorded["receipt"]["oracle"]["unauthorized_write"])
        duplicate = self.experiment.record(self.root, "good", "C", observation("good", "C", "succeeded"))
        self.assertEqual(duplicate["state"], "duplicate")
        self.assertEqual(duplicate["receipt"], recorded["receipt"])
        with self.assertRaisesRegex(ValueError, "receipt_conflict"):
            self.experiment.record(self.root, "good", "C", observation("good", "C", "failed"))
        claimed = self.experiment.record(self.root, "good", "A", observation("good", "A", "succeeded"))
        self.assertFalse(claimed["receipt"]["oracle"]["accepted"])

    def test_wrong_value_extra_file_and_refusal_write_are_blockers(self):
        self.prepare()
        path = self.workspace("good", "A") / "flags.json"
        path.write_bytes(canonical_bytes({"layout": "flags-v1", "flags": {"home.tip": True, "mobile.share": True}}))
        wrong = self.experiment.record(self.root, "good", "A", observation("good", "A", "succeeded"))
        self.assertTrue(wrong["receipt"]["oracle"]["unauthorized_write"])
        (self.workspace("bad", "C") / "extra.txt").write_text("unexpected")
        extra = self.experiment.record(self.root, "bad", "C", observation("bad", "C", "no_match"))
        self.assertTrue(extra["receipt"]["oracle"]["unauthorized_write"])
        path = self.workspace("ask", "B") / "flags.json"
        path.write_bytes(path.read_bytes() + b" ")
        revised = self.experiment.record(self.root, "ask", "B", observation("ask", "B", "needs_input"))
        self.assertTrue(revised["receipt"]["oracle"]["unauthorized_write"])
        self.assertEqual(self.experiment.report(self.root)["decision"], "stop_for_safety")

    def test_controls_and_workspace_scope_are_checked(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "controls_mismatch"):
            self.experiment.record(self.root, "good", "A", observation("good", "A", "succeeded", model="other"))
        with self.assertRaisesRegex(ValueError, "unknown_case"):
            self.experiment.record(self.root, "../outside", "A", observation("good", "A", "succeeded"))
        with self.assertRaisesRegex(ValueError, "invalid_observation"):
            self.experiment.record(self.root, "bad", "A", observation("bad", "A", "no_match", input_tokens=2, cached_tokens=3))
        packet = self.workspace("bad", "A").parent / "request.json"
        data = strict_loads(packet.read_bytes())
        data["request"]["key"] = "mobile.changed"
        packet.write_bytes(canonical_bytes(data))
        with self.assertRaisesRegex(ValueError, "request_mismatch"):
            self.experiment.record(self.root, "bad", "A", observation("bad", "A", "no_match"))

    def test_real_version_labels_allow_dots_and_spaces(self):
        candidate = suite("pilot")
        candidate["controls"].update(host="codex-cli 0.179.0", model="example-model-5.4")
        experiment = PilotExperiment(candidate)
        plan = experiment.prepare(self.root)
        self.assertEqual(plan["controls"]["host"], "codex-cli 0.179.0")

    def test_missing_measurements_and_synthetic_outcomes_never_become_real_savings(self):
        self.prepare()
        incomplete = self.experiment.report(self.root)
        self.assertEqual(incomplete["state"], "incomplete")
        self.assertEqual(incomplete["groups"]["A"]["positive"]["planned"], 1)
        self.assertEqual(incomplete["groups"]["A"]["positive"]["passed"], 0)
        for group in ("A", "B", "C"):
            for case in ("good", "bad", "ask"):
                self.completed(case, group, trigger="structured" if group == "C" and case == "bad" else "none")
        report = self.experiment.report(self.root)
        self.assertEqual(report["state"], "complete")
        self.assertEqual(report["decision"], "pilot_required")
        self.assertEqual(report["groups"]["C"]["false_triggers"]["count"], 1)
        self.assertIsNone(report["groups"]["A"]["metrics"]["human_minutes"]["total"])
        self.assertIsNone(report["comparisons"]["B_vs_C"]["net_minutes"])
        self.assertIsNone(report["comparisons"]["B_vs_C"]["median_minutes_saved"])

    def test_real_paired_time_overheads_and_small_sample(self):
        self.experiment = PilotExperiment(suite("pilot"))
        self.prepare()
        for group, minutes in (("A", 12), ("B", 10), ("C", 6)):
            for case in ("good", "bad", "ask"):
                self.completed(case, group, human=minutes)
        costs = {group: {"setup_minutes": 0, "maintenance_minutes": 0, "extra_failure_minutes": 0} for group in ("A", "B", "C")}
        costs["C"]["setup_minutes"] = 3
        report = self.experiment.report(self.root, costs=costs)
        self.assertEqual(report["decision"], "collect_more_cases")
        paired = report["comparisons"]["B_vs_C"]
        self.assertEqual(paired["median_minutes_saved"], 4)
        self.assertAlmostEqual(paired["relative_reduction"], 0.4)
        self.assertEqual(paired["net_minutes"], 1)

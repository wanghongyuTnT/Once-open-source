from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from once.evaluation.workflow_pilot import prepare, report
from once.evaluation.workflow_receipts import WorkflowReceipts
from tools.probe_workflows import _run_pilot_turn


class WorkflowPilotTest(unittest.TestCase):
    def test_related_holdouts_do_not_inflate_independent_sample_counts(self):
        samples = self.samples | {
            "holdout": [
                {"id": "positive-a", "family": "shared", "date": "2026-01-04", "expected": "match"},
                {"id": "positive-b", "family": "shared", "date": "2026-01-04", "expected": "match"},
                {"id": "positive-c", "family": "mixed", "date": "2026-01-04", "expected": "match"},
                {"id": "negative-a", "family": "mixed", "date": "2026-01-04", "expected": "silent"},
            ]
        }
        plan = prepare(samples, repetitions=2)
        result = report(plan["suite"], [], plan=plan, samples=samples)
        self.assertEqual(result["unique_holdouts"], {"match": 3, "silent": 1})
        self.assertEqual(result["independent_holdout_families"], {"match": 1, "silent": 0})

    def test_report_preserves_release_cohort_binding_and_rejects_control_contamination(self):
        samples = self.samples | {
            "arms": ["baseline", "skill", "once"], "once_version": "0.23.8",
            "controls": self.three_arm_controls(),
        }
        plan = prepare(samples)
        run = next(row for row in plan["runs"] if row["arm"] == "baseline")
        observation = {"suggestion": "relevant", "task_passed": True, "wall_seconds": 1,
                       "human_minutes": None, "cost": None, "acceptance_ref": "fixture-check",
                       "once_events": 1, "skill_invoked": False}
        with TemporaryDirectory() as directory:
            ledger = WorkflowReceipts(plan, samples, Path(directory) / "receipts")
            with self.assertRaisesRegex(ValueError, "control_contamination"):
                ledger.record(run["run_id"], observation)
            observation["once_events"] = 0
            observation["suggestion"] = "none"
            self.assertEqual(ledger.record(run["run_id"], observation)["state"], "recorded")
            result = ledger.report()
            self.assertNotIn("authorization_ref", result)
            self.assertEqual(len(result["cohort_digest"]), 64)
            self.assertEqual(result["control_evidence"]["checked"], 1)
            self.assertEqual(result["control_evidence"]["missing"], len(plan["runs"]) - 1)

    def test_three_arm_plan_retains_legacy_pair_and_measures_skill_and_precision(self):
        samples = self.samples | {
            "arms": ["baseline", "skill", "once"],
            "once_version": "0.23.1",
            "controls": self.three_arm_controls(),
            "holdout": self.samples["holdout"] + [
                {"id": "negative", "family": "negative-family", "date": "2026-01-03", "expected": "silent"},
            ],
        }
        plan = prepare(samples, repetitions=2)
        self.assertEqual(len(plan["runs"]), 24)
        self.assertNotEqual(plan["runs"][0]["run_id"], prepare(samples | {"once_version": "1.0.0-rc.1"},
                         repetitions=2)["runs"][0]["run_id"])
        self.assertNotEqual([run["arm"] for run in plan["runs"][:3]],
                            [run["arm"] for run in plan["runs"][3:6]])
        with TemporaryDirectory() as temporary:
            ledger = WorkflowReceipts(plan, samples, Path(temporary) / "receipts")
            self.assertEqual(ledger.report()["unique_holdouts"], {"match": 1, "silent": 1})
            for run in plan["runs"]:
                if run["controls"]["host"] != "codex":
                    continue
                arm = run["arm"]
                positive = run["case_id"] == "positive"
                observation = {
                    "suggestion": "relevant" if arm == "once" and positive else "irrelevant" if arm == "once" else "none",
                    "task_passed": True,
                    "wall_seconds": 12,
                    "human_minutes": {"baseline": 10, "skill": 9, "once": 7}[arm],
                    "cost": 1,
                    "interventions": 1,
                    "acceptance_ref": "fixture-check",
                }
                self.assertEqual(ledger.record(run["run_id"], observation)["state"], "recorded")
            costs = {
                group: {"setup_minutes": 0, "maintenance_minutes": 0, "extra_failure_minutes": 0}
                for group in ("A", "B", "C")
            }
            costs["C"]["setup_minutes"] = 5
            self.assertIsNone(ledger.report()["hosts"]["codex"]["skill_pairs"]["human_time"]["net_minutes_saved"])
            result = ledger.report(costs={"codex": costs})
            self.assertEqual(result["once_version"], "0.23.1")
            host = result["hosts"]["codex"]
            self.assertEqual(host["arms"]["once"]["precision"]["rate"], 0.5)
            self.assertEqual(host["arms"]["once"]["interventions"]["total"], 4)
            self.assertEqual(host["arms"]["once"]["cost_per_passed_task"], 1)
            self.assertEqual(host["pairs"]["human_minutes"]["median_saved"], 3)
            self.assertEqual(host["skill_pairs"]["human_minutes"]["median_saved"], 2)
            self.assertEqual(host["pairs"]["human_time"]["relative_reduction"], 0.3)
            self.assertEqual(host["pairs"]["wall_time"], {"paired_successes": 2, "relative_increase": 0})
            self.assertEqual(host["skill_pairs"]["human_time"]["net_minutes_saved"], 3)
            self.assertIsNone(result["hosts"]["claude-code"]["arms"]["once"]["precision"]["rate"])

    def test_three_arm_receipt_requires_reference_for_completed_acceptance(self):
        samples = self.samples | {"arms": ["baseline", "skill", "once"], "once_version": "0.23.1",
                                  "controls": self.three_arm_controls()}
        plan = prepare(samples)
        run = plan["runs"][0]
        record = {
            "suggestion": None, "task_passed": True, "wall_seconds": None, "human_minutes": None, "cost": None,
        }
        with TemporaryDirectory() as temporary:
            ledger = WorkflowReceipts(plan, samples, Path(temporary) / "receipts")
            with self.assertRaisesRegex(ValueError, "acceptance_reference_required"):
                ledger.record(run["run_id"], record)
            failed = record | {"task_passed": False, "execution": "host_error"}
            self.assertEqual(ledger.record(run["run_id"], failed)["state"], "recorded")
            arm = ledger.report()["hosts"][run["controls"]["host"]]["arms"][run["arm"]]
            self.assertEqual(arm["task_pass"]["rate"], 0)
            self.assertIsNone(arm["precision"]["rate"])

    def test_synthetic_plan_preserves_source_and_rejects_pilot_authorization(self):
        samples = self.samples | {"source": "synthetic", "authorization_ref": None}
        plan = prepare(samples)
        self.assertEqual(report(plan["suite"], [], plan=plan, samples=samples)["source"], "synthetic")
        with self.assertRaisesRegex(ValueError, "invalid_samples"):
            prepare(samples | {"authorization_ref": "approval-01"})

    def test_planned_receipt_is_bound_to_case_arm_and_control(self):
        samples = self.samples
        plan = prepare(samples, repetitions=2)
        self.assertEqual(prepare(samples, repetitions=2), plan)
        self.assertEqual(len(plan["runs"]), 8)
        run = plan["runs"][0]
        row = {name: run[name] for name in ("case_id", "attempt", "arm", "controls", "run_id")}
        row |= {"suggestion": "none", "task_passed": True, "wall_seconds": 1, "human_minutes": None, "cost": None}
        result = report(plan["suite"], [row], plan=plan, samples=samples)
        self.assertEqual(result["recorded"], 1)
        self.assertEqual(result["missing_run_ids"], [item["run_id"] for item in plan["runs"][1:]])
        self.assertEqual(report(plan["suite"], [row, deepcopy(row)], plan=plan, samples=samples)["recorded"], 1)
        with self.assertRaisesRegex(ValueError, "plan_required"):
            report(plan["suite"], [row])
        with self.assertRaisesRegex(ValueError, "assignment_mismatch"):
            report(plan["suite"], [row | {"arm": "once" if row["arm"] == "baseline" else "baseline"}],
                   plan=plan, samples=samples)
        with self.assertRaisesRegex(ValueError, "plan_mismatch"):
            report(plan["suite"], [row], plan=plan | {"runs": plan["runs"][1:]}, samples=samples)
        for change in ({"family": "old"}, {"date": "2026-01-01"}):
            bad = samples | {"holdout": [samples["holdout"][0] | change]}
            with self.assertRaisesRegex(ValueError, "training_leakage"):
                prepare(bad)
    def test_local_receipts_are_idempotent_and_bound_to_their_plan(self):
        samples = self.samples
        plan = prepare(samples, repetitions=2)
        run = plan["runs"][0]
        observation = {"suggestion": "none", "task_passed": True, "wall_seconds": 1,
                       "human_minutes": None, "cost": None}
        result = report(plan["suite"], [run | observation], plan=plan, samples=samples)
        with TemporaryDirectory() as temporary:
            directory = Path(temporary) / "receipts"
            ledger = WorkflowReceipts(plan, samples, directory)
            self.assertEqual(ledger.report()["recorded"], 0)
            self.assertFalse(directory.exists())
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: ledger.record(run["run_id"], observation)["state"], range(4)))
            self.assertCountEqual(results, ["recorded", "duplicate", "duplicate", "duplicate"])
            with self.assertRaisesRegex(ValueError, "receipt_conflict"):
                ledger.record(run["run_id"], observation | {"task_passed": False})
            with self.assertRaisesRegex(ValueError, "invalid_observation"):
                ledger.record(run["run_id"], observation | {"controls": run["controls"]})
            with self.assertRaisesRegex(ValueError, "unknown_run"):
                ledger.record("../outside", observation)
            self.assertEqual(ledger.report(), result)
            other_plan = prepare(samples | {"authorization_ref": "approved-02"}, repetitions=2)
            with self.assertRaisesRegex(ValueError, "ledger_plan_mismatch"):
                WorkflowReceipts(other_plan, samples | {"authorization_ref": "approved-02"}, directory).report()
            receipt = directory / f"{run['run_id']}.json"
            receipt.write_text("{}")
            with self.assertRaisesRegex(ValueError, "invalid_receipt"):
                ledger.report()

    def setUp(self):
        self.samples = {"schema_version": 1, "authorization_ref": "approved-01",
                   "training": [{"id": "learn", "family": "old", "date": "2026-01-01"}],
                   "holdout": [{"id": "positive", "family": "new", "date": "2026-01-02", "expected": "match"}],
                   "controls": {host: {"host_version": "1.0", "model": "model", "permissions": "isolated"}
                                for host in ("codex", "claude-code")}}
        self.suite = {
            "schema_version": 1, "source": "synthetic", "authorization_ref": None,
            "cases": [{"id": "positive", "expected": "match"}, {"id": "negative", "expected": "silent"}],
        }
        self.controls = {"host": "codex", "host_version": "0.179.0", "model": "fixture", "permissions": "isolated"}
        self.row = {"case_id": "positive", "arm": "once", "controls": self.controls,
                    "suggestion": "relevant", "task_passed": True, "wall_seconds": 10,
                    "human_minutes": 2, "cost": None}

    def three_arm_controls(self):
        return {host: control | {"skill_ref": "fixture-skill-v1"} for host, control in self.samples["controls"].items()}

    def test_missing_rows_and_unknown_cost_do_not_count_as_zero(self):
        result = report(self.suite, [self.row])
        self.assertEqual(result["state"], "incomplete")
        once = result["hosts"]["codex"]["arms"]["once"]
        self.assertEqual(once["recall"]["correct"], 1)
        self.assertIsNone(once["false_suggestion"]["rate"])
        self.assertIsNone(once["cost"]["total"])
        self.assertIsNone(once["task_pass"]["rate"])

    def test_pair_controls_and_duplicate_receipts(self):
        baseline = self.row | {"arm": "baseline", "suggestion": "none", "wall_seconds": 14}
        result = report(self.suite, [self.row, baseline, deepcopy(self.row)])
        self.assertEqual(result["hosts"]["codex"]["pairs"]["wall_seconds"]["median_saved"], 4)
        with self.assertRaisesRegex(ValueError, "receipt_conflict"):
            report(self.suite, [self.row, self.row | {"task_passed": False}])
        with self.assertRaisesRegex(ValueError, "controls_mismatch"):
            report(self.suite, [self.row, baseline | {"controls": self.controls | {"model": "other"}}])

    def test_real_suite_requires_explicit_authorization_reference(self):
        with self.assertRaisesRegex(ValueError, "authorization_required"):
            report(self.suite | {"source": "pilot"}, [])
        result = report(self.suite | {"source": "pilot", "authorization_ref": "approved-sample-01"}, [])
        self.assertEqual(result["state"], "incomplete")

    def test_wrong_suggestions_and_false_triggers_are_distinct(self):
        wrong = self.row | {"suggestion": "irrelevant"}
        false_trigger = self.row | {"case_id": "negative"}
        result = report(self.suite, [wrong, false_trigger])
        arm = result["hosts"]["codex"]["arms"]["once"]
        self.assertEqual(arm["recall"]["rate"], 0)
        self.assertEqual(arm["false_suggestion"]["rate"], 1)
        self.assertEqual(arm["irrelevant_suggestions"], 1)

    def test_repetitions_pair_within_attempt_and_keep_timeouts_in_denominator(self):
        suite = self.suite | {"repetitions": 2}
        baseline = self.row | {"arm": "baseline", "attempt": 1, "wall_seconds": 20}
        success = self.row | {"attempt": 1}
        timeout = self.row | {"attempt": 2, "execution": "timeout", "suggestion": None, "task_passed": False}
        result = report(suite, [baseline, success, timeout])
        host = result["hosts"]["codex"]
        self.assertEqual(result["planned"], 16)
        self.assertEqual(host["arms"]["once"]["execution"]["timeout"], 1)
        self.assertEqual(host["pairs"]["wall_seconds"], {"known": 1, "planned": 2, "median_saved": 10})
        with self.assertRaisesRegex(ValueError, "invalid_receipt"):
            report(suite, [timeout | {"task_passed": True}])
        with self.assertRaisesRegex(ValueError, "invalid_receipt"):
            report(suite, [success | {"attempt": 3}])

    def test_runner_preserves_observed_suggestion_and_clears_previous_turn(self):
        model = SimpleNamespace(workflow_packet={"stale": True})

        def timeout(**kwargs):
            raise TimeoutExpired("fixture", 1)

        def host_error(**kwargs):
            model.workflow_packet = {"workflows": [{"workflow_id": "observed"}]}
            raise RuntimeError("private diagnostic")

        execution, elapsed, packet = _run_pilot_turn(timeout, model, "example", None)
        self.assertEqual((execution, packet), ("timeout", None))
        self.assertGreaterEqual(elapsed, 0)
        execution, _, packet = _run_pilot_turn(host_error, model, "example", None)
        self.assertEqual(execution, "host_error")
        self.assertEqual(packet["workflows"][0]["workflow_id"], "observed")

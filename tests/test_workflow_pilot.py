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

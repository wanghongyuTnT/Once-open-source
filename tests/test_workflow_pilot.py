from copy import deepcopy
import unittest

from once.evaluation.workflow_pilot import report


class WorkflowPilotTest(unittest.TestCase):
    def setUp(self):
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

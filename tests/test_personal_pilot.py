from datetime import date, timedelta
import unittest

from once.evaluation.personal_pilot import summarize
from once.evaluation.workflow_pilot import prepare, report


def cohort():
    hosts = ("codex", "claude-code")
    users = [{"id": f"person-{n}", "started_on": "2026-01-01", "observed_through": "2026-01-14", "week2_eligible": True,
              "continued": n < 4} for n in range(5)]
    return {
        "schema_version": 1, "source": "pilot", "once_version": "0.23.8", "as_of": "2026-01-14",
        "authorization_ref": "cohort-approval", "supported": [{"host": host, "platform": "macos"} for host in hosts],
        "participants": users,
        "installs": [{"id": f"install-{i}-{host}", "participant": person["id"], "host": host, "platform": "macos",
                      "passed": True, "assisted": False, "active_minutes": 3, "wall_minutes": 5,
                      "acceptance_ref": f"install-proof-{i}-{host}"}
                     for i, person in enumerate(users) for host in hosts],
        "tasks": [{"id": f"task-{n}", "participant": users[n % 5]["id"], "host": hosts[n % 2],
                   "date": (date(2026, 1, 1) + timedelta(days=7 if n % 5 < 4 else 6)).isoformat(),
                   "acceptance_ref": f"task-proof-{n}"} for n in range(100)],
        "open_release_blockers": 0,
        "learning": [{"id": f"learning-{host}-{n}", "participant": users[n]["id"], "host": host,
                      "date": "2026-01-02", "natural": True, "learned": True,
                      "acceptance_ref": f"learning-check-{n}"} for n in range(3) for host in hosts],
    }


class PersonalPilotTest(unittest.TestCase):
    def test_workflow_report_requires_matching_cohort_and_complete_control_evidence(self):
        sample = cohort()
        controls = {host: {"host_version": "0.180.0", "model": "fixture", "permissions": "isolated",
                           "skill_ref": "revision-1"} for host in ("codex", "claude-code")}
        samples = {name: sample[name] for name in ("source", "once_version", "authorization_ref")}
        samples.update(schema_version=1, arms=["baseline", "skill", "once"], controls=controls,
                       training=[{"id": "training-1", "family": "train", "date": "2026-01-01"}],
                       holdout=[{"id": f"holdout-{n}", "family": f"family-{n}", "date": "2026-01-02",
                                 "expected": "match" if n < 30 else "silent",
                                 "scenario": ("feature", "build", "bugfix")[n % 3],
                                 "language": ("zh", "en")[n % 2], "near_miss": n >= 30} for n in range(60)])
        plan = prepare(samples)
        costs = {host: {arm: {"setup_minutes": 0, "maintenance_minutes": 0, "extra_failure_minutes": 0}
                        for arm in ("A", "B", "C")} for host in controls}
        receipts = [run | {"suggestion": "relevant" if run["arm"] == "once" and int(run["case_id"].split("-")[1]) < 30 else "none",
                           "task_passed": True, "wall_seconds": 10, "human_minutes": 3 if run["arm"] == "once" else 5,
                           "cost": 1, "once_events": 3 if run["arm"] == "once" else 0, "skill_invoked": run["arm"] == "skill",
                           "acceptance_ref": "fixture-check"} for run in plan["runs"]]
        def readiness(rows):
            workflow = report(plan["suite"], rows, plan=plan, samples=samples, costs=costs)
            return summarize(sample, workflow=workflow)["workflow"]

        complete = readiness(receipts)
        self.assertEqual(complete["hosts"]["codex"]["recall"]["state"], "meets_measured_targets")
        self.assertTrue(complete["coverage_known"])
        self.assertEqual(complete["hosts"]["claude-code"]["benefit"]["state"], "meets_measured_targets")
        next(row for row in sample["learning"] if row["host"] == "codex")["learned"] = False
        self.assertEqual(readiness(receipts)["hosts"]["codex"]["recall"]["state"], "below_measured_targets")
        for receipt in receipts:
            if receipt["arm"] == "once":
                receipt["cost"] = 2
        self.assertEqual(readiness(receipts)["hosts"]["codex"]["benefit"]["state"], "needs_cost_review")
        receipts[0].pop("once_events")
        self.assertEqual(readiness(receipts)["hosts"]["codex"]["recall"]["state"], "pending")
        with self.assertRaisesRegex(ValueError, "workflow_report_cohort_mismatch"):
            summarize(sample | {"once_version": "0.24.0"}, workflow=report(plan["suite"], [], plan=plan, samples=samples))

    def test_cohort_counts_independence_install_time_and_observed_users(self):
        report = summarize(cohort())
        self.assertEqual(report["onboarding"]["observed"], 10)
        self.assertEqual(report["onboarding"]["p90_active_minutes"], 3)
        self.assertEqual(report["onboarding"]["state"], "meets_measured_targets")
        self.assertEqual(report["adoption"]["unique_tasks"], 100)
        self.assertEqual(report["adoption"]["day14_participants"], 5)
        self.assertEqual(report["adoption"]["week2_retention"], 0.8)
        self.assertEqual(report["adoption"]["state"], "meets_measured_targets")

    def test_insufficient_or_synthetic_evidence_never_meets_threshold(self):
        sample = cohort()
        for participant in sample["participants"]:
            participant["observed_through"] = "2026-01-13"
        sample["installs"][0]["active_minutes"] = None
        result = summarize(sample)
        self.assertEqual(result["adoption"]["state"], "pending")
        self.assertEqual(result["onboarding"]["state"], "pending")
        result = summarize(cohort() | {"source": "synthetic", "authorization_ref": None})
        self.assertEqual(result["adoption"]["state"], "synthetic")
        self.assertEqual(result["onboarding"]["state"], "synthetic")

    def test_duplicate_task_independent_install_and_impossible_observation_are_rejected(self):
        for change in (
            lambda data: data["tasks"].append(data["tasks"][0] | {"participant": "person-1"}),
            lambda data: data["installs"].append(data["installs"][0] | {"id": "new-install"}),
            lambda data: data["tasks"][0].update(date="2026-01-15"),
            lambda data: data["installs"][0].update(active_minutes=8, wall_minutes=1),
        ):
            sample = cohort()
            change(sample)
            with self.assertRaises(ValueError):
                summarize(sample)

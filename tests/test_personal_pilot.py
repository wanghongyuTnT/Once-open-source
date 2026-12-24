from copy import deepcopy
from datetime import date, timedelta
import unittest

from once.evaluation.personal_pilot import summarize
from once.evaluation.release_evidence import PRIVACY_CHECKS, RELIABILITY_CHECKS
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
    def test_release_evidence_tracks_missing_native_coverage_and_observed_failures(self):
        sample = cohort()
        sample["supported"].append({"host": "codex", "platform": "linux"})
        measurement = {
            "host": "codex", "platform": "macos", "host_version": "0.180.0",
            "source": "native", "hook_calls": 102, "p95_ms": 200, "host_blocks": 0,
            "checks": {}, "evidence_ref": "native-codex-macos",
        }
        evidence = {
            "schema_version": 1, "once_version": sample["once_version"],
            "authorization_ref": sample["authorization_ref"],
            "privacy": {"checks": {"project_isolation": False}, "checks_ref": "isolation-check",
                        "incidents": None, "observation_ref": None},
            "reliability": [
                measurement,
                measurement | {"host": "claude-code", "source": "synthetic", "evidence_ref": "generated-claude"},
            ],
        }
        release = summarize(sample, release_evidence=evidence)["release"]
        self.assertEqual(release["state"], "blocked")
        self.assertEqual(release["gates"]["G4"], "below_measured_targets")
        self.assertEqual(release["gates"]["G5"], "pending")
        self.assertEqual(release["gates"]["G2"], "pending")
        self.assertEqual(release["reliability"]["missing_native"], [
            {"host": "claude-code", "platform": "macos"}, {"host": "codex", "platform": "linux"},
        ])
        evidence["privacy"]["checks"]["project_isolation"] = True
        measurement["p95_ms"] = 200.01
        release = summarize(sample, release_evidence=evidence)["release"]
        self.assertEqual(release["gates"]["G4"], "pending")
        self.assertEqual(release["gates"]["G5"], "below_measured_targets")

        for field, value in (("once_version", "1.0.0-rc.1"), ("authorization_ref", "other-cohort")):
            with self.assertRaisesRegex(ValueError, "release_evidence_cohort_mismatch"):
                summarize(sample, release_evidence=evidence | {field: value})
        for change in (
            lambda data: data["privacy"]["checks"].update(project_isolation=1),
            lambda data: data["reliability"].append(measurement),
            lambda data: data["reliability"][0].update(p95_ms=float("nan")),
        ):
            invalid = deepcopy(evidence)
            change(invalid)
            with self.assertRaises(ValueError):
                summarize(sample, release_evidence=invalid)

    def test_release_evidence_requires_native_samples_and_actual_incident_observation(self):
        sample = cohort()
        evidence = {
            "schema_version": 1, "once_version": sample["once_version"],
            "authorization_ref": sample["authorization_ref"],
            "privacy": {"checks": dict.fromkeys(PRIVACY_CHECKS, True), "checks_ref": "privacy-matrix",
                        "incidents": 0, "observation_ref": "observed-incidents"},
            "reliability": [
                {"host": identity["host"], "platform": identity["platform"], "host_version": "0.180.0",
                 "source": "native", "hook_calls": 100, "p95_ms": 200, "host_blocks": 0,
                 "checks": dict.fromkeys(RELIABILITY_CHECKS, True), "evidence_ref": identity["host"] + "-matrix"}
                for identity in sample["supported"]
            ],
        }
        release = summarize(sample, release_evidence=evidence)["release"]
        self.assertEqual(release["gates"]["G4"], "meets_measured_targets")
        self.assertEqual(release["gates"]["G5"], "meets_measured_targets")
        self.assertEqual(release["state"], "blocked")
        evidence["reliability"][0]["hook_calls"] = 99
        self.assertEqual(summarize(sample, release_evidence=evidence)["release"]["gates"]["G5"], "pending")
        evidence["reliability"][0]["host_blocks"] = 1
        self.assertEqual(summarize(sample, release_evidence=evidence)["release"]["gates"]["G5"], "below_measured_targets")
        evidence["privacy"].update(incidents=1)
        self.assertEqual(summarize(sample, release_evidence=evidence)["release"]["gates"]["G4"], "below_measured_targets")
        sample.update(source="synthetic", authorization_ref=None)
        evidence["authorization_ref"] = None
        release = summarize(sample, release_evidence=evidence)["release"]
        self.assertEqual(release["gates"]["G4"], "synthetic")
        self.assertEqual(release["gates"]["G5"], "synthetic")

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
        evidence = {
            "schema_version": 1, "once_version": sample["once_version"], "authorization_ref": sample["authorization_ref"],
            "privacy": {"checks": dict.fromkeys(PRIVACY_CHECKS, True), "checks_ref": "privacy-matrix",
                        "incidents": 0, "observation_ref": "incident-log"},
            "reliability": [
                identity | {"host_version": version, "source": "native", "hook_calls": 102, "p95_ms": 120, "host_blocks": 0,
                            "checks": dict.fromkeys(RELIABILITY_CHECKS, True), "evidence_ref": identity["host"] + "-matrix"}
                for identity, version in zip(sample["supported"], ("codex-cli 0.180.0", "2.1.226 (Claude Code)"))
            ],
        }
        release = summarize(sample, workflow=report(plan["suite"], receipts, plan=plan, samples=samples, costs=costs),
                            release_evidence=evidence)["release"]
        self.assertEqual(release["state"], "review_required")
        self.assertEqual(set(release["gates"].values()), {"meets_measured_targets"})
        insufficient = report(plan["suite"], receipts, plan=plan, samples=samples, costs=costs)
        insufficient["independent_holdout_families"]["match"] = 29
        early = summarize(sample, workflow=insufficient, release_evidence=evidence)["release"]
        self.assertEqual(early["state"], "blocked")
        self.assertEqual(early["gates"]["G2"], "pending")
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

    def test_renamed_observations_cannot_reuse_an_install_or_task_receipt(self):
        for field, error in (("installs", "duplicate_install_acceptance"), ("tasks", "duplicate_task_acceptance")):
            with self.subTest(field=field):
                sample = cohort()
                sample[field][1]["acceptance_ref"] = sample[field][0]["acceptance_ref"]
                with self.assertRaisesRegex(ValueError, error):
                    summarize(sample)

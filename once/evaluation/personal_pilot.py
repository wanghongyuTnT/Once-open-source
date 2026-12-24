"""Summarize de-identified installation and adoption observations for a pilot."""

from collections import Counter
from datetime import date, datetime, timezone
from math import ceil
import re

from once.domain.canonical import digest
from once.domain.events import HOSTS, valid_identifier, valid_reference
from once.evaluation.metrics import nonnegative
from once.evaluation.release_evidence import release_readiness
from once.evaluation.workflow_pilot import HOLDOUT_LANGUAGES, HOLDOUT_SCENARIOS


def _date(value):
    if type(value) is not str:
        raise ValueError("invalid_pilot_date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("invalid_pilot_date") from None
    if parsed.isoformat() != value:
        raise ValueError("invalid_pilot_date")
    return parsed


def _rows(document, name, fields, limit):
    rows = document[name]
    if type(rows) is not list or len(rows) > limit:
        raise ValueError("invalid_" + name)
    for row in rows:
        if type(row) is not dict or set(row) != fields:
            raise ValueError("invalid_" + name)
    return rows


def _record_id(row, seen):
    identifier = row["id"]
    if not valid_identifier(identifier) or identifier in seen:
        raise ValueError("invalid_or_duplicate_id")
    seen.add(identifier)
    return identifier


def _state(source, complete, met):
    if source == "synthetic":
        return "synthetic"
    if not complete:
        return "pending"
    return "meets_measured_targets" if met else "below_measured_targets"


def summarize(document, *, workflow=None, release_evidence=None):
    fields = {"schema_version", "source", "once_version", "as_of", "authorization_ref", "supported",
              "participants", "installs", "tasks", "open_release_blockers"}
    if (type(document) is not dict or not fields <= set(document) <= fields | {"learning"}
            or type(document["schema_version"]) is not int or document["schema_version"] != 1):
        raise ValueError("invalid_personal_pilot")
    source, version = document["source"], document["once_version"]
    if (source not in ("pilot", "synthetic") or type(version) is not str
            or re.fullmatch(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(?:-[A-Za-z0-9.-]{1,30})?", version) is None
            or (source == "pilot" and not valid_identifier(document["authorization_ref"]))
            or (source == "synthetic" and document["authorization_ref"] is not None)):
        raise ValueError("invalid_personal_pilot")
    as_of = _date(document["as_of"])
    if source == "pilot" and as_of > datetime.now(timezone.utc).date():
        raise ValueError("future_pilot_observation")
    supported = set()
    for row in _rows(document, "supported", {"host", "platform"}, 32):
        if row["host"] not in HOSTS or not valid_identifier(row["platform"]):
            raise ValueError("invalid_supported")
        identity = row["host"], row["platform"]
        if identity in supported:
            raise ValueError("invalid_supported")
        supported.add(identity)
    if {host for host, _ in supported} != set(HOSTS):
        raise ValueError("invalid_supported")

    participants = {}
    participant_ids = set()
    for row in _rows(document, "participants", {"id", "started_on", "observed_through", "week2_eligible", "continued"}, 500):
        person = _record_id(row, participant_ids)
        started = _date(row["started_on"])
        ended = _date(row["observed_through"])
        eligible, continued = row["week2_eligible"], row["continued"]
        observed_days = (ended - started).days + 1
        if (not started <= ended <= as_of or any(value is not None and type(value) is not bool for value in (eligible, continued))
                or (continued is not None and (eligible is not True or observed_days < 8))):
            raise ValueError("invalid_participants")
        participants[person] = (started, ended, eligible, continued)

    onboarding = _onboarding(document, participants, supported)
    adoption = _adoption(document, participants)
    learning = _learning(document, participants)
    result = {"schema_version": 1, "source": source, "once_version": version, "as_of": as_of.isoformat(),
              "onboarding": onboarding, "adoption": adoption, "learning": learning}
    if workflow is not None:
        result["workflow"] = _bound_workflow_readiness(document, workflow, learning)
    if release_evidence is not None:
        result["release"] = release_readiness(document, release_evidence, supported, result)
    return result


def _learning(document, participants):
    if "learning" not in document:
        return {host: {"observed": 0, "learning_rate": None} for host in HOSTS}
    rows = _rows(document, "learning", {"id", "participant", "host", "date", "natural", "learned", "acceptance_ref"}, 2000)
    seen, reference_ids = set(), {host: set() for host in HOSTS}
    observed, natural = Counter(), Counter()
    for row in rows:
        _record_id(row, seen)
        participant, host = row["participant"], row["host"]
        if (not valid_identifier(participant) or participant not in participants or host not in HOSTS
                or type(row["natural"]) is not bool or type(row["learned"]) is not bool
                or not valid_identifier(row["acceptance_ref"])):
            raise ValueError("invalid_learning")
        started, ended, _, _ = participants[participant]
        if not started <= _date(row["date"]) <= ended:
            raise ValueError("invalid_learning")
        if row["acceptance_ref"] in reference_ids[host]:
            raise ValueError("duplicate_learning_acceptance")
        reference_ids[host].add(row["acceptance_ref"])
        observed[host] += 1
        natural[host] += row["natural"] and row["learned"]
    return {host: {"observed": observed[host], "natural_successes": natural[host],
                   "learning_rate": natural[host] / observed[host] if observed[host] else None} for host in HOSTS}


def _bound_workflow_readiness(document, workflow, learning):
    """Compare a version-bound workflow report against measured trial targets."""
    if (type(workflow) is not dict or workflow.get("schema_version") != 1
            or workflow.get("once_version") != document["once_version"]
            or workflow.get("source") != document["source"]
            or workflow.get("cohort_digest") != digest([document["authorization_ref"], document["once_version"]])
            or not valid_reference(workflow.get("plan_digest"))):
        raise ValueError("workflow_report_cohort_mismatch")
    try:
        return _workflow_readiness(workflow, learning)
    except (KeyError, TypeError, AttributeError):
        raise ValueError("invalid_workflow_report") from None


def _workflow_readiness(workflow, learning):
    holdout = workflow["unique_holdouts"]
    if not all(nonnegative(holdout[kind], count=True) for kind in ("match", "silent")):
        raise ValueError("invalid_workflow_report")
    independent = workflow.get("independent_holdout_families", {"match": 0, "silent": 0})
    if (type(independent) is not dict or set(independent) != {"match", "silent"}
            or not all(nonnegative(count, count=True) and count <= holdout[kind]
                       for kind, count in independent.items())):
        raise ValueError("invalid_workflow_report")
    large_enough = all(count >= 30 for count in independent.values())
    coverage = workflow["holdout_coverage"]
    coverage_known = (coverage["labeled"] == sum(holdout.values())
                      and set(coverage["scenarios"]) == set(HOLDOUT_SCENARIOS)
                      and set(coverage["languages"]) == set(HOLDOUT_LANGUAGES)
                      and coverage["near_miss_negatives"] > 0)
    missing_controls = workflow["control_evidence"]["missing"]
    if not nonnegative(missing_controls, count=True):
        raise ValueError("invalid_workflow_report")
    controls_known = workflow["state"] == "complete" and missing_controls == 0
    hosts = {}
    for host in HOSTS:
        data = workflow["hosts"][host]
        arms = data["arms"]
        precision = arms["once"]["precision"]["rate"]
        recall = arms["once"]["recall"]["rate"]
        learning_rate = learning[host]["learning_rate"]
        recall_known = (controls_known and large_enough and coverage_known and learning[host]["observed"] >= 3
                        and precision is not None and recall is not None)
        pass_rates = {arm: arms[arm]["task_pass"]["rate"] for arm in ("baseline", "skill", "once")}
        human_reduction = data["pairs"]["human_time"]["relative_reduction"]
        skill_net = data["skill_pairs"]["human_time"]["net_minutes_saved_per_task"]
        wall_changes = [data[name]["wall_time"]["relative_increase"] for name in ("pairs", "skill_pairs")]
        task_costs = {arm: arms[arm]["cost_per_passed_task"] for arm in pass_rates}
        for rate in (precision, recall, *pass_rates.values()):
            if rate is not None and (not nonnegative(rate) or rate > 1):
                raise ValueError("invalid_workflow_report")
        if any(cost is not None and not nonnegative(cost) for cost in task_costs.values()):
            raise ValueError("invalid_workflow_report")
        if any(value is not None and (type(value) not in (int, float) or not nonnegative(abs(value)))
               for value in (human_reduction, skill_net, *wall_changes)):
            raise ValueError("invalid_workflow_report")
        wall_increase = max(wall_changes) if None not in wall_changes else None
        benefit_values = (*pass_rates.values(), *task_costs.values(), human_reduction, skill_net, wall_increase)
        benefit_known = controls_known and None not in benefit_values
        cost_regression = (any(task_costs["once"] > 1.2 * task_costs[arm] for arm in ("baseline", "skill"))
                           if all(value is not None for value in task_costs.values()) else None)
        review_cost = cost_regression or (wall_increase is not None and wall_increase > 0.2)
        benefits_met = (benefit_known and pass_rates["once"] >= max(0.9, pass_rates["baseline"], pass_rates["skill"])
                        and human_reduction >= 0.2 and skill_net > 0)
        benefit_state = _state(workflow["source"], benefit_known, benefits_met)
        if benefit_state == "meets_measured_targets" and review_cost:
            benefit_state = "needs_cost_review"
        hosts[host] = {
            "recall": {"state": _state(workflow["source"], recall_known,
                                       recall_known and precision >= 0.9 and recall >= 0.8 and learning_rate >= 0.8),
                       "precision": precision, "recall": recall, "learning_rate": learning_rate},
            "benefit": {"state": benefit_state,
                        "pass_rates": pass_rates, "human_reduction": human_reduction, "skill_net_minutes_per_task": skill_net,
                        "max_wall_time_increase": wall_increase, "cost_regression": cost_regression},
        }
    return {"unique_holdouts": holdout, "independent_holdout_families": independent,
            "holdout_coverage": coverage, "coverage_known": coverage_known,
            "missing_control_evidence": missing_controls, "hosts": hosts}


def _onboarding(document, participants, supported):
    installs = _rows(document, "installs", {"id", "participant", "host", "platform", "passed", "assisted",
                                           "active_minutes", "wall_minutes", "acceptance_ref"}, 2000)
    seen, independent, covered = set(), set(), set()
    acceptance_refs = set()
    passed = 0
    active_minutes = []
    for row in installs:
        _record_id(row, seen)
        person, host, platform = row["participant"], row["host"], row["platform"]
        active, wall = row["active_minutes"], row["wall_minutes"]
        if (not valid_identifier(person) or person not in participants or host not in HOSTS
                or not valid_identifier(platform) or (host, platform) not in supported
                or type(row["passed"]) is not bool or type(row["assisted"]) is not bool
                or not valid_identifier(row["acceptance_ref"])
                or (active is not None and not nonnegative(active)) or (wall is not None and not nonnegative(wall))
                or (active is not None and wall is not None and active > wall)):
            raise ValueError("invalid_installs")
        identity = person, host, platform
        if identity in independent:
            raise ValueError("duplicate_install")
        if row["acceptance_ref"] in acceptance_refs:
            raise ValueError("duplicate_install_acceptance")
        independent.add(identity)
        acceptance_refs.add(row["acceptance_ref"])
        covered.add((host, platform))
        if row["passed"] and not row["assisted"]:
            passed += 1
        if active is not None and wall is not None:
            active_minutes.append(active)
    observed = len(installs)
    p90 = sorted(active_minutes)[ceil(0.90 * len(active_minutes)) - 1] if active_minutes else None
    complete = observed >= 10 and len(active_minutes) == observed and covered == supported
    rate = passed / observed if observed else None
    return {"observed": observed, "unassisted_successes": passed, "success_rate": rate,
            "timed_installs": len(active_minutes), "p90_active_minutes": p90,
            "missing_platforms": [{"host": host, "platform": platform} for host, platform in sorted(supported - covered)],
            "state": _state(document["source"], complete, complete and rate >= 0.9 and p90 <= 5)}


def _adoption(document, participants):
    tasks = _rows(document, "tasks", {"id", "participant", "host", "date", "acceptance_ref"}, 20000)
    counts, seen, week2_users = Counter(), set(), set()
    acceptance_refs = set()
    for row in tasks:
        _record_id(row, seen)
        person = row["participant"]
        if not valid_identifier(person) or person not in participants or row["host"] not in HOSTS or not valid_identifier(row["acceptance_ref"]):
            raise ValueError("invalid_tasks")
        started, ended, _, _ = participants[person]
        logged = _date(row["date"])
        if not started <= logged <= ended:
            raise ValueError("invalid_tasks")
        if row["acceptance_ref"] in acceptance_refs:
            raise ValueError("duplicate_task_acceptance")
        acceptance_refs.add(row["acceptance_ref"])
        if 7 <= (logged - started).days <= 13:
            week2_users.add(person)
        counts[row["host"]] += 1
    blockers = document["open_release_blockers"]
    if blockers is not None and not nonnegative(blockers, count=True):
        raise ValueError("invalid_open_release_blockers")
    if any(row[3] is True and person not in week2_users for person, row in participants.items()):
        raise ValueError("missing_week2_task")
    day14 = [row for row in participants.values() if (row[1] - row[0]).days + 1 >= 14]
    eligible = [row for row in day14 if row[2] is True]
    unknown = sum(row[2] is None or (row[2] is True and row[3] is None) for row in day14)
    retention = sum(row[3] is True for row in eligible) / len(eligible) if eligible and not unknown else None
    complete = (len(day14) >= 5 and len(tasks) >= 100 and all(counts[host] >= 20 for host in HOSTS)
                and blockers is not None and retention is not None)
    return {"participants": len(participants), "day14_participants": len(day14), "week2_eligible": len(eligible),
            "week2_unknown": unknown, "week2_retention": retention, "unique_tasks": len(tasks),
            "tasks_by_host": {host: counts[host] for host in HOSTS}, "open_release_blockers": blockers,
            "state": _state(document["source"], complete, complete and retention >= 0.7 and blockers == 0)}

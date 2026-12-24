"""Compare workflow trial arms from explicitly supplied, minimized receipts."""

from collections import Counter
import re
from statistics import median

from once.domain.canonical import digest
from once.domain.events import HOSTS, valid_identifier
from once.evaluation.metrics import nonnegative, validate_costs
from once.evaluation.pilot import _control_label, _valid_date


ARMS = ("baseline", "once")
THREE_ARMS = ("baseline", "skill", "once")
MEASURES = ("wall_seconds", "human_minutes", "cost")
COUNTS = ("interventions", "input_tokens", "output_tokens")
OBSERVATION_FIELDS = {"suggestion", "task_passed", *MEASURES}
OPTIONAL_OBSERVATIONS = {"execution", "acceptance_ref", "once_events", "skill_invoked", *COUNTS}
EXECUTIONS = ("completed", "timeout", "host_error")
MAX_REPETITIONS = 10
HOLDOUT_SCENARIOS = ("feature", "build", "bugfix")
HOLDOUT_LANGUAGES = ("zh", "en")
HOLDOUT_LABELS = {"scenario", "language", "near_miss"}


def _arms(document):
    if "arms" not in document:
        if "once_version" in document:
            raise ValueError("invalid_arms")
        return ARMS
    version = document.get("once_version")
    if (document["arms"] != list(THREE_ARMS) or type(version) is not str
            or re.fullmatch(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(?:-[A-Za-z0-9.-]{1,30})?", version) is None):
        raise ValueError("invalid_arms")
    return THREE_ARMS


def prepare(samples, *, repetitions=1):
    fields = {"schema_version", "authorization_ref", "training", "holdout", "controls"}
    if (type(samples) is not dict or not fields <= set(samples) <= fields | {"arms", "once_version", "source"}
            or type(samples["schema_version"]) is not int or samples["schema_version"] != 1
            or type(samples["controls"]) is not dict or set(samples["controls"]) != set(HOSTS)):
        raise ValueError("invalid_samples")
    source = samples.get("source", "pilot")
    authorization = samples["authorization_ref"]
    if (source not in ("pilot", "synthetic") or source == "pilot" and not valid_identifier(authorization)
            or source == "synthetic" and authorization is not None):
        raise ValueError("invalid_samples")
    arms = _arms(samples)
    control_fields = {"host_version", "model", "permissions"}
    if arms == THREE_ARMS:
        control_fields.add("skill_ref")
    for control in samples["controls"].values():
        if type(control) is not dict or set(control) != control_fields or not all(map(_control_label, control.values())):
            raise ValueError("invalid_samples")
    ids = set()
    for split in ("training", "holdout"):
        rows = samples[split]
        expected_fields = {"id", "family", "date"} | ({"expected"} if split == "holdout" else set())
        if type(rows) is not list or not 1 <= len(rows) <= 200:
            raise ValueError("invalid_samples")
        for row in rows:
            allowed_fields = expected_fields | HOLDOUT_LABELS if split == "holdout" else expected_fields
            if (type(row) is not dict or not expected_fields <= set(row) <= allowed_fields or not valid_identifier(row["id"])
                    or row["id"] in ids or not valid_identifier(row["family"]) or not _valid_date(row["date"])):
                raise ValueError("invalid_samples")
            labels = row.keys() & HOLDOUT_LABELS
            if labels and (labels != HOLDOUT_LABELS or row["scenario"] not in HOLDOUT_SCENARIOS
                           or row["language"] not in HOLDOUT_LANGUAGES or type(row["near_miss"]) is not bool
                           or (row["near_miss"] and row["expected"] != "silent")):
                raise ValueError("invalid_holdout_labels")
            ids.add(row["id"])
    training, holdout = samples["training"], samples["holdout"]
    if ({row["family"] for row in training} & {row["family"] for row in holdout}
            or max(row["date"] for row in training) >= min(row["date"] for row in holdout)):
        raise ValueError("training_leakage")
    suite = {"schema_version": 1, "source": source, "authorization_ref": authorization,
             "repetitions": repetitions,
             "cases": [{"id": row["id"], "expected": row["expected"]} for row in holdout]}
    if arms == THREE_ARMS:
        suite["arms"] = list(arms)
        suite["once_version"] = samples["once_version"]
    cases = _cases(suite)
    if len(cases) * len(HOSTS) * len(arms) > 4000:
        raise ValueError("plan_too_large")
    runs = []
    samples_digest = digest(samples)
    for host_index, host in enumerate(HOSTS):
        controls = {"host": host} | samples["controls"][host]
        for position, (case, attempt) in enumerate(cases):
            if arms == THREE_ARMS:
                offset = (host_index + position) % len(arms)
                order = arms[offset:] + arms[:offset]
            else:
                order = ARMS if (host_index + attempt + position // repetitions) % 2 else ARMS[::-1]
            for arm in order:
                row = {"case_id": case, "attempt": attempt, "arm": arm, "controls": controls}
                runs.append(row | {"run_id": digest([samples_digest, repetitions, row])})
    return {"schema_version": 1, "samples_digest": samples_digest, "suite": suite, "runs": runs}


def _cases(suite):
    fields = {"schema_version", "source", "authorization_ref", "cases"}
    if (type(suite) is not dict or not fields <= set(suite) <= fields | {"repetitions", "arms", "once_version"}
            or type(suite["schema_version"]) is not int or suite["schema_version"] != 1
            or suite["source"] not in ("synthetic", "pilot") or type(suite["cases"]) is not list
            or not 1 <= len(suite["cases"]) <= 200):
        raise ValueError("invalid_suite")
    _arms(suite)
    if suite["source"] == "pilot" and not valid_identifier(suite["authorization_ref"]):
        raise ValueError("authorization_required")
    if suite["source"] == "synthetic" and suite["authorization_ref"] is not None:
        raise ValueError("invalid_suite")
    cases = {}
    for case in suite["cases"]:
        if (type(case) is not dict or set(case) != {"id", "expected"} or not valid_identifier(case["id"])
                or case["expected"] not in ("match", "silent") or case["id"] in cases):
            raise ValueError("invalid_suite")
        cases[case["id"]] = case["expected"]
    repetitions = suite.get("repetitions", 1)
    if type(repetitions) is not int or not 1 <= repetitions <= MAX_REPETITIONS:
        raise ValueError("invalid_suite")
    return {(case, attempt): expected for case, expected in cases.items() for attempt in range(1, repetitions + 1)}


def _receipt(row, cases, *, arms=ARMS):
    fields = {"case_id", "arm", "controls"} | OBSERVATION_FIELDS
    if (type(row) is not dict or not fields <= set(row) <= fields | OPTIONAL_OBSERVATIONS | {"attempt", "run_id"}
            or not valid_identifier(row["case_id"]) or row["arm"] not in arms
            or row["suggestion"] not in ("relevant", "irrelevant", "none", None)
            or row["task_passed"] is not None and type(row["task_passed"]) is not bool
            or any(row[name] is not None and not nonnegative(row[name]) for name in MEASURES)
            or any(row.get(name) is not None and not nonnegative(row[name], count=True) for name in COUNTS)
            or row.get("acceptance_ref") is not None and not valid_identifier(row["acceptance_ref"])):
        raise ValueError("invalid_receipt")
    attempt, execution = row.get("attempt", 1), row.get("execution", "completed")
    case = (row["case_id"], attempt)
    if (type(attempt) is not int or case not in cases or execution not in EXECUTIONS
            or execution != "completed" and row["task_passed"] is not False):
        raise ValueError("invalid_receipt")
    if arms == THREE_ARMS and execution == "completed" and row["task_passed"] is not None and not row.get("acceptance_ref"):
        raise ValueError("acceptance_reference_required")
    events, skill = row.get("once_events"), row.get("skill_invoked")
    if ((events is not None and not nonnegative(events, count=True))
            or (skill is not None and type(skill) is not bool)):
        raise ValueError("invalid_receipt")
    if (row["arm"] != "once" and events) or (row["arm"] != "skill" and skill is True):
        raise ValueError("control_contamination")
    controls = row["controls"]
    control_fields = {"host_version", "model", "permissions"}
    if arms == THREE_ARMS:
        control_fields.add("skill_ref")
    if (type(controls) is not dict or set(controls) != control_fields | {"host"}
            or controls["host"] not in HOSTS
            or not all(_control_label(controls[field]) for field in control_fields)):
        raise ValueError("invalid_receipt")
    return (controls["host"], case, row["arm"]), row | {"attempt": attempt, "execution": execution}


def _rate(values, planned, count_key):
    known = [value for value in values if value is not None]
    return {count_key: sum(known), "known": len(known), "planned": planned,
            "rate": sum(known) / planned if planned and len(known) == planned else None}


def _arm(cases, rows):
    positives = sum(expected == "match" for expected in cases.values())
    negatives = len(cases) - positives
    summaries = {}
    for metric in MEASURES + COUNTS:
        known = [row[metric] for row in rows if row.get(metric) is not None]
        summaries[metric] = {"known": len(known), "planned": len(cases),
                             "total": sum(known) if len(known) == len(cases) else None}
    suggestions = [row for row in rows if row["suggestion"] is not None]
    suggested = sum(row["suggestion"] != "none" for row in suggestions)
    correct = sum(row["suggestion"] == "relevant" and cases[row["case_id"], row["attempt"]] == "match"
                  for row in suggestions)
    return summaries | {
        "recorded": len(rows), "planned": len(cases),
        "precision": {"correct": correct, "suggested": suggested, "known": len(suggestions), "planned": len(cases),
                      "rate": correct / suggested if suggested and len(suggestions) == len(cases) else None},
        "recall": _rate([row["suggestion"] == "relevant" for row in rows
                         if cases[row["case_id"], row["attempt"]] == "match" and row["suggestion"] is not None], positives, "correct"),
        "false_suggestion": _rate([row["suggestion"] != "none" for row in rows
                                   if cases[row["case_id"], row["attempt"]] == "silent" and row["suggestion"] is not None], negatives, "count"),
        "irrelevant_suggestions": sum(row["suggestion"] == "irrelevant" for row in rows),
        "task_pass": _rate([row["task_passed"] for row in rows], len(cases), "passed"),
        "execution": {state: sum(row["execution"] == state for row in rows) for state in EXECUTIONS},
    }


def _pairs(cases, lookup, host, comparator="baseline"):
    pairs = [(lookup.get((host, case, comparator)), lookup.get((host, case, "once")))
             for case, expected in cases.items() if expected == "match"]
    result = {}
    for metric in MEASURES:
        savings = [before[metric] - after[metric] for before, after in pairs
                   if before and after and before["task_passed"] is True and after["task_passed"] is True
                   and before[metric] is not None and after[metric] is not None]
        result[metric] = {"known": len(savings), "planned": len(pairs),
                          "median_saved": median(savings) if savings else None}
    return result


def _comparison_metrics(cases, lookup, host, comparator, costs):
    pairs = [(lookup.get((host, case, comparator)), lookup.get((host, case, "once"))) for case in cases]
    measured = [(before, after) for before, after in pairs if before and after
                and before["human_minutes"] is not None and after["human_minutes"] is not None]
    successful = [(before, after) for before, after in pairs if before and after and before["task_passed"]
                  and after["task_passed"] and cases[before["case_id"], before["attempt"]] == "match"]
    passed = [(before, after) for before, after in successful
              if before["human_minutes"] is not None and after["human_minutes"] is not None]
    baseline = median(before["human_minutes"] for before, _ in passed) if passed else 0
    reduction = (baseline - median(after["human_minutes"] for _, after in passed)) / baseline if baseline > 0 else None
    net = None
    before_cost = costs["A" if comparator == "baseline" else "B"]
    after_cost = costs["C"]
    if (len(measured) == len(cases)
            and all(value is not None for item in (before_cost, after_cost) for value in item.values())):
        net = (sum(before["human_minutes"] - after["human_minutes"] for before, after in measured)
               + sum(before_cost.values()) - sum(after_cost.values()))
    wall_durations = [(before["wall_seconds"], after["wall_seconds"]) for before, after in successful
                      if before["wall_seconds"] is not None and after["wall_seconds"] is not None]
    before_wall = median(before for before, _ in wall_durations) if wall_durations else 0
    wall_increase = (median(after for _, after in wall_durations) / before_wall - 1) if before_wall > 0 else None
    return {
        "human_time": {"measured": len(measured), "planned": len(cases), "paired_successes": len(passed),
                       "relative_reduction": reduction, "net_minutes_saved": net,
                       "net_minutes_saved_per_task": net / len(cases) if net is not None else None},
        "wall_time": {"paired_successes": len(wall_durations), "relative_increase": wall_increase},
    }


def _successful_task_cost(cases, lookup, host, arm):
    rows = [lookup.get((host, case, arm)) for case in cases]
    if any(row is None or row["task_passed"] is None or row["cost"] is None for row in rows):
        return None
    passed = sum(row["task_passed"] for row in rows)
    return sum(row["cost"] for row in rows) / passed if passed else None


def planned_assignments(suite, plan, samples):
    if type(plan) is not dict or samples is None:
        raise ValueError("plan_mismatch")
    expected = prepare(samples, repetitions=suite.get("repetitions", 1))
    if digest(plan) != digest(expected) or digest(suite) != digest(expected["suite"]):
        raise ValueError("plan_mismatch")
    return {row["run_id"]: row for row in expected["runs"]}


def report(suite, receipts, *, plan=None, samples=None, costs=None):
    cases = _cases(suite)
    arms = _arms(suite)
    if costs is not None and (type(costs) is not dict or not set(costs) <= set(HOSTS)):
        raise ValueError("invalid_costs")
    host_costs = {host: validate_costs((costs or {}).get(host)) for host in HOSTS}
    assignments = planned_assignments(suite, plan, samples) if plan is not None or samples is not None else None
    planned = len(HOSTS) * len(arms) * len(cases)
    if type(receipts) is not list or len(receipts) > max(2000, planned * 2):
        raise ValueError("invalid_receipts")
    lookup, controls_by_host = {}, {}
    for row in receipts:
        key, row = _receipt(row, cases, arms=arms)
        if assignments is not None:
            identifier = row.get("run_id")
            if type(identifier) is not str or assignments.get(identifier) != {
                    name: row[name] for name in ("case_id", "attempt", "arm", "controls", "run_id")
                    if name in row}:
                raise ValueError("assignment_mismatch")
        elif "run_id" in row:
            raise ValueError("plan_required")
        host = key[0]
        controls = controls_by_host.setdefault(host, row["controls"])
        if controls != row["controls"]:
            raise ValueError("controls_mismatch")
        if lookup.setdefault(key, row) != row:
            raise ValueError("receipt_conflict")
    hosts = {}
    for host in HOSTS:
        by_arm = {arm: _arm(cases, [row for (source, _, group), row in lookup.items() if (source, group) == (host, arm)])
                  for arm in arms}
        comparison = {"controls": controls_by_host.get(host), "arms": by_arm, "pairs": _pairs(cases, lookup, host)}
        if arms == THREE_ARMS:
            for arm in arms:
                by_arm[arm]["cost_per_passed_task"] = _successful_task_cost(cases, lookup, host, arm)
            comparison["pairs"].update(_comparison_metrics(cases, lookup, host, "baseline", host_costs[host]))
            comparison["skill_pairs"] = _pairs(cases, lookup, host, "skill")
            comparison["skill_pairs"].update(_comparison_metrics(cases, lookup, host, "skill", host_costs[host]))
            comparison["overhead_minutes"] = host_costs[host]
        hosts[host] = comparison
    unique_holdouts = {kind: sum(expected == kind and attempt == 1 for (_, attempt), expected in cases.items())
                       for kind in ("match", "silent")}
    holdouts = samples["holdout"] if assignments is not None else []
    families = {kind: {row["family"] for row in holdouts if row["expected"] == kind}
                for kind in unique_holdouts}
    mixed = families["match"] & families["silent"]
    independent = {kind: len(group - mixed) for kind, group in families.items()}
    labeled = [row for row in samples["holdout"] if HOLDOUT_LABELS <= row.keys()] if assignments is not None else []
    coverage = {"labeled": len(labeled), "scenarios": sorted({row["scenario"] for row in labeled}),
                "languages": sorted({row["language"] for row in labeled}),
                "near_miss_negatives": sum(row["near_miss"] for row in labeled)}
    metadata = {"once_version": suite["once_version"]} if arms == THREE_ARMS else {}
    control_checked = Counter()
    for (host, _, arm), row in lookup.items():
        events, skill = row.get("once_events"), row.get("skill_invoked")
        if events is None or skill is None:
            continue
        if row["execution"] == "completed" and ((arm == "once" and not events) or (arm == "skill" and not skill)):
            continue
        control_checked[host, arm] += 1
    checked = sum(control_checked.values())
    return metadata | {"schema_version": 1, "suite_digest": digest(suite), "source": suite["source"],
            "cohort_digest": digest([suite["authorization_ref"], suite.get("once_version")]),
            "state": "complete" if len(lookup) == planned else "incomplete",
            "recorded": len(lookup), "planned": planned, "cost_currency": "USD", "hosts": hosts,
            "control_evidence": {"checked": checked, "missing": planned - checked,
                                 "by_host": {host: {arm: control_checked[host, arm] for arm in arms} for host in HOSTS}},
            "unique_holdouts": unique_holdouts,
            "independent_holdout_families": independent,
            "holdout_coverage": coverage,
            "plan_digest": digest(plan) if assignments is not None else None,
            "missing_run_ids": ([row["run_id"] for row in plan["runs"]
                                 if (row["controls"]["host"], (row["case_id"], row["attempt"]), row["arm"]) not in lookup]
                                if assignments is not None else None)}

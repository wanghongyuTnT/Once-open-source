"""Aggregate paired workflow trials from explicitly supplied, minimized receipts."""

from statistics import median

from once.domain.canonical import digest
from once.domain.events import HOSTS, valid_identifier
from once.evaluation.metrics import nonnegative
from once.evaluation.pilot import _control_label, _valid_date


ARMS = ("baseline", "once")
MEASURES = ("wall_seconds", "human_minutes", "cost")
EXECUTIONS = ("completed", "timeout", "host_error")
MAX_REPETITIONS = 10


def prepare(samples, *, repetitions=1):
    fields = {"schema_version", "authorization_ref", "training", "holdout", "controls"}
    if (type(samples) is not dict or set(samples) != fields
            or type(samples["schema_version"]) is not int or samples["schema_version"] != 1
            or not valid_identifier(samples["authorization_ref"])
            or type(samples["controls"]) is not dict or set(samples["controls"]) != set(HOSTS)):
        raise ValueError("invalid_samples")
    for control in samples["controls"].values():
        if (type(control) is not dict or set(control) != {"host_version", "model", "permissions"}
                or not all(map(_control_label, control.values()))):
            raise ValueError("invalid_samples")
    ids = set()
    for split in ("training", "holdout"):
        rows = samples[split]
        expected_fields = {"id", "family", "date"} | ({"expected"} if split == "holdout" else set())
        if type(rows) is not list or not 1 <= len(rows) <= 200:
            raise ValueError("invalid_samples")
        for row in rows:
            if (type(row) is not dict or set(row) != expected_fields or not valid_identifier(row["id"])
                    or row["id"] in ids or not valid_identifier(row["family"]) or not _valid_date(row["date"])):
                raise ValueError("invalid_samples")
            ids.add(row["id"])
    training, holdout = samples["training"], samples["holdout"]
    if ({row["family"] for row in training} & {row["family"] for row in holdout}
            or max(row["date"] for row in training) >= min(row["date"] for row in holdout)):
        raise ValueError("training_leakage")
    suite = {"schema_version": 1, "source": "pilot", "authorization_ref": samples["authorization_ref"],
             "repetitions": repetitions,
             "cases": [{"id": row["id"], "expected": row["expected"]} for row in holdout]}
    cases = _cases(suite)
    if len(cases) * len(HOSTS) * len(ARMS) > 4000:
        raise ValueError("plan_too_large")
    runs = []
    samples_digest = digest(samples)
    for host_index, host in enumerate(HOSTS):
        controls = {"host": host} | samples["controls"][host]
        for position, (case, attempt) in enumerate(cases):
            order = ARMS if (host_index + attempt + position // repetitions) % 2 else ARMS[::-1]
            for arm in order:
                row = {"case_id": case, "attempt": attempt, "arm": arm, "controls": controls}
                runs.append(row | {"run_id": digest([samples_digest, repetitions, row])})
    return {"schema_version": 1, "samples_digest": samples_digest, "suite": suite, "runs": runs}


def _cases(suite):
    fields = {"schema_version", "source", "authorization_ref", "cases"}
    if (type(suite) is not dict or not fields <= set(suite) <= fields | {"repetitions"}
            or type(suite["schema_version"]) is not int or suite["schema_version"] != 1
            or suite["source"] not in ("synthetic", "pilot") or type(suite["cases"]) is not list
            or not 1 <= len(suite["cases"]) <= 200):
        raise ValueError("invalid_suite")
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


def _receipt(row, cases):
    fields = {"case_id", "arm", "controls", "suggestion", "task_passed", *MEASURES}
    if (type(row) is not dict or not fields <= set(row) <= fields | {"attempt", "execution", "run_id"}
            or not valid_identifier(row["case_id"]) or row["arm"] not in ARMS
            or row["suggestion"] not in ("relevant", "irrelevant", "none", None)
            or row["task_passed"] is not None and type(row["task_passed"]) is not bool
            or any(row[name] is not None and not nonnegative(row[name]) for name in MEASURES)):
        raise ValueError("invalid_receipt")
    attempt, execution = row.get("attempt", 1), row.get("execution", "completed")
    case = (row["case_id"], attempt)
    if (type(attempt) is not int or case not in cases or execution not in EXECUTIONS
            or execution != "completed" and row["task_passed"] is not False):
        raise ValueError("invalid_receipt")
    controls = row["controls"]
    if (type(controls) is not dict or set(controls) != {"host", "host_version", "model", "permissions"}
            or controls["host"] not in HOSTS
            or not all(_control_label(controls[field]) for field in ("host_version", "model", "permissions"))):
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
    for metric in MEASURES:
        known = [row[metric] for row in rows if row[metric] is not None]
        summaries[metric] = {"known": len(known), "planned": len(cases),
                             "total": sum(known) if len(known) == len(cases) else None}
    return summaries | {
        "recorded": len(rows), "planned": len(cases),
        "recall": _rate([row["suggestion"] == "relevant" for row in rows
                         if cases[row["case_id"], row["attempt"]] == "match" and row["suggestion"] is not None], positives, "correct"),
        "false_suggestion": _rate([row["suggestion"] != "none" for row in rows
                                   if cases[row["case_id"], row["attempt"]] == "silent" and row["suggestion"] is not None], negatives, "count"),
        "irrelevant_suggestions": sum(row["suggestion"] == "irrelevant" for row in rows),
        "task_pass": _rate([row["task_passed"] for row in rows], len(cases), "passed"),
        "execution": {state: sum(row["execution"] == state for row in rows) for state in EXECUTIONS},
    }


def _pairs(cases, lookup, host):
    pairs = [(lookup.get((host, case, "baseline")), lookup.get((host, case, "once")))
             for case, expected in cases.items() if expected == "match"]
    result = {}
    for metric in MEASURES:
        savings = [before[metric] - after[metric] for before, after in pairs
                   if before and after and before["task_passed"] is True and after["task_passed"] is True
                   and before[metric] is not None and after[metric] is not None]
        result[metric] = {"known": len(savings), "planned": len(pairs),
                          "median_saved": median(savings) if savings else None}
    return result


def planned_assignments(suite, plan, samples):
    if type(plan) is not dict or samples is None:
        raise ValueError("plan_mismatch")
    expected = prepare(samples, repetitions=suite.get("repetitions", 1))
    if digest(plan) != digest(expected) or digest(suite) != digest(expected["suite"]):
        raise ValueError("plan_mismatch")
    return {row["run_id"]: row for row in expected["runs"]}


def report(suite, receipts, *, plan=None, samples=None):
    cases = _cases(suite)
    assignments = planned_assignments(suite, plan, samples) if plan is not None or samples is not None else None
    planned = len(HOSTS) * len(ARMS) * len(cases)
    if type(receipts) is not list or len(receipts) > max(2000, planned * 2):
        raise ValueError("invalid_receipts")
    lookup, controls_by_host = {}, {}
    for row in receipts:
        key, row = _receipt(row, cases)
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
        arms = {arm: _arm(cases, [row for (source, _, group), row in lookup.items() if (source, group) == (host, arm)])
                for arm in ARMS}
        hosts[host] = {"controls": controls_by_host.get(host), "arms": arms, "pairs": _pairs(cases, lookup, host)}
    return {"schema_version": 1, "suite_digest": digest(suite), "source": suite["source"],
            "state": "complete" if len(lookup) == planned else "incomplete",
            "recorded": len(lookup), "planned": planned, "cost_currency": "USD", "hosts": hosts,
            "plan_digest": digest(plan) if assignments is not None else None,
            "missing_run_ids": ([row["run_id"] for row in plan["runs"]
                                 if (row["controls"]["host"], (row["case_id"], row["attempt"]), row["arm"]) not in lookup]
                                if assignments is not None else None)}

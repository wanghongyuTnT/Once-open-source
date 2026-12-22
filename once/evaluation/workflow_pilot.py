"""Aggregate paired workflow trials from explicitly supplied, minimized receipts."""

from statistics import median

from once.domain.canonical import digest
from once.domain.events import HOSTS, valid_identifier
from once.evaluation.metrics import nonnegative
from once.evaluation.pilot import _control_label


ARMS = ("baseline", "once")
MEASURES = ("wall_seconds", "human_minutes", "cost")


def _cases(suite):
    if (type(suite) is not dict or set(suite) != {"schema_version", "source", "authorization_ref", "cases"}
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
    return cases


def _receipt(row, cases):
    if (type(row) is not dict or set(row) != {"case_id", "arm", "controls", "suggestion", "task_passed", *MEASURES}
            or not valid_identifier(row["case_id"]) or row["case_id"] not in cases or row["arm"] not in ARMS
            or row["suggestion"] not in ("relevant", "irrelevant", "none", None)
            or row["task_passed"] is not None and type(row["task_passed"]) is not bool
            or any(row[name] is not None and not nonnegative(row[name]) for name in MEASURES)):
        raise ValueError("invalid_receipt")
    controls = row["controls"]
    if (type(controls) is not dict or set(controls) != {"host", "host_version", "model", "permissions"}
            or controls["host"] not in HOSTS
            or not all(_control_label(controls[field]) for field in ("host_version", "model", "permissions"))):
        raise ValueError("invalid_receipt")
    return controls["host"], row["case_id"], row["arm"]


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
                         if cases[row["case_id"]] == "match" and row["suggestion"] is not None], positives, "correct"),
        "false_suggestion": _rate([row["suggestion"] != "none" for row in rows
                                   if cases[row["case_id"]] == "silent" and row["suggestion"] is not None], negatives, "count"),
        "irrelevant_suggestions": sum(row["suggestion"] == "irrelevant" for row in rows),
        "task_pass": _rate([row["task_passed"] for row in rows], len(cases), "passed"),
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


def report(suite, receipts):
    cases = _cases(suite)
    if type(receipts) is not list or len(receipts) > 2000:
        raise ValueError("invalid_receipts")
    lookup, controls_by_host = {}, {}
    for row in receipts:
        key = _receipt(row, cases)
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
    planned = len(HOSTS) * len(ARMS) * len(cases)
    return {"schema_version": 1, "suite_digest": digest(suite), "source": suite["source"],
            "state": "complete" if len(lookup) == planned else "incomplete",
            "recorded": len(lookup), "planned": planned, "cost_currency": "USD", "hosts": hosts}

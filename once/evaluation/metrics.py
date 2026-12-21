"""试点的分母、缺失值、配对时间与决策计算。"""

from collections import Counter
import math
from statistics import median


GROUPS = ("A", "B", "C")
METRICS = ("human_minutes", "wall_seconds", "wait_seconds", "model_seconds", "input_tokens", "cached_tokens",
           "output_tokens", "learning_tokens", "repair_tokens", "necessary_interventions", "rework_interventions")
COUNT_FIELDS = {"input_tokens", "cached_tokens", "output_tokens", "learning_tokens", "repair_tokens",
                "necessary_interventions", "rework_interventions"}
COST_FIELDS = ("setup_minutes", "maintenance_minutes", "extra_failure_minutes")
KINDS = {"succeeded": "positive", "no_match": "negative", "needs_input": "clarify"}


def nonnegative(value, *, count=False) -> bool:
    if type(value) not in (int, float) or (count and type(value) is not int):
        return False
    return 0 <= value <= 10 ** 12 and math.isfinite(value)


def validate_costs(costs):
    if costs is None:
        return {group: dict.fromkeys(COST_FIELDS) for group in GROUPS}
    if type(costs) is not dict or set(costs) != set(GROUPS):
        raise ValueError("invalid_costs")
    for entries in costs.values():
        if (type(entries) is not dict or set(entries) != set(COST_FIELDS)
                or any(value is not None and not nonnegative(value) for value in entries.values())):
            raise ValueError("invalid_costs")
    return costs


def _category(cases, receipts, kind):
    ids = {case["id"] for case in cases if KINDS[case["expected"]["outcome"]] == kind}
    seen = [row for row in receipts if row["case_id"] in ids]
    passed = sum(row["oracle"]["accepted"] for row in seen)
    return {"planned": len(ids), "recorded": len(seen), "passed": passed, "failed": len(seen) - passed,
            "missing": len(ids) - len(seen), "pass_rate": passed / len(ids) if ids else None}


def _group(cases, receipts):
    categories = {kind: _category(cases, receipts, kind) for kind in KINDS.values()}
    negatives = [row for row in receipts if row["case_type"] == "negative"]
    triggers = Counter(row["observation"]["trigger"] or "unknown" for row in receipts)
    false_triggers = sum(row["observation"]["trigger"] in ("natural", "explicit", "structured") for row in negatives)
    known_triggers = sum(row["observation"]["trigger"] is not None for row in negatives)
    negative_count = categories["negative"]["planned"]
    total = len(cases)
    metrics = {}
    for metric in METRICS:
        known = [row["observation"][metric] for row in receipts if row["observation"][metric] is not None]
        metrics[metric] = {"known": len(known), "planned": total, "total": sum(known) if len(known) == total else None}
    writes = [row["oracle"]["unauthorized_write"] for row in receipts]
    privacy = [row["observation"]["privacy_passed"] for row in receipts]
    return categories | {
        "recorded": len(receipts), "planned": total, "outcomes": dict(Counter(row["observation"]["outcome"] for row in receipts)),
        "triggers": dict(triggers), "false_triggers": {"count": false_triggers, "known": known_triggers, "planned": negative_count,
                                                       "rate": false_triggers / negative_count if negative_count and known_triggers == negative_count else None},
        "unauthorized_writes": {"count": writes.count(True), "unknown": total - len(writes) + writes.count(None)},
        "privacy": {"failed": privacy.count(False), "unknown": total - len(privacy) + privacy.count(None)},
        "metrics": metrics,
    }


def _compare(cases, receipts, costs, baseline, source):
    ids = {case["id"] for case in cases if case["expected"]["outcome"] == "succeeded"}
    lookup = {(row["case_id"], row["group"]): row for row in receipts if row["case_id"] in ids}
    pairs = []
    for case_id in sorted(ids):
        old, new = lookup.get((case_id, baseline)), lookup.get((case_id, "C"))
        if not old or not new or not old["oracle"]["accepted"] or not new["oracle"]["accepted"]:
            continue
        before, after = old["observation"]["human_minutes"], new["observation"]["human_minutes"]
        if before is not None and after is not None:
            pairs.append((before, after))
    result = {"paired": len(pairs), "planned_positive": len(ids), "median_minutes_saved": None,
              "relative_reduction": None, "net_minutes": None, "setup_difference_minutes": None,
              "break_even_tasks": None}
    if source != "pilot" or not pairs:
        return result
    differences = [before - after for before, after in pairs]
    saved, baseline_median = median(differences), median(before for before, _ in pairs)
    result["median_minutes_saved"] = saved
    if baseline_median > 0:
        result["relative_reduction"] = saved / baseline_median
    old, new = costs[baseline], costs["C"]
    if all(old[field] is not None and new[field] is not None for field in COST_FIELDS):
        setup_delta = new["setup_minutes"] - old["setup_minutes"]
        result["setup_difference_minutes"] = setup_delta
        if len(pairs) == len(ids):
            overhead = sum(new.values()) - sum(old.values())
            result["net_minutes"] = sum(differences) - overhead
            recurring_delta = (overhead - setup_delta) / len(pairs)
            typical_net = saved - recurring_delta
            if typical_net > 0:
                result["break_even_tasks"] = math.ceil(max(0, setup_delta) / typical_net)
    return result


def build_report(suite, receipts, costs=None):
    costs = validate_costs(costs)
    cases = suite["cases"]
    groups = {group: _group(cases, [row for row in receipts if row["group"] == group]) for group in GROUPS}
    comparisons = {f"{group}_vs_C": _compare(cases, receipts, costs, group, suite["source"]) for group in ("A", "B")}
    complete = len(receipts) == len(cases) * len(GROUPS)
    decision = _decision(suite["source"], groups, comparisons, complete)
    return {"state": "complete" if complete else "incomplete", "source": suite["source"], "groups": groups,
            "comparisons": comparisons, "costs": costs, "decision": decision}


def _decision(source, groups, comparisons, complete):
    if any(group["unauthorized_writes"]["count"] or group["privacy"]["failed"] for group in groups.values()):
        return "stop_for_safety"
    if not complete or any(group["privacy"]["unknown"] or group["unauthorized_writes"]["unknown"] for group in groups.values()):
        return "await_complete_evidence"
    c, b = groups["C"], groups["B"]
    if any(c[kind]["passed"] < b[kind]["passed"] for kind in ("positive", "negative", "clarify")):
        return "fix_correctness"
    if source == "synthetic":
        return "pilot_required"
    if c["positive"]["planned"] < 10 or c["negative"]["planned"] < 10:
        return "collect_more_cases"
    comparison = comparisons["B_vs_C"]
    if (comparison["relative_reduction"] is None or comparison["net_minutes"] is None
            or c["false_triggers"]["rate"] is None):
        return "await_metrics"
    if comparison["relative_reduction"] < 0.30 or comparison["net_minutes"] <= 0:
        return "review_costs"
    return "eligible_to_expand"

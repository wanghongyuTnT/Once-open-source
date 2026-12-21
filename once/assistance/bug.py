"""Bug 补问、复现证明和修改前后测试契约。"""

import re

from once.domain.events import valid_identifier, valid_reference


REPORT_FIELDS = ("title", "expected", "actual", "steps", "revision", "observed_group")
TEST_OUTCOMES = {"passed", "failed", "error", "skipped"}
FAILURES = {"assertion_mismatch", "execution_error", "test_failure"}
PLAN_FIELDS = {"project_id", "consent_version", "reproduction_id", "regression_ids", "test_ids",
               "suite_digest", "before_digest"}
TEST_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/#\[\]$-]{0,159}")
REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,119}")


def _test_ref(value):
    return type(value) is str and TEST_REFERENCE.fullmatch(value) is not None


def triage(request):
    if type(request) is not dict or set(request) != {"report"} or type(request["report"]) is not dict:
        return {"error": "invalid_bug_input"}
    report = request["report"]
    if set(report) - set(REPORT_FIELDS):
        return {"error": "invalid_bug_input"}
    missing = []
    for field in REPORT_FIELDS:
        value = report.get(field)
        if value is None or value == "" or (field == "steps" and value == []):
            missing.append(field)
            continue
        if field == "steps":
            if (type(value) is not list or not 1 <= len(value) <= 20
                    or any(type(step) is not str or not step.strip() or len(step) > 1024 for step in value)):
                return {"error": "invalid_bug_input"}
        elif field == "revision":
            if type(value) is not str or REVISION.fullmatch(value) is None:
                return {"error": "invalid_bug_input"}
        elif field == "observed_group":
            if not valid_identifier(value):
                return {"error": "invalid_bug_input"}
        elif type(value) is not str or not value.strip() or len(value) > 2048:
            return {"error": "invalid_bug_input"}
    if missing:
        return {"state": "needs_input", "ask_for": missing}
    return {"state": "ready_to_reproduce", "required": ["reproduced_before_change", "same_test_passes_after",
                                                        "related_regressions_pass", "review_diff"]}


def test_results(summary):
    if (type(summary) is not dict or set(summary) != {"source", "suite_digest", "source_digest", "results"}
            or summary["source"] != "project_check" or not valid_reference(summary["suite_digest"])
            or not valid_reference(summary["source_digest"]) or type(summary["results"]) is not list
            or not 1 <= len(summary["results"]) <= 200):
        return None
    results = {}
    for row in summary["results"]:
        if (type(row) is not dict or set(row) != {"id", "outcome", "failure"} or not _test_ref(row["id"])
                or row["id"] in results or type(row["outcome"]) is not str or row["outcome"] not in TEST_OUTCOMES):
            return None
        if row["outcome"] in ("passed", "skipped"):
            if row["failure"] is not None:
                return None
        elif type(row["failure"]) is not str or row["failure"] not in FAILURES:
            return None
        results[row["id"]] = row
    return results


def reproduction(request, policy):
    if type(request) is not dict or set(request) != {"report", "reproduction_id", "regression_ids", "before"}:
        return {"error": "invalid_bug_input"}
    checked = triage({"report": request["report"]})
    if checked.get("state") != "ready_to_reproduce":
        return checked
    target, regressions = request["reproduction_id"], request["regression_ids"]
    if (not _test_ref(target) or type(regressions) is not list or not 1 <= len(regressions) <= 100
            or not all(_test_ref(ref) for ref in regressions)
            or len(set(regressions)) != len(regressions) or target in regressions):
        return {"error": "invalid_bug_input"}
    before = request["before"]
    results = test_results(before)
    if results is None:
        return {"error": "invalid_test_summary"}
    result = results.get(target)
    if result is None or result["outcome"] != "failed" or result["failure"] != "assertion_mismatch":
        return {"state": "needs_evidence", "reason": "not_reproduced"}
    if not set(regressions) <= set(results):
        return {"state": "needs_evidence", "reason": "missing_regression"}
    if any(row["outcome"] != "passed" for ref, row in results.items() if ref != target):
        return {"state": "needs_evidence", "reason": "baseline_regression_failed"}
    return {"state": "reproduced", "plan": {"project_id": policy.project_id, "consent_version": policy.consent_version,
                                           "reproduction_id": target, "regression_ids": sorted(regressions),
                                           "test_ids": sorted(results), "suite_digest": before["suite_digest"],
                                           "before_digest": before["source_digest"]}}


def review(plan, after, diff):
    results = test_results(after)
    if results is None:
        return {"error": "invalid_test_summary"}
    if (after["suite_digest"] != plan["suite_digest"] or sorted(results) != plan["test_ids"]):
        return {"state": "needs_evidence", "reason": "test_suite_changed"}
    if any(row["outcome"] != "passed" for row in results.values()):
        return {"state": "needs_evidence", "reason": "test_failed"}
    if after["source_digest"] == plan["before_digest"]:
        return {"state": "needs_evidence", "reason": "source_unchanged"}
    if (type(diff) is not dict or set(diff) != {"before_digest", "after_digest", "changed_count", "reviewed"}
            or diff["before_digest"] != plan["before_digest"] or diff["after_digest"] != after["source_digest"]
            or type(diff["changed_count"]) is not int or not 1 <= diff["changed_count"] <= 1000
            or type(diff["reviewed"]) is not bool):
        return {"error": "invalid_diff_summary"}
    if not diff["reviewed"]:
        return {"state": "needs_evidence", "reason": "diff_unreviewed"}
    return {"state": "review_ready", "checks": {"reproduced_before_change": True, "same_test_passes_after": True,
                                               "related_regressions_pass": True, "review_diff": True},
            "reproduction_id": plan["reproduction_id"], "test_count": len(results), "suite_digest": plan["suite_digest"],
            "before_digest": plan["before_digest"], "after_digest": after["source_digest"],
            "changed_count": diff["changed_count"]}

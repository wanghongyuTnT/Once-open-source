"""从选定的有序构建事件中提取最早可核对失败。"""

from once.domain.events import valid_identifier


STAGES = {"prepare", "generate", "compile", "link", "test", "package", "other"}
RESULTS = {"ok", "failed", "skipped", "running"}


def diagnose(request):
    if (type(request) is not dict or set(request) != {"events", "prefix_complete"}
            or type(request["prefix_complete"]) is not bool or type(request["events"]) is not list
            or not 1 <= len(request["events"]) <= 200):
        return {"error": "invalid_build_input"}
    ids = set()
    for event in request["events"]:
        if (type(event) is not dict or not {"id", "stage", "result"} <= set(event)
                or set(event) - {"id", "stage", "result", "message", "blocked_by"}
                or not valid_identifier(event["id"]) or event["id"] in ids
                or type(event["stage"]) is not str or event["stage"] not in STAGES
                or type(event["result"]) is not str or event["result"] not in RESULTS
                or ("message" in event and (type(event["message"]) is not str or len(event["message"]) > 4096))
                or ("blocked_by" in event and (event["result"] != "skipped"
                    or type(event["blocked_by"]) is not str or event["blocked_by"] not in STAGES))):
            return {"error": "invalid_build_input"}
        ids.add(event["id"])

    events = request["events"]
    failure = next((event for event in events if event["result"] == "failed"), None)
    if failure is None:
        missing = sorted({event["blocked_by"] for event in events if "blocked_by" in event})
        if missing or not request["prefix_complete"] or any(event["result"] == "skipped" for event in events):
            return {"state": "needs_evidence", "reason": "missing_failure_record", "missing_stages": missing}
        return {"state": "no_failure_observed"}
    classification = "failed_stage"
    unknown = ["root_cause"]
    if failure["stage"] == "compile" and failure.get("message", "").startswith("Missing generated source "):
        classification = "missing_generated_source"
        unknown = ["why_source_missing"]
    if not request["prefix_complete"]:
        unknown.append("earlier_failures")
    return {"state": "identified" if request["prefix_complete"] else "observed", "first_failure": failure["id"],
            "evidence": {"event_id": failure["id"], "stage": failure["stage"], "result": "failed",
                         "classification": classification}, "unknown": unknown}

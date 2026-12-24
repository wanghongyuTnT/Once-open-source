"""Check version-bound privacy and host reliability observations."""

import re

from once.domain.events import valid_identifier
from once.evaluation.metrics import nonnegative


PRIVACY_CHECKS = (
    "project_isolation", "unauthorized_write", "secret_retention",
    "false_success", "revoked_access", "invalid_import",
)
RELIABILITY_CHECKS = (
    "fresh_install", "upgrade", "interrupted_update_recovery", "uninstall",
    "hook_timeout", "storage_failure", "session_recovery", "concurrent_sessions",
    "duplicate_event", "backup_restore",
)
MET = "meets_measured_targets"
BELOW = "below_measured_targets"
PENDING = "pending"


def _checks(value, required, error):
    if (type(value) is not dict or not set(value) <= set(required)
            or any(item is not None and type(item) is not bool for item in value.values())):
        raise ValueError(error)
    return [name for name in required if value.get(name) is None], [name for name in required if value.get(name) is False]


def _privacy(privacy, source):
    error = "invalid_privacy_evidence"
    if type(privacy) is not dict or set(privacy) != {"checks", "checks_ref", "incidents", "observation_ref"}:
        raise ValueError(error)
    missing, failed = _checks(privacy["checks"], PRIVACY_CHECKS, error)
    incidents = privacy["incidents"]
    has_checks = len(missing) != len(PRIVACY_CHECKS)
    if ((has_checks and not valid_identifier(privacy["checks_ref"]))
            or (not has_checks and privacy["checks_ref"] is not None)
            or (incidents is not None and not nonnegative(incidents, count=True))
            or (incidents is None and privacy["observation_ref"] is not None)
            or (incidents is not None and not valid_identifier(privacy["observation_ref"]))):
        raise ValueError(error)

    state = PENDING
    if failed or incidents:
        state = BELOW
    elif not missing and incidents == 0:
        state = MET
    return {"state": "synthetic" if source == "synthetic" else state,
            "missing_checks": missing, "failed_checks": failed, "incidents": incidents,
            "checks_ref": privacy["checks_ref"], "observation_ref": privacy["observation_ref"]}


def _host_row(row, supported):
    fields = {"host", "platform", "source", "host_version", "hook_calls", "p95_ms", "host_blocks", "checks", "evidence_ref"}
    if type(row) is not dict or set(row) != fields:
        raise ValueError("invalid_reliability_evidence")
    host, platform, source = row["host"], row["platform"], row["source"]
    calls, p95, blocks = row["hook_calls"], row["p95_ms"], row["host_blocks"]
    version = row["host_version"]
    if (not all(valid_identifier(value) for value in (host, platform, row["evidence_ref"]))
            or (host, platform) not in supported or source not in ("native", "synthetic")
            or (version is not None and (type(version) is not str
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+() -]{0,79}", version) is None))
            or (source == "native" and version is None)
            or not nonnegative(calls, count=True) or (p95 is not None and (not calls or not nonnegative(p95)))
            or (blocks is not None and not nonnegative(blocks, count=True))):
        raise ValueError("invalid_reliability_evidence")

    missing, failed = _checks(row["checks"], RELIABILITY_CHECKS, "invalid_reliability_evidence")
    if p95 is not None and p95 > 200:
        failed.append("hook_budget")
    if blocks:
        failed.append("host_blocked")
    if calls < 100 or p95 is None:
        missing.append("hook_sample")
    if blocks is None:
        missing.append("host_block_observation")
    state = BELOW if failed else PENDING if missing else MET
    return {key: row[key] for key in fields - {"checks"}} | {
        "state": state if source == "native" else "synthetic", "missing_checks": missing, "failed_checks": failed,
    }


def _reliability(rows, supported):
    if type(rows) is not list or len(rows) > len(supported) * 2:
        raise ValueError("invalid_reliability_evidence")
    results = {}
    for row in rows:
        result = _host_row(row, supported)
        identity = result["host"], result["platform"], result["source"]
        if identity in results:
            raise ValueError("duplicate_reliability_evidence")
        results[identity] = result
    missing = [{"host": host, "platform": platform} for host, platform in sorted(supported)
               if (host, platform, "native") not in results]
    native_states = [row["state"] for row in results.values() if row["source"] == "native"]
    state = PENDING
    if any(row["failed_checks"] for row in results.values()):
        state = BELOW
    elif not missing and all(state == MET for state in native_states):
        state = MET
    return {"state": state, "missing_native": missing, "matrix": [results[key] for key in sorted(results)]}


def _workflow_state(workflow, metric):
    if workflow is None:
        return PENDING
    states = {host[metric]["state"] for host in workflow["hosts"].values()}
    for state in (BELOW, "needs_cost_review", PENDING, "synthetic"):
        if state in states:
            return state
    return MET


def release_readiness(document, evidence, supported, summary):
    fields = {"schema_version", "once_version", "authorization_ref", "privacy", "reliability"}
    if type(evidence) is not dict or set(evidence) != fields or type(evidence["schema_version"]) is not int or evidence["schema_version"] != 1:
        raise ValueError("invalid_release_evidence")
    if any(evidence[key] != document[key] for key in ("once_version", "authorization_ref")):
        raise ValueError("release_evidence_cohort_mismatch")
    privacy = _privacy(evidence["privacy"], document["source"])
    reliability = _reliability(evidence["reliability"], supported)
    if document["source"] == "synthetic":
        reliability["state"] = "synthetic"

    gates = {
        "G1": summary["onboarding"]["state"],
        "G2": _workflow_state(summary.get("workflow"), "recall"),
        "G3": _workflow_state(summary.get("workflow"), "benefit"),
        "G4": privacy["state"],
        "G5": reliability["state"],
        "G6": summary["adoption"]["state"],
    }
    return {"state": "review_required" if all(state == MET for state in gates.values()) else "blocked",
            "gates": gates, "privacy": privacy, "reliability": reliability}

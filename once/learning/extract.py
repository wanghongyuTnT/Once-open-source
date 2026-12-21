"""向宿主提供授权的证据快照，校验结构化归纳结果。"""

import hashlib
import hmac
from copy import deepcopy

from once.domain.canonical import canonical_bytes
from once.domain.events import valid_identifier, valid_reference
from once.domain.flags import INTENT, WORKFLOW, capability_id, valid_module
from once.learning.tasks import TaskRepository
from once.store.database import StoreUnavailable
from once.store.corrections import superseded_refs
from once.store.events import workspace_policy
from once.store.evidence import authentic_evidence, read_evidence, utc_time


INSTRUCTION = ("仅依据本次提供的证据选择增量布尔实验工作流。引用 eligible_proof 中的目标、"
               "单键新增变更和最终独立验收证据。观察到的取值不能成为缺省规则。仅引用用户确认且"
               "允许显式值优先的教学作为模块缺省；不确定的规则来源设为空。输出结构化 JSON，"
               "不输出命令、脚本或自定义工具。")

RESPONSE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["request_id", "workflow", "proof", "defaults"],
    "properties": {
        "request_id": {"type": "string"}, "workflow": {"type": "string", "enum": [WORKFLOW]},
        "proof": {"type": "object", "additionalProperties": False,
                  "required": ["goal_ref", "change_ref", "check_ref"],
                  "properties": {name: {"type": "string"} for name in ("goal_ref", "change_ref", "check_ref")}},
        "defaults": {"type": "array", "maxItems": 32, "items": {
            "type": "object", "additionalProperties": False, "required": ["module", "value", "source_ref"],
            "properties": {"module": {"type": "string"}, "value": {"type": "boolean"},
                           "source_ref": {"type": ["string", "null"]}},
        }},
    },
}


def excluded_events(evidence: list[dict]) -> dict[str, set[str]]:
    excluded = {}
    for record in evidence:
        kind, value = record["type"], record["sanitized_value"]
        reason = None
        if kind == "exclusion":
            reason = value["reason"]
        elif kind == "tool_exit" and value["exit_code"] != 0:
            reason = "failed_tool"
        elif kind == "check_result" and value["outcome"] != "passed":
            reason = "failed_check"
        if reason is not None:
            excluded.setdefault(record["event_id"], set()).add(reason)
    return excluded


def confirmed_values(records: list[dict]) -> dict[str, set[bool]]:
    values = {}
    for record in records:
        value = record["value"]
        if (record["kind"] in ("user_teaching", "project_teaching") and record["provenance"] == "user"
                and value["parameter"] == "boolean_default" and value["explicit_wins"] is True
                and valid_module(value["module"])):
            values.setdefault(value["module"], set()).add(value["value"])
    return values


def _eligible_proof(records: list[dict], event_ids: set[str], last_check_event: str | None) -> dict:
    proof = {"goal_refs": [], "change_refs": [], "check_refs": []}
    registry_changes = [record for record in records if record["event_ref"] in event_ids
                        and record["kind"] == "structural_change" and record["value"]["resource"] == "registry"
                        and record["value"]["operation"] != "inspect" and record["value"]["count"] > 0]
    single_addition = (len({record["event_ref"] for record in registry_changes}) == 1
                       and all(record["value"]["operation"] == "add" and record["value"]["count"] == 1
                               and record["value"].get("value_type") == "boolean" for record in registry_changes))
    for record in records:
        if record["event_ref"] not in event_ids:
            continue
        kind, value, provenance = record["kind"], record["value"], record["provenance"]
        if kind == "goal_summary" and value["intent"] == INTENT:
            proof["goal_refs"].append(record["ref"])
        elif (single_addition and kind == "structural_change" and value["operation"] == "add" and value["resource"] == "registry"
              and value["count"] == 1 and value.get("value_type") == "boolean"
              and provenance in ("tool_observation", "project_check", "selected_export")):
            proof["change_refs"].append(record["ref"])
        elif (kind == "check_result" and record["event_ref"] == last_check_event and provenance == "project_check"
              and value["outcome"] == "passed" and value["independent"] is True):
            proof["check_refs"].append(record["ref"])
    return proof


def _compile_defaults(packet: dict, hints: list) -> dict:
    records = {record["ref"]: record for record in packet["evidence"]}
    values = confirmed_values(packet["evidence"])
    pending = {module: "conflicting_default" for module, options in values.items() if len(options) > 1}
    rules = {}
    for hint in hints:
        if (type(hint) is not dict or set(hint) != {"module", "value", "source_ref"}
                or not valid_module(hint["module"]) or type(hint["value"]) is not bool):
            return {"error": "invalid_candidate"}
        module, value, ref = hint["module"], hint["value"], hint["source_ref"]
        if ref is None:
            pending.setdefault(module, "unconfirmed_default")
            continue
        if not valid_reference(ref) or ref not in records:
            return {"error": "invalid_evidence"}
        evidence = records[ref]
        if evidence["kind"] not in ("user_teaching", "project_teaching"):
            pending.setdefault(module, "unconfirmed_default")
            continue
        taught = evidence["value"]
        if taught["module"] != module or taught["value"] is not value or taught["parameter"] != "boolean_default":
            return {"error": "invalid_default_scope"}
        if evidence["provenance"] != "user" or taught["explicit_wins"] is not True:
            pending.setdefault(module, "unconfirmed_default")
            continue
        if len(values.get(module, ())) > 1:
            continue
        rule = {"module": module, "field": "default", "value": value, "overridable": True,
                "source_ref": ref, "reason": "explicit_user_teaching"}
        if module not in rules or ref < rules[module]["source_ref"]:
            rules[module] = rule
        pending.pop(module, None)
    for module in rules:
        pending.pop(module, None)
    return {"defaults": [rules[module] for module in sorted(rules)],
            "unresolved_defaults": [{"module": module, "reason": pending[module]} for module in sorted(pending)]}


def compile_candidate(packet: dict, response: object) -> dict:
    if (type(response) is not dict or set(response) != {"request_id", "workflow", "proof", "defaults"}
            or response["workflow"] != WORKFLOW or type(response["proof"]) is not dict
            or set(response["proof"]) != {"goal_ref", "change_ref", "check_ref"}
            or type(response["defaults"]) is not list or len(response["defaults"]) > 32):
        return {"error": "invalid_candidate"}
    if response["request_id"] != packet["request_id"]:
        return {"error": "stale_request"}
    proof = response["proof"]
    for role, ref in proof.items():
        if not valid_reference(ref) or ref not in packet["eligible_proof"][role + "s"]:
            return {"error": "invalid_evidence"}
    defaults = _compile_defaults(packet, response["defaults"])
    if "error" in defaults:
        return defaults
    candidate = {"project_id": packet["project_id"], "capability_id": capability_id(packet["project_id"]),
                 "workflow": WORKFLOW, "intent": INTENT, "task_id": packet["task"]["task_id"],
                 "task_revision": packet["task"]["revision"], "request_id": packet["request_id"],
                 "consent_version": packet["consent_version"], "proof": dict(proof)} | defaults
    candidate["dependency_refs"] = sorted(set(proof.values()) | {rule["source_ref"] for rule in defaults["defaults"]})
    return {"state": "candidate", "candidate": candidate}


class LearningService:
    def __init__(self, store):
        self.store = store

    def snapshot_in_transaction(self, connection, *, project_id: str, task_id: str, workspace, now) -> dict:
        if not valid_identifier(project_id) or not valid_reference(task_id):
            return {"error": "invalid_context"}
        policy = workspace_policy(connection, workspace)
        if policy is None or policy.project_id != project_id or not policy.can_learn:
            return {"error": "not_authorized"}
        events = [dict(row) for row in connection.execute("SELECT * FROM events WHERE project_id = ? ORDER BY sequence",
                                                          (project_id,))]
        evidence = read_evidence(connection, project_id, now)
        key = self.store.keys.read(policy.key_ref)
        if not all(authentic_evidence(row, key) for row in evidence):
            return {"error": "invalid_evidence"}
        tasks = TaskRepository(self.store).rebuild_in_transaction(connection, policy, now=now, events=events, evidence=evidence)
        task = next((item for item in tasks if item["task_id"] == task_id), None)
        if task is None:
            return {"state": "needs_evidence", "missing": ["task"]}
        if task["state"] != "ready_for_review":
            return {"state": "needs_evidence", "missing": ["ready_for_review"], "gaps": task["gaps"]}
        if task["intent"] != INTENT:
            return {"error": "unsupported_intent"}

        event_ids = set(task["event_ids"])
        event_rows = {event["event_id"]: event for event in events}
        checkpoint_checks = {row["event_id"] for row in evidence if row["type"] == "check_result"
                             and event_rows[row["event_id"]]["kind"] == "checkpoint"}
        last_check_event = next((ref for ref in reversed(task["event_ids"])
                                 if event_rows[ref]["kind"] == "tool_finished" or ref in checkpoint_checks), None)
        excluded = excluded_events(evidence)
        superseded = superseded_refs(connection, project_id)
        records = []
        for row in evidence:
            ref = row["event_id"]
            if ref in excluded or event_rows[ref]["source"] == "replay" or row["evidence_id"] in superseded:
                continue
            if ref not in event_ids and row["type"] != "project_teaching":
                continue
            records.append({"ref": row["evidence_id"], "event_ref": ref, "kind": row["type"],
                            "value": row["sanitized_value"], "provenance": row["provenance"], "expires_at": row["expires_at"]})
        records.sort(key=lambda row: (event_rows[row["event_ref"]]["sequence"], row["ref"]))
        proof = _eligible_proof(records, event_ids, last_check_event)
        missing = [name for name, role in (("goal_summary", "goal_refs"), ("structural_change", "change_refs"),
                                           ("check_result", "check_refs")) if not proof[role]]
        if missing:
            return {"state": "needs_evidence", "missing": missing}
        packet = {"project_id": project_id, "consent_version": policy.consent_version,
                  "task": {"task_id": task_id, "intent": task["intent"], "revision": task["revision"]},
                  "evidence": records, "eligible_proof": proof,
                  "excluded": [{"event_ref": ref, "reasons": sorted(excluded[ref])}
                               for ref in task["event_ids"] if ref in excluded]}
        snapshot = canonical_bytes(["once-extraction-v1", packet])
        if len(snapshot) > 65536:
            return {"error": "packet_too_large"}
        request_id = hmac.new(key, snapshot, hashlib.sha256).hexdigest()
        return packet | {"state": "ready", "request_id": request_id, "instruction": INSTRUCTION,
                         "response_schema": deepcopy(RESPONSE_SCHEMA)}

    def prepare(self, *, project_id: str, task_id: str, workspace, now=None) -> dict:
        try:
            with self.store.database.transaction(write=True) as connection:
                return self.snapshot_in_transaction(connection, project_id=project_id, task_id=task_id,
                                                    workspace=workspace, now=utc_time(now))
        except (TypeError, ValueError):
            return {"error": "invalid_context"}
        except StoreUnavailable:
            return {"error": "unavailable"}

    def compile_in_transaction(self, connection, *, project_id: str, task_id: str, workspace, response, now) -> dict:
        packet = self.snapshot_in_transaction(connection, project_id=project_id, task_id=task_id,
                                              workspace=workspace, now=now)
        if packet.get("state") != "ready":
            if packet.get("error") in ("not_authorized", "invalid_context"):
                return packet
            return {"error": "stale_request"}
        return compile_candidate(packet, response)

    def propose(self, *, project_id: str, task_id: str, workspace, response, now=None) -> dict:
        try:
            with self.store.database.transaction(write=True) as connection:
                return self.compile_in_transaction(connection, project_id=project_id, task_id=task_id,
                                                   workspace=workspace, response=response, now=utc_time(now))
        except (TypeError, ValueError):
            return {"error": "invalid_context"}
        except StoreUnavailable:
            return {"error": "unavailable"}

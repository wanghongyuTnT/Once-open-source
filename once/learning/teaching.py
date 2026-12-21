"""宿主解释用户选择的教学指令，Once 只接收并校验结构化规则。"""

import hashlib
import hmac
import json
from copy import deepcopy

from once.domain.events import valid_identifier, valid_reference
from once.domain.flags import valid_module
from once.store.database import StoreUnavailable
from once.store.events import workspace_policy
from once.store.evidence import EvidenceStore


_FIELDS = ("module", "value", "explicit_wins")
INSTRUCTION = ("仅解释当前用户明确提出的模块级布尔缺省规则。module 为模块标识，value 为布尔缺省值，"
               "explicit_wins 表示当前请求的显式值优先。缺失或歧义时询问用户，"
               "不使用历史观察补全任何字段。不提交原始句子。")
RESPONSE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["ticket", *_FIELDS],
                   "properties": {"ticket": {"type": "string"}, "module": {"type": ["string", "null"]},
                                  "value": {"type": ["boolean", "null"]}, "explicit_wins": {"type": ["boolean", "null"]}}}


class TeachingService:
    def __init__(self, store):
        self.store = store

    def prepare(self, *, project_id: str, event_id: str, workspace) -> dict:
        if not valid_identifier(project_id) or not valid_reference(event_id):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction() as connection:
                policy = workspace_policy(connection, workspace)
                if policy is None or policy.project_id != project_id or not policy.can_learn:
                    return {"error": "not_authorized"}
                event = connection.execute("SELECT kind, source FROM events WHERE project_id = ? AND event_id = ?",
                                           (project_id, event_id)).fetchone()
                if event is None or event["kind"] != "request" or event["source"] == "replay":
                    return {"error": "invalid_teaching_event"}
                identity = json.dumps(["once-teaching-v1", project_id, event_id, policy.consent_version],
                                      separators=(",", ":")).encode()
                ticket = hmac.new(self.store.keys.read(policy.key_ref), identity, hashlib.sha256).hexdigest()
                return {"state": "ready", "ticket": ticket, "project_id": project_id, "event_id": event_id,
                        "consent_version": policy.consent_version, "instruction": INSTRUCTION,
                        "required_fields": list(_FIELDS), "response_schema": deepcopy(RESPONSE_SCHEMA)}
        except (TypeError, ValueError):
            return {"error": "invalid_context"}
        except StoreUnavailable:
            return {"error": "unavailable"}

    def submit(self, *, project_id: str, event_id: str, workspace, response: object, now=None) -> dict:
        packet = self.prepare(project_id=project_id, event_id=event_id, workspace=workspace)
        if "error" in packet:
            return packet
        if type(response) is not dict or not set(response) <= {"ticket", *_FIELDS}:
            return {"error": "invalid_teaching"}
        if response.get("ticket") != packet["ticket"]:
            return {"error": "stale_request"}
        missing = [field for field in _FIELDS if response.get(field) is None]
        if missing:
            return {"state": "needs_input", "fields": missing}
        if not valid_module(response["module"]) or type(response["value"]) is not bool or type(response["explicit_wins"]) is not bool:
            return {"error": "invalid_teaching"}
        if not response["explicit_wins"]:
            return {"state": "needs_input", "fields": ["explicit_wins"]}
        value = {"module": response["module"], "parameter": "boolean_default",
                 "value": response["value"], "explicit_wins": True}
        return EvidenceStore(self.store).record(project_id=project_id, consent_version=packet["consent_version"],
                                                event_id=event_id, kind="project_teaching", value=value,
                                                provenance="user", now=now)

"""由宿主解释用户明确纠正，原子登记替代来源与旧规则。"""

from copy import deepcopy
import hashlib
import hmac

from once.domain.canonical import canonical_bytes
from once.domain.events import valid_identifier, valid_reference
from once.domain.flags import valid_module
from once.learning.extract import excluded_events
from once.registry.capabilities import bound_policy, capability_row, load_manifest, valid_version_context, version_row
from once.store.database import StoreUnavailable
from once.store.evidence import EvidenceStore, authentic_evidence, evidence_reference, read_evidence, timestamp, utc_time
from once.store.events import read_policy


FIELDS = ("module", "source_ref", "value", "explicit_wins")
RESPONSE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["ticket", *FIELDS],
    "properties": {"ticket": {"type": "string"}, "module": {"type": ["string", "null"]},
                   "source_ref": {"type": ["string", "null"]}, "value": {"type": ["boolean", "null"]},
                   "explicit_wins": {"type": ["boolean", "null"]}},
}
INSTRUCTION = ("只处理当前用户明确纠正的模块缺省值，从 rules 选择被纠正的来源，使用用户给出的新布尔值。"
               "显式请求值优先。模块、来源或新值不明确时询问用户。不要提交原始句子。")


class CorrectionService:
    def __init__(self, store):
        self.store = store

    def _prepare(self, connection, *, project_id, capability_id, version, workspace, event_id, now):
        if not valid_version_context(project_id, capability_id, version) or not valid_reference(event_id):
            return {"error": "invalid_context"}
        policy = bound_policy(connection, project_id, workspace, learn=True)
        if policy is None:
            return {"error": "not_authorized"}
        capability = capability_row(connection, project_id, capability_id)
        row = version_row(connection, project_id, capability_id, version)
        if row is None or capability["active_version"] != version:
            return {"error": "not_active_version"}
        request = connection.execute("SELECT kind, source FROM events WHERE project_id = ? AND event_id = ?",
                                     (project_id, event_id)).fetchone()
        if request is None or request["kind"] != "request" or request["source"] == "replay":
            return {"error": "invalid_teaching_event"}
        key = self.store.keys.read(policy.key_ref)
        records = read_evidence(connection, project_id, now)
        if not all(authentic_evidence(record, key) for record in records):
            return {"error": "invalid_evidence"}
        if event_id in excluded_events(records):
            return {"error": "invalid_teaching_event"}
        manifest = load_manifest(row)
        rules = [{name: rule[name] for name in ("module", "value", "source_ref")} for rule in manifest["defaults"]]
        if not rules:
            return {"error": "no_default_rule"}
        context = ["once-correction-request-v1", project_id, event_id, capability_id, version,
                   row["manifest_digest"], policy.consent_version]
        ticket = hmac.new(key, canonical_bytes(context), hashlib.sha256).hexdigest()
        return {"state": "ready", "ticket": ticket, "project_id": project_id, "version": version,
                "event_id": event_id, "consent_version": policy.consent_version, "rules": rules,
                "instruction": INSTRUCTION, "response_schema": deepcopy(RESPONSE_SCHEMA)}

    def prepare(self, *, project_id, capability_id, version, workspace, event_id, now=None) -> dict:
        try:
            with self.store.database.transaction() as connection:
                return self._prepare(connection, project_id=project_id, capability_id=capability_id, version=version,
                                     workspace=workspace, event_id=event_id, now=utc_time(now))
        except StoreUnavailable:
            return {"error": "unavailable"}
        except (ValueError, TypeError):
            return {"error": "invalid_manifest"}

    def submit(self, *, project_id, capability_id, version, workspace, event_id, response, now=None) -> dict:
        try:
            with self.store.database.transaction(write=True) as connection:
                current = utc_time(now)
                packet = self._prepare(connection, project_id=project_id, capability_id=capability_id, version=version,
                                       workspace=workspace, event_id=event_id, now=current)
                if "error" in packet:
                    return packet
                if type(response) is not dict or not set(response) <= {"ticket", *FIELDS}:
                    return {"error": "invalid_correction"}
                if response.get("ticket") != packet["ticket"]:
                    return {"error": "stale_request"}
                missing = [field for field in FIELDS if response.get(field) is None]
                if missing:
                    return {"state": "needs_input", "fields": missing}
                module, source = response["module"], response["source_ref"]
                if (not valid_module(module) or not valid_reference(source) or type(response["value"]) is not bool
                        or type(response["explicit_wins"]) is not bool):
                    return {"error": "invalid_correction"}
                if not response["explicit_wins"]:
                    return {"state": "needs_input", "fields": ["explicit_wins"]}
                rule = next((rule for rule in packet["rules"] if rule["module"] == module and rule["source_ref"] == source), None)
                if rule is None:
                    return {"error": "invalid_default_scope"}
                if rule["value"] is response["value"]:
                    return {"error": "unchanged_default"}
                return self._record(connection, packet, capability_id, rule, response["value"], current)
        except StoreUnavailable:
            return {"error": "unavailable"}
        except (ValueError, TypeError):
            return {"error": "invalid_correction"}

    def _record(self, connection, packet, capability_id, rule, value, now):
        project_id, event_id, version = packet["project_id"], packet["event_id"], packet["version"]
        source, module = rule["source_ref"], rule["module"]
        policy = read_policy(connection, project_id)
        key = self.store.keys.read(policy.key_ref)
        teaching = {"module": module, "parameter": "boolean_default", "value": value, "explicit_wins": True}
        replacement = evidence_reference(key, event_id, "project_teaching", "user", teaching)
        prior = connection.execute("""SELECT * FROM corrections WHERE project_id = ? AND capability_id = ?
                                      AND old_source_ref = ?""", (project_id, capability_id, source)).fetchone()
        if prior is not None:
            if prior["replacement_ref"] != replacement:
                return {"error": "correction_conflict"}
            return {"state": "duplicate", "correction_id": prior["correction_id"], "replacement_ref": replacement}
        order = connection.execute("""SELECT old_event.sequence AS old_sequence, new_event.sequence AS new_sequence
                     FROM evidence e JOIN events old_event ON e.project_id = old_event.project_id AND e.event_id = old_event.event_id
                     JOIN events new_event ON e.project_id = new_event.project_id AND new_event.event_id = ?
                     WHERE e.project_id = ? AND e.evidence_id = ?""", (event_id, project_id, source)).fetchone()
        if order is not None and order["new_sequence"] <= order["old_sequence"]:
            return {"error": "invalid_teaching_event"}
        recorded = EvidenceStore(self.store).record_in_transaction(connection, project_id=project_id,
                    consent_version=packet["consent_version"], event_id=event_id, kind="project_teaching", value=teaching,
                    provenance="user", now=now)
        if "error" in recorded:
            return recorded
        identity = ["once-correction-v1", project_id, capability_id, version, source, replacement]
        correction_id = hmac.new(key, canonical_bytes(identity), hashlib.sha256).hexdigest()
        connection.execute("INSERT INTO corrections VALUES (?,?,?,?,?,?,?,NULL,'pending',?)",
                    (project_id, correction_id, capability_id, version, module, source, replacement, timestamp(now)))
        connection.execute("UPDATE capabilities SET revision = revision + 1 WHERE project_id = ? AND capability_id = ?",
                           (project_id, capability_id))
        return {"state": "recorded", "correction_id": correction_id, "replacement_ref": recorded["evidence_id"],
                "module": module}

    def list(self, *, project_id, workspace) -> dict:
        if not valid_identifier(project_id):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction() as connection:
                if bound_policy(connection, project_id, workspace) is None:
                    return {"error": "not_authorized"}
                items = connection.execute("SELECT * FROM corrections WHERE project_id = ? ORDER BY created_at, correction_id",
                                           (project_id,))
                return {"state": "indexed", "corrections": [dict(row) for row in items]}
        except StoreUnavailable:
            return {"error": "unavailable"}

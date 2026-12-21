"""独立授权的结构化证据存取，保留来源和有效期。"""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json

from once.domain.evidence import sanitize_evidence
from once.domain.canonical import canonical_bytes
from once.domain.events import valid_identifier, valid_reference
from once.store.database import StoreUnavailable
from once.store.events import read_policy


def utc_time(now: datetime | None = None) -> datetime:
    return datetime.now(timezone.utc) if now is None else now.astimezone(timezone.utc)


def timestamp(now: datetime) -> str:
    return now.isoformat(timespec="microseconds")


def evidence_reference(key: bytes, event_id: str, kind: str, provenance: str, value: dict) -> str:
    return hmac.new(key, canonical_bytes(["once-evidence-v1", event_id, kind, provenance, value]), hashlib.sha256).hexdigest()


def authentic_evidence(record: dict, key: bytes) -> bool:
    try:
        expected = evidence_reference(key, record["event_id"], record["type"], record["provenance"], record["sanitized_value"])
        return valid_reference(record["evidence_id"]) and hmac.compare_digest(record["evidence_id"], expected)
    except (KeyError, TypeError, ValueError):
        return False


def read_evidence(connection, project_id: str, now: datetime) -> list[dict]:
    result = []
    for row in connection.execute("SELECT * FROM evidence WHERE project_id = ? AND (expires_at > ? OR type = 'exclusion') ORDER BY created_at, evidence_id",
                                  (project_id, timestamp(now))):
        record = dict(row)
        try:
            record["sanitized_value"] = json.loads(record["sanitized_value"])
        except (ValueError, RecursionError):
            raise StoreUnavailable() from None
        result.append(record)
    return result


class EvidenceStore:
    def __init__(self, store):
        self.store = store

    def record(self, *, project_id: str, consent_version: int, event_id: str, kind: str,
               value: object, provenance: str, now: datetime | None = None) -> dict:
        if not valid_identifier(project_id):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                return self.record_in_transaction(connection, project_id=project_id, consent_version=consent_version,
                            event_id=event_id, kind=kind, value=value, provenance=provenance, now=now)
        except StoreUnavailable:
            return {"error": "unavailable"}

    def record_in_transaction(self, connection, *, project_id: str, consent_version: int, event_id: str, kind: str,
                              value: object, provenance: str, now: datetime | None = None) -> dict:
        policy = read_policy(connection, project_id)
        if (policy is None or not policy.can_learn or type(consent_version) is not int
                or consent_version != policy.consent_version):
            return {"error": "not_authorized"}
        if not valid_reference(event_id):
            return {"error": "invalid_evidence"}
        event = connection.execute("SELECT kind, session_ref FROM events WHERE project_id = ? AND event_id = ?",
                                   (project_id, event_id)).fetchone()
        if event is None:
            return {"error": "unknown_event"}
        key = self.store.keys.read(policy.key_ref)
        sanitized = sanitize_evidence(kind, value, provenance, event_kind=event["kind"],
                                      session_ref=event["session_ref"], key=key)
        if sanitized is None:
            return {"error": "invalid_evidence"}
        evidence_id = evidence_reference(key, event_id, kind, provenance, sanitized)
        existing = connection.execute("SELECT 1 FROM evidence WHERE project_id = ? AND evidence_id = ?",
                                      (project_id, evidence_id)).fetchone()
        if existing:
            return {"state": "duplicate", "evidence_id": evidence_id}
        created = utc_time(now)
        connection.execute("INSERT INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (project_id, evidence_id, event_id, kind, json.dumps(sanitized, sort_keys=True),
                            provenance, consent_version, timestamp(created), timestamp(created + timedelta(days=7))))
        return {"state": "recorded", "evidence_id": evidence_id}

    def list_for_learning(self, project_id: str, *, now: datetime | None = None) -> list[dict] | dict:
        if not valid_identifier(project_id):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction() as connection:
                policy = read_policy(connection, project_id)
                if policy is None or not policy.can_learn:
                    return {"error": "not_authorized"}
                return read_evidence(connection, project_id, utc_time(now))
        except StoreUnavailable:
            return {"error": "unavailable"}

    def prune_expired(self, project_id: str, *, now: datetime | None = None) -> int:
        if not valid_identifier(project_id):
            return 0
        with self.store.database.transaction(write=True) as connection:
            return connection.execute("DELETE FROM evidence WHERE project_id = ? AND expires_at <= ? AND type != 'exclusion'",
                                      (project_id, timestamp(utc_time(now)))).rowcount

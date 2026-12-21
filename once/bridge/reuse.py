"""按实际项目和结构化意图发现已验证的活动能力。"""

from pathlib import Path

from once.domain.events import valid_identifier
from once.domain.flags import INTENT, capability_id
from once.registry.capabilities import bound_policy, capability_row, version_row
from once.registry.flag_workflow import read_registry
from once.registry.package import skill_name
from once.registry.publication import PublicationService
from once.store.database import StoreUnavailable
from once.store.evidence import utc_time


def selected_version(connection, project_id: str):
    identity = capability_id(project_id)
    capability = capability_row(connection, project_id, identity)
    if capability is None or capability["state"] != "enabled" or capability["active_version"] is None:
        return None
    return version_row(connection, project_id, identity, capability["active_version"])


class ReuseService:
    def __init__(self, store):
        self.store = store

    def discover(self, *, project_id: str, workspace, request: object, now=None) -> dict:
        if not valid_identifier(project_id):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                return self.discover_in_transaction(connection, project_id=project_id, workspace=workspace, request=request,
                                                    now=utc_time(now))
        except StoreUnavailable:
            return {"state": "no_match", "reason": "unavailable"}
        except (TypeError, ValueError):
            return {"error": "invalid_context"}

    def discover_in_transaction(self, connection, *, project_id, workspace, request, now):
        if bound_policy(connection, project_id, workspace) is None:
            return {"error": "not_authorized"}
        if type(request) is not dict or request.get("intent") != INTENT:
            return {"state": "no_match", "reason": "intent_mismatch"}
        row = selected_version(connection, project_id)
        if row is None:
            return {"state": "no_match", "reason": "no_enabled_capability"}
        publication = PublicationService(self.store)
        active = publication.active_in_transaction(connection, project_id=project_id, capability_id=row["capability_id"],
                    version=row["version"], workspace=workspace, manifest_digest=row["manifest_digest"], now=now)
        if "error" in active:
            return {"state": "no_match", "reason": active["error"]}
        try:
            registry = read_registry(Path(active["policy"].scope))
        except ValueError:
            return publication.invalid_registry_in_transaction(connection, active["manifest"])
        preview = publication.preview_in_transaction(connection, active["manifest"], request, registry)
        if preview["state"] == "no_match":
            return preview
        match = {"capability_id": row["capability_id"], "version": row["version"],
                 "manifest_digest": row["manifest_digest"], "skill": skill_name(active["manifest"])}
        return {"state": "matched" if preview["state"] == "preview" else "needs_input", "match": match, "preview": preview}

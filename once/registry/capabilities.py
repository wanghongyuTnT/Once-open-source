"""项目级能力索引和不可变版本的原子冻结。"""

import json
import hashlib

from once.domain.canonical import canonical_bytes, digest
from once.domain.events import valid_identifier
from once.domain.flags import capability_id as flag_capability_id
from once.learning.extract import LearningService
from once.registry.manifest import build_manifest, manifest_template_digest, valid_manifest
from once.registry.flag_workflow import toolset_digest
from once.registry.package import PACKAGE_FILES, bundle_files, package_template_digest, write_bundle_files
from once.store.database import StoreUnavailable
from once.store.events import workspace_policy
from once.store.evidence import timestamp, utc_time


def capability_row(connection, project_id: str, capability_id: str):
    return connection.execute("SELECT * FROM capabilities WHERE project_id = ? AND capability_id = ?",
                              (project_id, capability_id)).fetchone()


def version_row(connection, project_id: str, capability_id: str, version: int):
    return connection.execute("SELECT * FROM versions WHERE project_id = ? AND capability_id = ? AND version = ?",
                              (project_id, capability_id, version)).fetchone()


def load_manifest(row, *, current_tools: bool = False) -> dict:
    try:
        manifest = json.loads(row["manifest_json"])
        if digest(manifest) != row["manifest_digest"] or not valid_manifest(manifest, project_id=row["project_id"],
                version=row["version"], current_tools=current_tools):
            raise ValueError("invalid_manifest")
        return manifest
    except (ValueError, TypeError, RecursionError):
        raise ValueError("invalid_manifest") from None


def load_bundle(row, manifest: dict) -> dict[str, bytes]:
    try:
        stored = json.loads(row["bundle_json"])
        if type(stored) is not dict or set(stored) != PACKAGE_FILES or digest(stored) != row["bundle_digest"]:
            raise ValueError("invalid_manifest")
        if any(type(content) is not str for content in stored.values()):
            raise ValueError("invalid_manifest")
        files = {name: content.encode("utf-8") for name, content in stored.items()}
        index = {"schema_version": 1, "manifest_digest": row["manifest_digest"],
                 "files": {name: hashlib.sha256(content).hexdigest() for name, content in files.items() if name != "package.json"}}
        if json.loads(files["capability.json"]) != manifest or json.loads(files["package.json"]) != index:
            raise ValueError("invalid_manifest")
        return files
    except (ValueError, TypeError, RecursionError):
        raise ValueError("invalid_manifest") from None


def valid_version_context(project_id: str, capability_id: str, version: int) -> bool:
    return (valid_identifier(project_id) and capability_id == flag_capability_id(project_id)
            and type(version) is int and version > 0)


def bound_policy(connection, project_id: str, workspace, *, learn: bool = False):
    policy = workspace_policy(connection, workspace)
    if (policy is None or policy.project_id != project_id or policy.mode == "off"
            or (learn and not policy.can_learn)):
        return None
    return policy


def _version_state(capability, row) -> str:
    if capability["state"] == "enabled" and capability["active_version"] == row["version"]:
        return "enabled"
    return row["status"]


class CapabilityRegistry:
    def __init__(self, store):
        self.store = store

    def submit(self, *, project_id: str, task_id: str, workspace, response: object, now=None) -> dict:
        try:
            # Interactive candidate publication may contend with another host's
            # submission. Wait longer here without extending the Hook budget.
            with self.store.database.transaction(write=True, timeout=max(2.0, self.store.database.timeout)) as connection:
                created = utc_time(now)
                result = LearningService(self.store).compile_in_transaction(connection, project_id=project_id,
                           task_id=task_id, workspace=workspace, response=response, now=created)
                if "error" in result:
                    return result
                return self._freeze(connection, result["candidate"], now=created)
        except (TypeError, ValueError):
            return {"error": "invalid_context"}
        except StoreUnavailable:
            return {"error": "unavailable"}

    @staticmethod
    def _freeze(connection, candidate: dict, *, now) -> dict:
        project, identity = candidate["project_id"], candidate["capability_id"]
        candidate_hash = digest([candidate, toolset_digest(), manifest_template_digest(), package_template_digest()])
        capability = capability_row(connection, project, identity)
        duplicate = connection.execute("SELECT * FROM versions WHERE project_id = ? AND capability_id = ? AND candidate_digest = ?",
                                       (project, identity, candidate_hash)).fetchone()
        if duplicate is not None:
            load_bundle(duplicate, load_manifest(duplicate))
            return {"state": "duplicate", "capability_id": identity, "version": duplicate["version"],
                    "manifest_digest": duplicate["manifest_digest"], "revision": capability["revision"]}

        latest = connection.execute("SELECT max(version) FROM versions WHERE project_id = ? AND capability_id = ?",
                                    (project, identity)).fetchone()[0]
        version = (latest or 0) + 1
        manifest = build_manifest(candidate, version, latest)
        manifest_hash = digest(manifest)
        bundle = {name: content.decode("utf-8") for name, content in bundle_files(manifest, manifest_hash).items()}
        bundle_hash = digest(bundle)
        if capability is None:
            connection.execute("INSERT INTO capabilities VALUES (?, ?, NULL, 'draft', 1)", (project, identity))
            revision = 1
        else:
            connection.execute("UPDATE capabilities SET revision = revision + 1 WHERE project_id = ? AND capability_id = ?",
                               (project, identity))
            revision = capability["revision"] + 1
        connection.execute("""INSERT INTO versions
            (project_id, capability_id, version, parent_version, candidate_digest, manifest_json, manifest_digest,
             bundle_json, bundle_digest, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?)""",
            (project, identity, version, latest, candidate_hash, canonical_bytes(manifest).decode(), manifest_hash,
             canonical_bytes(bundle).decode(), bundle_hash, timestamp(now)))
        connection.executemany("""UPDATE corrections SET candidate_version = ? WHERE project_id = ?
                                AND capability_id = ? AND replacement_ref = ? AND state = 'pending'""",
                               [(version, project, identity, rule["source_ref"]) for rule in manifest["defaults"]])
        return {"state": "draft", "capability_id": identity, "version": version,
                "manifest_digest": manifest_hash, "revision": revision}

    def get_version(self, *, project_id: str, capability_id: str, version: int, workspace) -> dict:
        if not valid_version_context(project_id, capability_id, version):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction() as connection:
                if bound_policy(connection, project_id, workspace) is None:
                    return {"error": "not_authorized"}
                row = version_row(connection, project_id, capability_id, version)
                if row is None:
                    return {"error": "unknown_version"}
                capability = capability_row(connection, project_id, capability_id)
                return {"state": _version_state(capability, row), "manifest": load_manifest(row),
                        "manifest_digest": row["manifest_digest"], "bundle_digest": row["bundle_digest"], "revision": capability["revision"],
                        "active_version": capability["active_version"]}
        except StoreUnavailable:
            return {"error": "unavailable"}
        except ValueError:
            return {"error": "invalid_manifest"}

    def list_capabilities(self, *, project_id: str, workspace) -> dict:
        if not valid_identifier(project_id):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction() as connection:
                if bound_policy(connection, project_id, workspace) is None:
                    return {"error": "not_authorized"}
                items = []
                for capability in connection.execute("SELECT * FROM capabilities WHERE project_id = ? ORDER BY capability_id",
                                                     (project_id,)):
                    versions = connection.execute("SELECT * FROM versions WHERE project_id = ? AND capability_id = ? ORDER BY version",
                                                  (project_id, capability["capability_id"]))
                    items.append({"capability_id": capability["capability_id"], "active_version": capability["active_version"],
                                  "state": capability["state"], "revision": capability["revision"],
                                  "versions": [{"version": row["version"], "state": _version_state(capability, row),
                                                "manifest_digest": row["manifest_digest"]} for row in versions]})
                return {"state": "indexed", "capabilities": items}
        except StoreUnavailable:
            return {"error": "unavailable"}

    def export(self, *, project_id: str, capability_id: str, version: int, workspace, output) -> dict:
        if not valid_version_context(project_id, capability_id, version):
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                if bound_policy(connection, project_id, workspace) is None:
                    return {"error": "not_authorized"}
                row = version_row(connection, project_id, capability_id, version)
                if row is None:
                    return {"error": "unknown_version"}
                manifest = load_manifest(row)
                root = write_bundle_files(output, load_bundle(row, manifest))
                return {"state": "exported", "path": str(root), "manifest_digest": row["manifest_digest"]}
        except StoreUnavailable:
            return {"error": "unavailable"}
        except ValueError as error:
            return {"error": str(error) if str(error) in ("invalid_manifest", "output_exists") else "invalid_context"}
        except OSError:
            return {"error": "unavailable"}

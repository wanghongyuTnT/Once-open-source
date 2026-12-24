"""Advisory command memories from completed, authorized host observations."""

from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from once.procedures.commands import BY_CODE, KINDS, outcome, recall_kinds, recognize_scoped
from once.domain.events import valid_reference
from once.store.database import StoreUnavailable
from once.store.events import workspace_policy
from once.store.evidence import timestamp, utc_time
from once.store.queue import EventQueue
from once.store.scheduled import reference


OBSERVATION_TTL = timedelta(hours=2)
PROCEDURE_TTL = timedelta(days=30)
MAX_OBSERVATIONS = 256
MAX_STEPS = 4
_SUCCEEDED = ("host_success", "reported_success")
_CONFIG_FILES = ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini", "ruff.toml", "package.json",
                 "tsconfig.json", "go.mod", "Cargo.toml", "settings.gradle", "settings.gradle.kts",
                 "build.gradle", "build.gradle.kts", "Makefile")
_WORKDIR_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
_WORKDIR_SENSITIVE = re.compile(r"secret|token|password|credential|private[-_]?key|api[-_]?key", re.I)


def tool_workdir(connection, policy, workspace, tool_input):
    """Resolve an observed cwd inside the same explicitly authorized project."""
    if type(tool_input) is not dict or tool_input.get("run_in_background") not in (None, False):
        return None
    root = Path(policy.scope)
    try:
        base = Path(workspace).absolute()
        directories = []
        for field in ("workdir", "cwd"):
            value = tool_input.get(field)
            if value is None:
                continue
            if type(value) is not str or not value or len(value) > 4096:
                return None
            path = Path(value)
            directories.append(path if path.is_absolute() else base / path)
        path = directories[0] if directories else base
        if any(directory != path for directory in directories) or path.resolve(strict=True) != path:
            return None
        if not path.is_relative_to(root) or workspace_policy(connection, path) != policy:
            return None
        _, cd = recognize_scoped(tool_input.get("command"))
        if cd is not None:
            change = Path(cd)
            path = change if change.is_absolute() else path / change
            if (path.resolve(strict=True) != path or not path.is_relative_to(root)
                    or workspace_policy(connection, path) != policy):
                return None
        relative = path.relative_to(root).as_posix()
        if relative != "." and (len(relative) > 160 or _WORKDIR_SENSITIVE.search(relative)
                or any(not _WORKDIR_SEGMENT.fullmatch(part) or part in ("node_modules", "vendor", "dist")
                       for part in relative.split("/"))):
            return None
        return relative
    except (TypeError, ValueError, OSError, RuntimeError):
        return None


def _config_fingerprint(scope, key):
    directory = os.open(scope, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        current = scope.stat()
        if scope.resolve(strict=True) != scope or (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError("workspace_drift")
        values = []
        for name in _CONFIG_FILES:
            try:
                descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            except FileNotFoundError:
                values.append([name, None])
                continue
            with os.fdopen(descriptor, "rb") as stream:
                file_info = os.fstat(stream.fileno())
                if not stat.S_ISREG(file_info.st_mode) or file_info.st_size > 1024 * 1024:
                    raise ValueError("invalid_config")
                raw = stream.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise ValueError("invalid_config")
                values.append([name, hashlib.sha256(raw).hexdigest()])
        return reference(key, "once-procedure-config-v1", values)
    finally:
        os.close(directory)


def _fingerprint(policy, key, workdir="."):
    root = Path(policy.scope)
    fingerprint = _config_fingerprint(root, key)
    if workdir == ".":
        return fingerprint
    target = root / workdir
    if not target.is_relative_to(root) or target.resolve(strict=True) != target:
        raise ValueError("workspace_drift")
    directories = []
    ancestor = root
    for part in target.relative_to(root).parts:
        ancestor = ancestor / part
        directories.append([ancestor.relative_to(root).as_posix(), _config_fingerprint(ancestor, key)])
    return reference(key, "once-procedure-module-v1", fingerprint, directories)


def _policy(connection, workspace):
    policy = workspace_policy(connection, workspace)
    return policy if policy is not None and policy.mode == "evidence" else None


def _view(row):
    codes = json.loads(row["steps_json"])
    refs = json.loads(row["step_refs_json"])
    if (type(codes) is not list or not 1 <= len(codes) <= MAX_STEPS
            or any(type(code) is not str or code not in BY_CODE or BY_CODE[code][1] != row["kind"] for code in codes)
            or type(refs) is not list or len(refs) != len(codes) or not all(valid_reference(ref) for ref in refs)):
        raise ValueError("invalid_procedure")
    return {"kind": row["kind"], "state": row["state"], "source": row["source"],
            "source_host": row["source_host"], "steps": [{"argv": list(BY_CODE[code][0])} for code in codes],
            "evidence_refs": refs + [row["source_event_ref"]],
            "observations": row["observations"], "revision": row["revision"], "last_seen": row["last_seen"]}


def _sources_present(connection, row):
    refs = _view(row)["evidence_refs"]
    return all(connection.execute("SELECT 1 FROM events WHERE project_id = ? AND event_id = ? AND source = 'live'",
                                  (row["project_id"], ref)).fetchone() is not None for ref in refs)


class ProcedureService:
    def __init__(self, store):
        self.store = store

    def observe_in_transaction(self, connection, policy, key, event, payload, turn_ref, workspace, now):
        if not policy.can_learn or payload.get("tool_name") != "Bash":
            return
        tool_input = payload.get("tool_input")
        workdir = tool_workdir(connection, policy, workspace, tool_input)
        if workdir is None:
            return
        spec, _ = recognize_scoped(tool_input.get("command"))
        if spec is None:
            return
        tool_id = payload.get("tool_use_id")
        if type(tool_id) is not str or not 0 < len(tool_id) <= 256:
            return
        code, _, report = spec
        result = outcome(event["host"], payload["hook_event_name"], payload.get("tool_response"), report)
        try:
            fingerprint = _fingerprint(policy, key, workdir)
            tool_ref = reference(key, "once-procedure-tool-v1", event["session_ref"], turn_ref, tool_id)
        except (OSError, ValueError):
            return
        project = policy.project_id
        connection.execute("DELETE FROM procedure_observations WHERE project_id = ? AND observed_at < ?",
                           (project, timestamp(now - OBSERVATION_TTL)))
        count = connection.execute("SELECT count(*) FROM procedure_observations WHERE project_id = ?", (project,)).fetchone()[0]
        if count >= MAX_OBSERVATIONS:
            return
        connection.execute("""INSERT INTO procedure_observations VALUES (?,?,?,?,?,?,?,?,?,?,?)
                              ON CONFLICT DO NOTHING""",
                           (project, event["event_id"], event["session_ref"], turn_ref, tool_ref, code,
                            result, fingerprint, policy.consent_version, timestamp(now), workdir))

    def finish_in_transaction(self, connection, policy, key, event, turn_ref, payload, now):
        project, session = policy.project_id, event["session_ref"]
        observations = list(connection.execute("""SELECT o.*, e.sequence, e.host FROM procedure_observations o
            JOIN events e ON e.project_id = o.project_id AND e.event_id = o.event_id
            WHERE o.project_id = ? AND o.session_ref = ? AND e.sequence < ? AND e.source = 'live' ORDER BY e.sequence""",
            (project, session, event["sequence"])))
        connection.execute("DELETE FROM procedure_observations WHERE project_id = ? AND session_ref = ?", (project, session))
        if not observations or payload.get("stop_hook_active") is True:
            return
        boundary = connection.execute("""SELECT coalesce(max(sequence),0) FROM events WHERE project_id = ?
              AND session_ref = ? AND sequence < ? AND kind = 'checkpoint'""",
              (project, session, event["sequence"])).fetchone()[0]
        requests = list(connection.execute("""SELECT sequence, received_at FROM events WHERE project_id = ? AND session_ref = ?
                   AND sequence > ? AND sequence < ? AND kind = 'request'""",
                   (project, session, boundary, event["sequence"])))
        if len(requests) != 1:
            return
        if (connection.execute("SELECT 1 FROM capture_gaps WHERE project_id = ? AND session_ref = ?", (project, session)).fetchone()
                or EventQueue(self.store).capture_loss(project, key_ref=policy.key_ref).blocks(requests[0]["received_at"])):
            return
        try:
            fingerprint = _fingerprint(policy, key)
        except (OSError, ValueError):
            return
        groups = {}
        for row in observations:
            if (row["sequence"] <= requests[0]["sequence"] or row["consent_version"] != policy.consent_version
                    or row["turn_ref"] != turn_ref or row["fingerprint"] != fingerprint
                    or row["observed_at"] < timestamp(now - OBSERVATION_TTL)):
                continue
            if row["step_id"] not in BY_CODE:
                continue
            kind = BY_CODE[row["step_id"]][1]
            groups.setdefault(kind, {})[row["step_id"]] = row
        for kind, steps in groups.items():
            if not 1 <= len(steps) <= MAX_STEPS or any(row["outcome"] not in _SUCCEEDED for row in steps.values()):
                if any(row["outcome"] == "failed" for row in steps.values()):
                    connection.execute("""UPDATE procedures SET state = 'stale', revision = revision + 1
                         WHERE project_id = ? AND kind = ? AND state = 'ready' AND fingerprint = ?""",
                         (project, kind, fingerprint))
                continue
            ordered = sorted(steps.values(), key=lambda row: row["sequence"])
            source = "reported_success" if any(row["outcome"] == "reported_success" for row in ordered) else "host_success"
            connection.execute("""INSERT INTO procedures VALUES (?,?,?,?,?,?,'ready',1,1,?,?,?)
              ON CONFLICT(project_id,kind) DO UPDATE SET steps_json = excluded.steps_json,
              step_refs_json = excluded.step_refs_json,
              fingerprint = excluded.fingerprint, source = excluded.source,
              state = CASE WHEN procedures.state = 'paused' THEN 'paused' ELSE 'ready' END,
              observations = procedures.observations + 1, revision = procedures.revision + 1,
              source_host = excluded.source_host, source_event_ref = excluded.source_event_ref, last_seen = excluded.last_seen""",
              (project, kind, json.dumps([row["step_id"] for row in ordered]),
               json.dumps([row["event_id"] for row in ordered]), fingerprint, source,
               event["host"], event["event_id"], timestamp(now)))

    def recall_in_transaction(self, connection, policy, key, query, now):
        kinds, match = recall_kinds(query)
        if not kinds:
            return {"state": "no_match", "procedures": []}
        candidates = []
        for kind in kinds:
            row = connection.execute("""SELECT * FROM procedures WHERE project_id = ? AND kind = ?
                      AND state = 'ready' AND last_seen >= ?""",
                      (policy.project_id, kind, timestamp(now - PROCEDURE_TTL))).fetchone()
            if row:
                candidates.append(row)
        if not candidates:
            return {"state": "no_match", "procedures": []}
        try:
            fingerprint = _fingerprint(policy, key)
        except (OSError, ValueError):
            return {"state": "no_match", "procedures": []}
        result = [_view(row) for row in candidates if row["fingerprint"] == fingerprint and _sources_present(connection, row)]
        return {"state": "matched" if result else "no_match", "project_id": policy.project_id,
                "match": match, "procedures": result}

    def recall(self, *, workspace, query, now=None):
        try:
            with self.store.database.transaction() as connection:
                policy = _policy(connection, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                return self.recall_in_transaction(connection, policy, self.store.keys.read(policy.key_ref), query, utc_time(now))
        except (StoreUnavailable, ValueError, OSError):
            return {"error": "unavailable"}

    def list(self, *, workspace):
        try:
            with self.store.database.transaction() as connection:
                policy = _policy(connection, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                rows = connection.execute("SELECT * FROM procedures WHERE project_id = ? ORDER BY kind", (policy.project_id,))
                return {"state": "indexed", "project_id": policy.project_id, "procedures": [_view(row) for row in rows]}
        except (StoreUnavailable, ValueError, OSError):
            return {"error": "unavailable"}

    def set_enabled(self, *, workspace, kind, enabled, expected_revision, now=None):
        if kind not in KINDS or type(enabled) is not bool or type(expected_revision) is not int or expected_revision < 1:
            return {"error": "invalid_context"}
        try:
            with self.store.database.transaction(write=True) as connection:
                policy = _policy(connection, workspace)
                if policy is None:
                    return {"error": "not_authorized"}
                row = connection.execute("SELECT * FROM procedures WHERE project_id = ? AND kind = ?", (policy.project_id, kind)).fetchone()
                if row is None:
                    return {"error": "unknown_procedure"}
                if row["revision"] != expected_revision:
                    return {"error": "conflict"}
                if not enabled and row["state"] == "stale":
                    return {"state": "stale", "kind": kind, "revision": expected_revision}
                if enabled and (row["fingerprint"] != _fingerprint(policy, self.store.keys.read(policy.key_ref))
                                or row["last_seen"] < timestamp(utc_time(now) - PROCEDURE_TTL)
                                or row["state"] == "stale" or not _sources_present(connection, row)):
                    return {"error": "stale_procedure"}
                state = "ready" if enabled else "paused"
                connection.execute("UPDATE procedures SET state = ?, revision = revision + 1 WHERE project_id = ? AND kind = ?",
                                   (state, policy.project_id, kind))
                return {"state": state, "kind": kind, "revision": expected_revision + 1}
        except (StoreUnavailable, ValueError, OSError):
            return {"error": "unavailable"}

"""SQLite 连接、迁移和事务。"""

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3


class StoreUnavailable(Exception):
    def __init__(self):
        super().__init__("unavailable")


_MIGRATIONS = (
    (
        """CREATE TABLE projects (
            project_id TEXT PRIMARY KEY,
            scope TEXT NOT NULL UNIQUE,
            mode TEXT NOT NULL CHECK (mode IN ('off', 'metadata', 'evidence')),
            consent_version INTEGER NOT NULL CHECK (consent_version > 0),
            key_ref TEXT NOT NULL UNIQUE,
            paused INTEGER NOT NULL CHECK (paused IN (0, 1))
        )""",
        """CREATE TABLE events (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            schema_version INTEGER NOT NULL CHECK (schema_version = 1),
            host TEXT NOT NULL,
            session_ref TEXT NOT NULL,
            event_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('request', 'tool_finished', 'checkpoint')),
            tool TEXT,
            status TEXT NOT NULL CHECK (status = 'observed'),
            source TEXT NOT NULL CHECK (source IN ('live', 'history', 'replay')),
            received_at TEXT NOT NULL,
            UNIQUE (project_id, event_id),
            CHECK ((kind = 'tool_finished' AND tool IS NOT NULL AND tool IN ('shell', 'patch', 'other'))
                   OR (kind != 'tool_finished' AND tool IS NULL))
        )""",
        "CREATE INDEX events_by_session ON events(project_id, session_ref, sequence)",
    ),
    (
        """CREATE TABLE pending_events (
            queue_id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            event_id TEXT NOT NULL,
            session_ref TEXT NOT NULL,
            delivery_id TEXT NOT NULL,
            consent_version INTEGER NOT NULL,
            normalized TEXT NOT NULL,
            received_at TEXT NOT NULL,
            UNIQUE (project_id, event_id),
            UNIQUE (project_id, delivery_id)
        )""",
        """CREATE TABLE capture_gaps (
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            session_ref TEXT NOT NULL,
            reason TEXT NOT NULL,
            count INTEGER NOT NULL CHECK (count > 0),
            last_at TEXT NOT NULL,
            PRIMARY KEY (project_id, session_ref, reason)
        )""",
    ),
    (
        """CREATE TABLE history_imports (
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            export_ref TEXT NOT NULL,
            rejected_count INTEGER NOT NULL CHECK (rejected_count >= 0),
            incomplete INTEGER NOT NULL CHECK (incomplete IN (0, 1)),
            attempt INTEGER NOT NULL CHECK (attempt > 0),
            updated_at TEXT NOT NULL,
            PRIMARY KEY (project_id, export_ref)
        )""",
    ),
    (
        """CREATE TABLE evidence (
            project_id TEXT NOT NULL,
            evidence_id TEXT NOT NULL,
            event_id TEXT NOT NULL,
            type TEXT NOT NULL,
            sanitized_value TEXT NOT NULL,
            provenance TEXT NOT NULL,
            consent_version INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            PRIMARY KEY (project_id, evidence_id),
            FOREIGN KEY (project_id, event_id) REFERENCES events(project_id, event_id)
        )""",
        "CREATE INDEX evidence_by_event ON evidence(project_id, event_id, expires_at)",
        """CREATE TABLE tasks (
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            task_id TEXT NOT NULL,
            session_ref TEXT NOT NULL,
            intent TEXT,
            state TEXT NOT NULL CHECK (state IN ('collecting', 'incomplete', 'ready_for_review', 'accepted', 'rejected')),
            gaps TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK (revision > 0),
            fingerprint TEXT NOT NULL,
            PRIMARY KEY (project_id, task_id)
        )""",
        """CREATE TABLE task_events (
            project_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            event_id TEXT NOT NULL,
            PRIMARY KEY (project_id, task_id, event_id),
            UNIQUE (project_id, event_id),
            FOREIGN KEY (project_id, task_id) REFERENCES tasks(project_id, task_id) ON DELETE CASCADE,
            FOREIGN KEY (project_id, event_id) REFERENCES events(project_id, event_id)
        )""",
    ),
    (
        """CREATE TABLE capabilities (
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            capability_id TEXT NOT NULL,
            active_version INTEGER,
            state TEXT NOT NULL CHECK (state IN ('draft', 'enabled', 'paused')),
            revision INTEGER NOT NULL CHECK (revision > 0),
            PRIMARY KEY (project_id, capability_id),
            FOREIGN KEY (project_id, capability_id, active_version)
                REFERENCES versions(project_id, capability_id, version) DEFERRABLE INITIALLY DEFERRED
        )""",
        """CREATE TABLE versions (
            project_id TEXT NOT NULL,
            capability_id TEXT NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            parent_version INTEGER,
            candidate_digest TEXT NOT NULL,
            manifest_json TEXT NOT NULL,
            manifest_digest TEXT NOT NULL,
            bundle_json TEXT NOT NULL,
            bundle_digest TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('draft', 'validated', 'rejected')),
            created_at TEXT NOT NULL,
            PRIMARY KEY (project_id, capability_id, version),
            UNIQUE (project_id, capability_id, candidate_digest),
            FOREIGN KEY (project_id, capability_id) REFERENCES capabilities(project_id, capability_id),
            FOREIGN KEY (project_id, capability_id, parent_version) REFERENCES versions(project_id, capability_id, version)
        )""",
        """CREATE TRIGGER immutable_version BEFORE UPDATE OF project_id, capability_id, version, parent_version,
            candidate_digest, manifest_json, manifest_digest, bundle_json, bundle_digest, created_at ON versions
            BEGIN SELECT RAISE(ABORT, 'immutable_version'); END""",
    ),
    (
        """CREATE TABLE validation_runs (
            validation_id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            capability_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            manifest_digest TEXT NOT NULL,
            suite_digest TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK (outcome IN ('passed', 'failed')),
            checked_at TEXT NOT NULL,
            UNIQUE (project_id, capability_id, version, validation_id),
            FOREIGN KEY (project_id, capability_id, version) REFERENCES versions(project_id, capability_id, version)
        )""",
        """CREATE TABLE validations (
            project_id TEXT NOT NULL,
            capability_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            validation_id INTEGER NOT NULL,
            case_id TEXT NOT NULL,
            position INTEGER NOT NULL,
            category TEXT NOT NULL,
            fixture_digest TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK (outcome IN ('passed', 'failed')),
            reason TEXT NOT NULL,
            duration_ms INTEGER NOT NULL CHECK (duration_ms >= 0),
            PRIMARY KEY (project_id, capability_id, version, validation_id, case_id),
            UNIQUE (validation_id, position),
            FOREIGN KEY (project_id, capability_id, version, validation_id)
                 REFERENCES validation_runs(project_id, capability_id, version, validation_id)
        )""",
    ),
    (
        """CREATE TABLE execution_grants (
            project_id TEXT NOT NULL, capability_id TEXT NOT NULL, version INTEGER NOT NULL,
            manifest_digest TEXT NOT NULL, enabled INTEGER NOT NULL CHECK (enabled IN (0,1)),
            revision INTEGER NOT NULL CHECK (revision > 0),
            PRIMARY KEY (project_id, capability_id, version),
            FOREIGN KEY (project_id, capability_id, version) REFERENCES versions(project_id, capability_id, version)
        )""",
        """CREATE TABLE runs (
            project_id TEXT NOT NULL, run_id TEXT NOT NULL, request_ref TEXT NOT NULL,
            capability_id TEXT NOT NULL, version INTEGER NOT NULL, manifest_digest TEXT NOT NULL,
            input_digest TEXT NOT NULL, consent_version INTEGER NOT NULL, grant_revision INTEGER,
            before_file_digest TEXT NOT NULL, after_file_digest TEXT NOT NULL,
            before_digest TEXT NOT NULL, after_digest TEXT NOT NULL,
            flag_key TEXT NOT NULL, flag_value INTEGER NOT NULL CHECK (flag_value IN (0,1)), source TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('planned','confirmed','applying','succeeded','stale','unknown')),
            reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY (project_id, run_id), UNIQUE (project_id, request_ref),
            FOREIGN KEY (project_id, capability_id, version) REFERENCES versions(project_id, capability_id, version)
        )""",
        """CREATE TABLE run_steps (
            project_id TEXT NOT NULL, run_id TEXT NOT NULL, step TEXT NOT NULL,
            outcome TEXT NOT NULL, result_digest TEXT, recorded_at TEXT NOT NULL,
            PRIMARY KEY (project_id, run_id, step),
            FOREIGN KEY (project_id, run_id) REFERENCES runs(project_id, run_id)
        )""",
    ),
    (
        """CREATE TABLE corrections (
            project_id TEXT NOT NULL, correction_id TEXT NOT NULL, capability_id TEXT NOT NULL,
            old_version INTEGER NOT NULL, module TEXT NOT NULL, old_source_ref TEXT NOT NULL,
            replacement_ref TEXT NOT NULL, candidate_version INTEGER,
            state TEXT NOT NULL CHECK (state IN ('pending','applied')), created_at TEXT NOT NULL,
            PRIMARY KEY (project_id, correction_id), UNIQUE (project_id, capability_id, old_source_ref),
            FOREIGN KEY (project_id, capability_id, old_version) REFERENCES versions(project_id, capability_id, version),
            FOREIGN KEY (project_id, capability_id, candidate_version) REFERENCES versions(project_id, capability_id, version)
        )""",
    ),
    (
        """CREATE TABLE schedules (
            project_id TEXT NOT NULL REFERENCES projects(project_id), schedule_id TEXT NOT NULL,
            host TEXT NOT NULL CHECK (host IN ('codex','claude-code')),
            trigger_kind TEXT NOT NULL CHECK (trigger_kind IN ('timer','event')), next_at TEXT,
            interval_seconds INTEGER, ttl_seconds INTEGER NOT NULL CHECK (ttl_seconds > 0),
            task_kind TEXT NOT NULL CHECK (task_kind IN ('review_tasks','reuse_flag')),
            task_json TEXT NOT NULL, config_digest TEXT NOT NULL, input_digest TEXT, capability_id TEXT, version INTEGER, manifest_digest TEXT,
            consent_version INTEGER NOT NULL, enabled INTEGER NOT NULL CHECK (enabled IN (0,1)),
            revision INTEGER NOT NULL CHECK (revision > 0), skipped INTEGER NOT NULL CHECK (skipped >= 0),
            disabled_reason TEXT, created_at TEXT NOT NULL,
            PRIMARY KEY (project_id, schedule_id),
            FOREIGN KEY (project_id, capability_id, version) REFERENCES versions(project_id, capability_id, version)
        )""",
        """CREATE TABLE scheduled_tasks (
            project_id TEXT NOT NULL, task_id TEXT NOT NULL, schedule_id TEXT NOT NULL,
            occurrence_ref TEXT NOT NULL, request_ref TEXT NOT NULL,
            schedule_revision INTEGER NOT NULL, consent_version INTEGER NOT NULL, host TEXT NOT NULL,
            due_at TEXT NOT NULL, expires_at TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('pending','claimed','completed','expired','cancelled','unknown')),
            claim_ref TEXT, lease_until TEXT, outcome TEXT, run_id TEXT, reason TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY (project_id, task_id), UNIQUE (project_id, schedule_id, occurrence_ref),
            UNIQUE (project_id, request_ref),
            FOREIGN KEY (project_id, schedule_id) REFERENCES schedules(project_id, schedule_id),
            FOREIGN KEY (project_id, run_id) REFERENCES runs(project_id, run_id)
        )""",
        "CREATE INDEX schedules_due ON schedules(enabled, next_at)",
        "CREATE INDEX scheduled_inbox ON scheduled_tasks(project_id, host, state, due_at)",
        """CREATE TABLE retired_keys (
            project_id TEXT NOT NULL REFERENCES projects(project_id),
            key_ref TEXT NOT NULL UNIQUE, retired_at TEXT NOT NULL,
            PRIMARY KEY (project_id, key_ref)
        )""",
    ),
    (
        """CREATE TABLE daily_projects (
            project_id TEXT PRIMARY KEY REFERENCES projects(project_id),
            enabled_at TEXT NOT NULL,
            offered_version INTEGER NOT NULL DEFAULT 0 CHECK (offered_version >= 0)
        )""",
        """CREATE TABLE daily_turns (
            project_id TEXT PRIMARY KEY REFERENCES daily_projects(project_id) ON DELETE CASCADE,
            session_ref TEXT NOT NULL, request_event_id TEXT NOT NULL, turn_ref TEXT,
            consent_version INTEGER NOT NULL,
            requested_key_ref TEXT NOT NULL, module TEXT NOT NULL,
            declared_default INTEGER CHECK (declared_default IN (0,1)),
            baseline_digest TEXT NOT NULL, started_at TEXT NOT NULL,
            FOREIGN KEY (project_id, request_event_id) REFERENCES events(project_id, event_id) ON DELETE CASCADE
        )""",
    ),
    (
        """CREATE TABLE procedure_observations (
            project_id TEXT NOT NULL REFERENCES daily_projects(project_id) ON DELETE CASCADE,
            event_id TEXT NOT NULL, session_ref TEXT NOT NULL, turn_ref TEXT, tool_ref TEXT NOT NULL,
            step_id TEXT NOT NULL, outcome TEXT NOT NULL CHECK (outcome IN ('host_success','reported_success','failed','unknown')),
            fingerprint TEXT NOT NULL, consent_version INTEGER NOT NULL, observed_at TEXT NOT NULL,
            PRIMARY KEY(project_id,event_id), UNIQUE(project_id,tool_ref)
        )""",
        """CREATE TABLE procedures (
            project_id TEXT NOT NULL REFERENCES projects(project_id), kind TEXT NOT NULL,
            steps_json TEXT NOT NULL, step_refs_json TEXT NOT NULL, fingerprint TEXT NOT NULL,
            source TEXT NOT NULL CHECK (source IN ('host_success','reported_success')),
            state TEXT NOT NULL CHECK (state IN ('ready','paused','stale')),
            observations INTEGER NOT NULL CHECK (observations > 0), revision INTEGER NOT NULL CHECK (revision > 0),
            source_host TEXT NOT NULL, source_event_ref TEXT NOT NULL, last_seen TEXT NOT NULL,
            PRIMARY KEY(project_id,kind)
        )""",
        "CREATE INDEX procedure_observations_session ON procedure_observations(project_id,session_ref)",
    ),
    (
        """CREATE TABLE workflow_turns (
            project_id TEXT NOT NULL REFERENCES daily_projects(project_id) ON DELETE CASCADE,
            request_id TEXT NOT NULL, session_ref TEXT NOT NULL, turn_ref TEXT,
            consent_version INTEGER NOT NULL, intent TEXT NOT NULL,
            correction INTEGER NOT NULL CHECK (correction IN (0,1)),
            started_at TEXT NOT NULL, proposal_json TEXT, proposal_fingerprint TEXT,
            PRIMARY KEY(project_id,request_id), UNIQUE(project_id,session_ref),
            FOREIGN KEY(project_id,request_id) REFERENCES events(project_id,event_id) ON DELETE CASCADE
        )""",
        """CREATE TABLE workflow_observations (
            project_id TEXT NOT NULL, request_id TEXT NOT NULL, event_id TEXT NOT NULL,
            tool_ref TEXT NOT NULL, tool_kind TEXT NOT NULL, failed INTEGER NOT NULL CHECK(failed IN (0,1)),
            PRIMARY KEY(project_id,event_id), UNIQUE(project_id,tool_ref),
            FOREIGN KEY(project_id,request_id) REFERENCES workflow_turns(project_id,request_id) ON DELETE CASCADE
        )""",
        """CREATE TABLE workflows (
            project_id TEXT NOT NULL REFERENCES projects(project_id), workflow_id TEXT NOT NULL,
            proposal_json TEXT NOT NULL, fingerprint TEXT NOT NULL,
            source_host TEXT NOT NULL, request_id TEXT NOT NULL, checkpoint_ref TEXT NOT NULL,
            supersedes TEXT, revision INTEGER NOT NULL CHECK(revision > 0),
            state TEXT NOT NULL CHECK(state IN ('ready','paused')), last_seen TEXT NOT NULL,
            PRIMARY KEY(project_id,workflow_id),
            FOREIGN KEY(project_id,checkpoint_ref) REFERENCES events(project_id,event_id) ON DELETE CASCADE,
            FOREIGN KEY(project_id,request_id) REFERENCES events(project_id,event_id) ON DELETE CASCADE
        )""",
    ),
    (
        """CREATE TABLE workflow_reuse (
            project_id TEXT NOT NULL, request_id TEXT NOT NULL, workflow_id TEXT NOT NULL,
            revision INTEGER NOT NULL, plan_json TEXT,
            PRIMARY KEY(project_id, request_id),
            FOREIGN KEY(project_id, request_id) REFERENCES workflow_turns(project_id, request_id) ON DELETE CASCADE
        )""",
    ),
    (
        """CREATE TABLE workflow_feedback (
            project_id TEXT NOT NULL, request_id TEXT NOT NULL, workflow_id TEXT NOT NULL,
            revision INTEGER NOT NULL, source_host TEXT NOT NULL, outcome TEXT NOT NULL,
            check_event_id TEXT NOT NULL, recorded_at TEXT NOT NULL,
            PRIMARY KEY(project_id, request_id),
            FOREIGN KEY(project_id, request_id) REFERENCES events(project_id, event_id) ON DELETE CASCADE,
            FOREIGN KEY(project_id, check_event_id) REFERENCES events(project_id, event_id) ON DELETE CASCADE
        )""",
        "CREATE INDEX workflow_feedback_revision ON workflow_feedback(project_id,workflow_id,revision,recorded_at)",
        """CREATE TABLE workflow_imports (
            project_id TEXT NOT NULL REFERENCES projects(project_id), draft_id TEXT NOT NULL,
            document TEXT NOT NULL, imported_at TEXT NOT NULL,
            PRIMARY KEY(project_id, draft_id)
        )""",
    ),
    (
        "ALTER TABLE procedure_observations ADD COLUMN workdir TEXT NOT NULL DEFAULT '.'",
    ),
)


SCHEMA_VERSION = len(_MIGRATIONS)


class Database:
    def __init__(self, root: Path, *, timeout: float, create: bool):
        self.path = root / "once.sqlite3"
        self.timeout = timeout
        try:
            if create:
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    pass
                else:
                    os.close(descriptor)
            if self.path.is_symlink() or not self.path.is_file():
                raise StoreUnavailable()
        except OSError:
            raise StoreUnavailable() from None

        with self.transaction(write=create) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION or (not create and version != SCHEMA_VERSION):
                raise StoreUnavailable()
            for index in range(version, SCHEMA_VERSION):
                for statement in _MIGRATIONS[index]:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version = {index + 1}")

    @contextmanager
    def transaction(self, *, write: bool = False, timeout=None):
        connection = None
        try:
            connection = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True,
                                         timeout=self.timeout if timeout is None else timeout, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.commit()
        except (sqlite3.Error, OSError):
            raise StoreUnavailable() from None
        finally:
            if connection is not None:
                connection.close()

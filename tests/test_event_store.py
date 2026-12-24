from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from once.adapters.codex.events import normalize_event
from once.store import EventStore, StoreUnavailable
from once.store.database import _MIGRATIONS


class EventStoreTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.workspace = root / "project"
        self.workspace.mkdir()
        self.other = root / "other"
        self.other.mkdir()
        self.data = root / "data"
        self.store = EventStore(self.data)

    def authorize(self, project_id="demo", workspace=None, **options):
        return self.store.authorize_project(project_id, workspace or self.workspace, **options)

    def event(self, context, delivery="delivery-01", name="UserPromptSubmit"):
        return normalize_event({"hook_event_name": name, "session_id": "PRIVATE_SESSION"},
                               authorized=True, project_id=context.policy.project_id,
                               project_key=context.key, delivery_id=delivery)

    def record(self, event, policy, **kwargs):
        return self.store.record_event(event, project_id=policy.project_id,
                                       consent_version=policy.consent_version, **kwargs)

    def test_migration_reopen_and_foreign_key(self):
        policy = self.authorize()
        reopened = EventStore(self.data)
        self.assertEqual(reopened.get_project("demo"), policy)
        with reopened.database.transaction() as connection:
            self.assertGreaterEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_upgrade_existing_v1_database_preserves_events_and_keys(self):
        policy = self.authorize()
        context = self.store.capture_context("demo", self.workspace)
        event = self.event(context)
        self.record(event, policy)
        legacy = self.data.parent / "legacy-v1"
        legacy.mkdir()
        shutil.copytree(self.data / "keys", legacy / "keys")
        with closing(sqlite3.connect(legacy / "once.sqlite3")) as target:
            for statement in _MIGRATIONS[0]:
                target.execute(statement)
            with self.store.database.transaction() as connection:
                for table in ("projects", "events"):
                    for row in connection.execute(f"SELECT * FROM {table}"):
                        target.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in row)})", tuple(row))
            target.execute("PRAGMA user_version = 1")
            target.commit()
        updated = EventStore(legacy)
        self.assertEqual(updated.capture_context("demo", self.workspace).key, context.key)
        self.assertEqual(updated.list_events("demo")[0]["event_id"], event["event_id"])
        self.assertEqual(updated.record_event(event, project_id="demo", consent_version=1)["state"], "duplicate")
        with updated.database.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], len(_MIGRATIONS))
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_unknown_and_invalid_scope_does_not_create_project(self):
        self.assertIsNone(self.store.capture_context("missing", self.workspace))
        self.assertEqual(self.store.record_event({}, project_id="missing", consent_version=1),
                         {"error": "not_authorized"})
        self.assertEqual(self.store.list_events("missing"), [])
        policy = self.authorize()
        outside_link = self.workspace / "outside-link"
        outside_link.symlink_to(self.other, target_is_directory=True)
        self.assertIsNone(self.store.capture_context("demo", self.other))
        self.assertIsNone(self.store.capture_context("demo", outside_link))
        nested = self.workspace / "nested"
        nested.mkdir()
        self.assertEqual(self.store.capture_context("demo", nested).policy, policy)

    def test_find_context_resolves_the_nearest_scope_without_prefix_matches(self):
        self.authorize()
        sibling = self.workspace.parent / "project-other"
        sibling.mkdir()
        self.assertIsNone(self.store.find_context(sibling))
        child = self.workspace / "module_with%chars"
        child.mkdir()
        nested = child / "src"
        nested.mkdir()
        self.authorize("child", child)
        self.assertEqual(self.store.find_context(nested).policy.project_id, "child")
        self.store.revoke_project("child")
        self.assertIsNone(self.store.find_context(nested))

    def test_scope_cannot_be_rebound_or_shared(self):
        self.authorize()
        with self.assertRaisesRegex(ValueError, "scope_conflict"):
            self.authorize(workspace=self.other)
        with self.assertRaisesRegex(ValueError, "scope_conflict"):
            self.authorize("different")

    def test_key_is_separate_private_and_stable(self):
        policy = self.authorize()
        first = self.store.capture_context("demo", self.workspace)
        second = EventStore(self.data).capture_context("demo", self.workspace)
        self.assertEqual(first.key, second.key)
        self.assertEqual(len(first.key), 32)
        self.assertEqual(len(list((self.data / "keys").iterdir())), 1)
        key_file = next((self.data / "keys").iterdir())
        self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(key_file.read_bytes(), first.key)
        self.assertNotIn(first.key, self.store.database.path.read_bytes())
        self.assertEqual(self.authorize(), policy)

    def test_idempotent_record_and_no_raw_session(self):
        policy = self.authorize()
        context = self.store.capture_context("demo", self.workspace)
        event = self.event(context)
        self.assertEqual(self.record(event, policy)["state"], "recorded")
        self.assertEqual(self.record(event, policy)["state"], "duplicate")
        rows = EventStore(self.data).list_events("demo")
        self.assertEqual(len(rows), 1)
        self.assertEqual({field: rows[0][field] for field in event}, event)
        self.assertEqual(rows[0]["source"], "live")
        self.assertNotIn(b"PRIVATE_SESSION", self.store.database.path.read_bytes())

    def test_cross_project_and_nonminimal_events_are_rejected(self):
        first = self.authorize()
        second = self.authorize("other", self.other)
        first_event = self.event(self.store.capture_context("demo", self.workspace))
        second_event = self.event(self.store.capture_context("other", self.other))
        self.assertNotEqual(first_event["session_ref"], second_event["session_ref"])
        self.assertEqual(self.record(first_event, second), {"error": "invalid_event"})
        for event in (first_event | {"prompt": "PRIVATE_FIXTURE"},
                      first_event | {"status": "success"}, first_event | {"tool": "shell"},
                      first_event | {"schema_version": True}, first_event | {"event_id": "text"}):
            self.assertEqual(self.record(event, first), {"error": "invalid_event"})
        self.record(first_event, first)
        self.record(second_event, second)
        self.assertEqual(len(self.store.list_events("demo")), 1)
        self.assertEqual(len(self.store.list_events("other")), 1)
        self.assertEqual(self.store.list_events("other")[0]["project_id"], "other")

    def test_pause_revoke_and_stale_consent(self):
        policy = self.authorize()
        event = self.event(self.store.capture_context("demo", self.workspace))
        self.store.pause_project("demo")
        self.assertIsNone(self.store.capture_context("demo", self.workspace))
        self.assertEqual(self.record(event, policy), {"error": "not_authorized"})
        resumed = self.store.resume_project("demo")
        self.assertGreater(resumed.consent_version, policy.consent_version)
        self.assertEqual(self.record(event, policy), {"error": "not_authorized"})
        self.assertEqual(self.record(event, resumed)["state"], "recorded")
        revoked = self.store.revoke_project("demo")
        self.assertFalse(revoked.can_collect)
        with self.assertRaisesRegex(ValueError, "not_authorized"):
            self.store.resume_project("demo")
        self.assertIsNone(self.store.capture_context("demo", self.workspace))
        self.assertEqual(self.record(event, resumed), {"error": "not_authorized"})

    def test_evidence_authorization_is_explicit(self):
        policy = self.authorize()
        self.assertTrue(policy.can_collect)
        self.assertFalse(policy.can_learn)
        upgraded = self.authorize(mode="evidence")
        self.assertTrue(upgraded.can_learn)
        self.assertGreater(upgraded.consent_version, policy.consent_version)
        self.assertFalse(self.store.pause_project("demo").can_learn)

    def test_delivery_conflict_preserves_first_record(self):
        policy = self.authorize()
        event = self.event(self.store.capture_context("demo", self.workspace), name="Stop")
        self.record(event, policy)
        changed = event | {"kind": "request"}
        self.assertEqual(self.record(changed, policy), {"error": "event_conflict"})
        self.assertEqual(self.store.list_events("demo")[0]["kind"], "checkpoint")

    def test_concurrent_duplicate_consumers(self):
        policy = self.authorize()
        event = self.event(self.store.capture_context("demo", self.workspace))
        # Exercise serialization here. The explicit short-timeout case is below.
        consumer = EventStore(self.data, timeout=2, create=False)
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(
                lambda _: consumer.record_event(event, project_id="demo", consent_version=policy.consent_version),
                range(8)))
        self.assertCountEqual([result.get("state", result.get("error")) for result in results],
                              ["recorded"] + ["duplicate"] * 7)

    def test_lock_timeout_and_read_only_open(self):
        with self.assertRaises(StoreUnavailable):
            EventStore(self.data / "missing", create=False)
        policy = self.authorize()
        context = self.store.capture_context("demo", self.workspace)
        event = self.event(context)
        short = EventStore(self.data, timeout=0.02, create=False)
        with closing(sqlite3.connect(self.store.database.path, isolation_level=None)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.assertEqual(short.record_event(event, project_id="demo",
                                                consent_version=policy.consent_version),
                             {"error": "unavailable"})
        self.assertEqual(self.record(event, policy)["state"], "recorded")


if __name__ == "__main__":
    unittest.main()

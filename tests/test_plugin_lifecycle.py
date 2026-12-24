import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from once.adapters.installation import build_daily_bundle
from once.adapters.lifecycle import NativePlugin, data_status, prepared_bundle, select_host
from once.store import EventStore
from once.store.health import project_health
from once.store.queue import EventQueue


class PluginLifecycleTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.data = self.root / "data"
        self.bundle = build_daily_bundle(self.root / "bundle", self.data)
        self.commands = []

    def host(self, marketplaces, installed):
        def run(*args):
            self.commands.append(args)
            if args == ("--version",):
                return "codex-cli 0.180.0"
            if args == ("plugin", "marketplace", "list", "--json"):
                return json.dumps({"marketplaces": marketplaces})
            if args == ("plugin", "list", "--json", "--marketplace", "once-local"):
                return json.dumps({"installed": installed})
            raise AssertionError(f"Unexpected mutation: {args}")
        return NativePlugin("codex", "once-local", run)

    def test_same_name_remote_marketplace_is_left_untouched(self):
        host = self.host([{"name": "once-local", "marketplaceSource": {"sourceType": "git"}}], [])
        self.assertEqual(host.install(self.bundle)["error"], "marketplace_conflict")
        self.assertFalse(self.data.exists())

    def test_health_reports_capture_loss_and_retention_without_changing_data(self):
        workspace = self.root / "project"
        workspace.mkdir()
        store = EventStore(self.data)
        policy = store.authorize_project("demo", workspace, mode="evidence", daily=True)
        EventQueue(store).note_unattributed_loss("demo", key_ref=policy.key_ref)
        with store.database.transaction(write=True) as connection:
            connection.execute("INSERT INTO capture_gaps VALUES (?,?,'capture_failed',1,?)",
                               ("demo", "a" * 64, "2026-01-01T00:00:00Z"))
        before = (self.data / "once.sqlite3").read_bytes()
        report = project_health(store, workspace)
        self.assertEqual(report["state"], "attention_required")
        self.assertEqual(report["unattributed_losses"], 1)
        self.assertEqual(report["capture_gaps"], 1)
        self.assertIn("capture_incomplete", report["issues"])
        self.assertEqual((self.data / "once.sqlite3").read_bytes(), before)
        self.assertEqual(data_status(self.data, workspace)["project"]["health"], report)
        store.pause_project("demo")
        self.assertEqual(project_health(store, workspace)["collection"], "paused")

    def test_health_does_not_fall_back_to_parent_of_revoked_child(self):
        store = EventStore(self.data)
        store.authorize_project("parent", self.root, mode="evidence", daily=True)
        child = self.root / "child"
        child.mkdir()
        store.authorize_project("child", child, mode="evidence", daily=True)
        store.revoke_project("child")
        self.assertEqual(project_health(store, child), {"error": "not_authorized"})

    def test_health_distinguishes_empty_and_cross_host_live_capture(self):
        workspace = self.root / "project"
        workspace.mkdir()
        store = EventStore(self.data)
        policy = store.authorize_project("demo", workspace, mode="evidence", daily=True)
        report = project_health(store, workspace)
        self.assertIn("awaiting_first_hook", report["issues"])
        self.assertEqual(report["live_events_by_host"], {"codex": 0, "claude-code": 0})

        event = {"schema_version": 1, "project_id": "demo", "host": "codex", "kind": "request",
                 "event_id": "a" * 64, "session_ref": "b" * 64, "tool": None, "status": "observed"}
        self.assertEqual(store.record_event(event, project_id="demo", consent_version=policy.consent_version,
                                            source="history")["state"], "recorded")
        self.assertIn("awaiting_first_hook", project_health(store, workspace)["issues"])
        live_event = event | {"event_id": "c" * 64, "host": "claude-code"}
        queue = EventQueue(store)
        self.assertEqual(queue.enqueue(live_event, project_id="demo", consent_version=policy.consent_version,
                                       delivery_id="fixture")["state"], "queued")
        self.assertNotIn("awaiting_first_hook", project_health(store, workspace)["issues"])
        self.assertEqual(queue.drain()["recorded"], 1)
        report = project_health(store, workspace)
        self.assertNotIn("awaiting_first_hook", report["issues"])
        self.assertEqual(report["live_events_by_host"], {"codex": 0, "claude-code": 1})

    def test_inactive_collection_does_not_wait_for_first_hook(self):
        store = EventStore(self.data)
        store.authorize_project("demo", self.root, mode="evidence")
        self.assertNotIn("awaiting_first_hook", project_health(store, self.root)["issues"])
        store.authorize_project("demo", self.root, mode="evidence", daily=True)
        store.pause_project("demo")
        self.assertNotIn("awaiting_first_hook", project_health(store, self.root)["issues"])

    def test_repeat_install_and_absent_uninstall_do_not_mutate_host(self):
        source = self.bundle / "codex"
        version = json.loads((self.bundle / "install.json").read_text())["version"]
        host = self.host([{"name": "once-local", "root": str(source),
                           "marketplaceSource": {"sourceType": "local", "source": str(source)}}],
                         [{"pluginId": "once@once-local", "version": version, "enabled": True}])
        self.assertEqual(host.install(self.bundle)["state"], "already_installed")
        self.assertEqual(self.host([], []).uninstall()["state"], "already_uninstalled")

    def test_doctor_is_read_only_and_exposes_project_daily_state(self):
        self.assertEqual(data_status(self.data, self.root)["state"], "not_initialized")
        self.assertFalse(self.data.exists())
        EventStore(self.data).authorize_project("demo", self.root, mode="evidence", daily=True)
        status = data_status(self.data, self.root)
        self.assertEqual(status["state"], "ready")
        self.assertTrue(status["project"]["daily"])
        EventStore(self.data).disable_daily("demo", self.root)
        self.assertFalse(data_status(self.data, self.root)["project"]["daily"])

    def test_doctor_guides_the_selected_host_through_capture_states(self):
        source = self.bundle / "codex"
        host = self.host([{"name": "once-local", "marketplaceSource": {
            "sourceType": "local", "source": str(source)}}],
            [{"pluginId": "once@once-local", "enabled": True}])
        work = self.root / "project"
        work.mkdir()
        self.assertEqual(host.doctor(workspace=work)["capture"]["state"], "project_unregistered")
        store = EventStore(self.data)
        store.authorize_project("demo", work, mode="evidence", daily=True)
        self.assertEqual(host.doctor(workspace=work)["capture"]["state"], "awaiting_first_hook")
        self.assertEqual(host.doctor(self.root / "other", work)["capture"]["state"], "data_directory_mismatch")
        store.pause_project("demo")
        self.assertEqual(host.doctor(workspace=work)["capture"]["state"], "project_inactive")

    def test_doctor_detects_old_schema_and_explicit_migration_preserves_project(self):
        EventStore(self.data).authorize_project("demo", self.root, mode="evidence", daily=True)
        database = self.data / "once.sqlite3"
        connection = sqlite3.connect(database)
        try:
            for table in ("workflow_feedback", "workflow_imports", "workflow_reuse", "workflow_observations", "workflow_turns", "workflows"):
                connection.execute(f"DROP TABLE {table}")
            connection.execute("ALTER TABLE procedure_observations DROP COLUMN workdir")
            connection.execute("PRAGMA user_version = 11")
            connection.commit()
        finally:
            connection.close()
        baseline = database.read_bytes()
        self.assertEqual(data_status(self.data, self.root)["state"], "migration_required")
        self.assertEqual(database.read_bytes(), baseline)
        EventStore(self.data)
        self.assertTrue(data_status(self.data, self.root)["project"]["daily"])

    def test_update_refuses_to_change_bound_data_directory(self):
        source = self.bundle / "codex"
        host = self.host([{"name": "once-local",
                           "marketplaceSource": {"sourceType": "local", "source": str(source)}}], [])
        other = self.root / "other"
        replacement = prepared_bundle(other, "once-local")
        self.assertEqual(host.installed_data_directory(), self.data)
        self.assertEqual(host.install(replacement, update=True)["error"], "data_directory_conflict")
        self.assertFalse(other.exists())

    def test_host_detection_never_installs_into_an_unselected_host(self):
        self.assertEqual(select_host(None, which=lambda name: "/bin/codex" if name == "codex" else None), "codex")
        self.assertEqual(select_host("claude-code", which=lambda name: "/bin/claude"), "claude-code")
        with self.assertRaisesRegex(ValueError, "select_host"):
            select_host(None, which=lambda name: "/bin/" + name)
        with self.assertRaisesRegex(ValueError, "host_not_found"):
            select_host(None, which=lambda name: None)

    def test_install_failure_restores_previous_registration_and_plugin(self):
        old = self.bundle / "codex"
        new = prepared_bundle(self.data, "once-local") / "codex"
        version = json.loads((self.bundle / "install.json").read_text())["version"]
        state = {"source": old, "installed": True}

        def run(*args):
            if args[:3] == ("plugin", "marketplace", "list"):
                markets = [] if state["source"] is None else [{"name": "once-local", "marketplaceSource":
                    {"sourceType": "local", "source": str(state["source"])}}]
                return json.dumps({"marketplaces": markets})
            if args[:2] == ("plugin", "list"):
                return json.dumps({"installed": [{"pluginId": "once@once-local", "enabled": True,
                    "version": version}] if state["installed"] else []})
            if args[:2] == ("plugin", "remove"):
                state["installed"] = False
            elif args[:3] == ("plugin", "marketplace", "remove"):
                state["source"] = None
            elif args[:3] == ("plugin", "marketplace", "add"):
                state["source"] = Path(args[3])
            elif args[:2] == ("plugin", "add"):
                if state["source"] == new:
                    raise ValueError("native_command_failed")
                state["installed"] = True
            else:
                self.fail(str(args))
            return ""

        host = NativePlugin("codex", "once-local", run)
        result = host.install(new.parent, update=True)
        self.assertEqual(result["error"], "native_command_failed")
        self.assertEqual(result["rollback"], "restored")
        self.assertEqual(state, {"source": old, "installed": True})

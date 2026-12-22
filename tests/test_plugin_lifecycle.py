import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from once.adapters.installation import build_daily_bundle
from once.adapters.lifecycle import NativePlugin, data_status, prepared_bundle
from once.store import EventStore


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

    def test_doctor_detects_old_schema_and_explicit_migration_preserves_project(self):
        EventStore(self.data).authorize_project("demo", self.root, mode="evidence", daily=True)
        database = self.data / "once.sqlite3"
        connection = sqlite3.connect(database)
        try:
            for table in ("workflow_feedback", "workflow_imports", "workflow_reuse", "workflow_observations", "workflow_turns", "workflows"):
                connection.execute(f"DROP TABLE {table}")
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

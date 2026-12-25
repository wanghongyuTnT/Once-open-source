import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from once.adapters.installation import build_daily_bundle
from once.store import EventStore


class DailyInstallationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.data = self.root / "shared-data"
        self.bundle = build_daily_bundle(self.root / "bundle", self.data)
        self.codex = self.bundle / "codex" / "plugins" / "once"
        self.claude = self.bundle / "claude" / "plugins" / "once"
        self.env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        for name in ("ONCE_DATA_DIR", "PLUGIN_DATA", "CLAUDE_PLUGIN_DATA"):
            self.env.pop(name, None)

    def call(self, plugin, *arguments, expected_code=0, **env):
        result = subprocess.run([str(plugin / "scripts" / "once"), *arguments],
                                cwd=self.workspace, env=self.env | env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, expected_code, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def test_one_time_project_enable_is_shared_without_environment_or_project_files(self):
        self.assertFalse(self.data.exists())
        self.assertEqual(self.call(self.codex, "project-status", PATH="/usr/bin:/bin")["state"], "unregistered")
        for plugin in (self.codex, self.claude):
            runtime = json.loads((plugin / "once-runtime.json").read_text())
            self.assertEqual(runtime["data_directory"], str(self.data))
            self.assertTrue((plugin / "skills" / "once-project" / "SKILL.md").is_file())
        self.assertEqual(self.call(self.codex, "project-status")["state"], "unregistered")
        self.assertFalse(self.data.exists())
        enabled = self.call(self.codex, "enable-daily", "--workspace", ".", "--mode", "evidence")
        self.assertTrue(enabled["daily"])
        for plugin in (self.codex, self.claude):
            health = self.call(plugin, "project-health")
            self.assertEqual(health["collection"], "active")
            self.assertEqual(health["issues"], ["awaiting_first_hook"])
            self.assertEqual(health["live_events_by_host"], {"codex": 0, "claude-code": 0})
        current = self.call(self.claude, "project-status")
        self.assertEqual(current["project_id"], enabled["project_id"])
        self.assertTrue(current["daily"])
        self.assertEqual(current["mode"], "evidence")
        self.assertEqual(list(self.workspace.iterdir()), [])
        repeated = self.call(self.claude, "enable-daily", "--workspace", ".", "--mode", "evidence")
        self.assertEqual(repeated["project_id"], enabled["project_id"])
        self.assertEqual(repeated["consent_version"], enabled["consent_version"])
        self.call(self.codex, "pause", enabled["project_id"])
        self.assertTrue(self.call(self.claude, "project-status")["paused"])
        self.call(self.claude, "resume", enabled["project_id"])
        self.assertTrue(self.call(self.codex, "project-status")["daily"])
        self.call(self.claude, "disable-daily", enabled["project_id"], "--workspace", ".")
        self.assertFalse(self.call(self.codex, "project-status")["daily"])

    def test_runtime_override_and_catalogs_are_native(self):
        codex_catalog = json.loads((self.bundle / "codex" / ".agents" / "plugins" / "marketplace.json").read_text())
        claude_catalog = json.loads((self.bundle / "claude" / ".claude-plugin" / "marketplace.json").read_text())
        self.assertEqual(codex_catalog["plugins"][0]["source"]["path"], "./plugins/once")
        self.assertEqual(claude_catalog["plugins"][0]["source"], "./plugins/once")
        other = self.root / "override"
        EventStore(other).authorize_project("other", self.workspace)
        result = self.call(self.claude, "project-status", ONCE_DATA_DIR=str(other))
        self.assertEqual(result["project_id"], "other")
        self.assertFalse(self.data.exists())

        with self.assertRaisesRegex(ValueError, "output_exists"):
            build_daily_bundle(self.bundle, self.data)
        with self.assertRaisesRegex(ValueError, "data_directory_overlap"):
            build_daily_bundle(self.root / "bad", self.root / "bad" / "data")

    def test_taught_workflow_skill_matches_the_standalone_skill_in_both_hosts(self):
        source = Path(__file__).resolve().parents[1] / "once" / "skills" / "once-workflow" / "SKILL.md"
        for plugin in (self.codex, self.claude):
            installed = plugin / "skills" / "once-workflow" / "SKILL.md"
            self.assertEqual(installed.read_bytes(), source.read_bytes())

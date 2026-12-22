"""Exercise the generated launchers independently of the source checkout."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from once.adapters.installation import build_daily_bundle
from once.adapters.packaging import PLUGIN_VERSION


class ReleaseBundleTest(unittest.TestCase):
    def test_both_bundled_launchers_share_the_configured_store(self):
        with tempfile.TemporaryDirectory(prefix="once bundle ") as temp:
            root = Path(temp).resolve()
            workspace = root / "demo project"
            workspace.mkdir()
            data = root / "shared data"
            bundle = build_daily_bundle(root / "native bundle", data)

            def call(host, *arguments):
                launcher = bundle / host / "plugins" / "once" / "scripts" / "once"
                result = subprocess.run([str(launcher), *arguments], cwd=workspace,
                                        env={"PATH": "/usr/bin:/bin", "HOME": str(root)},
                                        check=True, capture_output=True, text=True, timeout=20)
                return result.stdout.strip()

            for host in ("codex", "claude"):
                self.assertEqual(call(host, "--version"), f"once {PLUGIN_VERSION}")
            call("codex", "authorize", "demo", "--scope", str(workspace), "--mode", "evidence", "--daily")
            status = json.loads(call("claude", "project-status", "--workspace", str(workspace)))
            self.assertEqual(status["project_id"], "demo")
            self.assertTrue(status["daily"])
            self.assertTrue((data / "once.sqlite3").is_file())

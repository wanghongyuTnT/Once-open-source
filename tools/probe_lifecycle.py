"""Exercise lifecycle commands with real plugin managers in disposable profiles."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from once.adapters.installation import build_daily_bundle
from once.adapters.lifecycle import NativePlugin, data_status, prepared_bundle
from once.adapters.packaging import PLUGIN_VERSION
from once.store import EventStore
from tools.probe_claude import ClaudeProbe
from tools.probe_codex import IsolatedProbe
from tools.probe_daily import DailyClaudeFixture, server


def run(root, model, previous_source=None):
    workspace = root / "work"
    workspace.mkdir()
    data = root / "data"
    previous = root / "previous"
    if previous_source is None:
        historical = "0.7.0"
        with patch("once.adapters.installation.PLUGIN_VERSION", historical), patch(
                "once.adapters.codex.plugin.PLUGIN_VERSION", historical), patch(
                "once.adapters.claude.plugin.PLUGIN_VERSION", historical):
            build_daily_bundle(previous, data)
        EventStore(data).authorize_project("demo", workspace, mode="evidence", daily=True)
    else:
        def previous_cli(*args):
            subprocess.run([sys.executable, "-I", "-B", "-c",
                            "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
                            "runpy.run_module('once',run_name='__main__')",
                            str(previous_source), *args], cwd=previous_source, check=True, capture_output=True)

        previous_cli("build-daily-bundle", str(previous), "--shared-data-dir", str(data))
        previous_cli("--data-dir", str(data), "authorize", "demo", "--scope", str(workspace),
                     "--mode", "evidence", "--daily")
        historical = json.loads((previous / "install.json").read_text())["version"]
        assert historical != PLUGIN_VERSION
    bundle = prepared_bundle(data, "once-local")
    db = data / "once.sqlite3"

    codex_root, claude_root = root / "codex-host", root / "claude-host"
    codex_root.mkdir()
    claude_root.mkdir()
    codex = IsolatedProbe(codex_root, shutil.which("codex"), model.server_port)
    codex.workspace = workspace
    claude = ClaudeProbe(claude_root, model)
    claude.env.pop("ONCE_DATA_DIR", None)
    codex_probe = NativePlugin("codex", "once-local", codex.run)
    claude_probe = NativePlugin("claude-code", "once-local", lambda *args: claude.run(list(args), workspace))
    results = {}
    migration = None
    if data_status(data)["state"] == "migration_required":
        codex_probe._market_add(previous / codex_probe.folder)
        codex_probe._plugin_add()
        backup = root / "migration-backup"
        assert codex_probe.install(bundle, update=True)["error"] == "migration_required"
        old_schema = data_status(data)["schema"]
        old = db.read_bytes()
        native_run = codex_probe.run

        def fail_install(*args):
            if args[:2] == ("plugin", "add") and codex_probe._market_source(codex_probe._inventory()[0]) == bundle / "codex":
                raise ValueError("native_command_failed")
            return native_run(*args)

        with patch.object(codex_probe, "run", fail_install):
            failure = codex_probe.install(bundle, update=True, migration_backup=root / "failed-migration-backup")
        assert failure["rollback"] == "restored" and db.read_bytes() == old, failure
        migrated = codex_probe.install(bundle, update=True, migration_backup=backup)
        assert migrated["state"] == "updated", migrated
        assert data_status(backup)["schema"] == old_schema
        assert data_status(data, workspace)["project"]["daily"]
        migration = {"from": old_schema, "to": migrated["schema_version"], "backup_verified": True,
                     "failed_update_preserved_old_schema": True}
        assert codex_probe.uninstall()["state"] == "uninstalled"
    store = EventStore(data, create=False)
    baseline = db.read_bytes()
    for probe in (codex_probe, claude_probe):
        fresh = probe.install(bundle)
        assert fresh["state"] == "installed", fresh
        assert probe.install(bundle)["state"] == "already_installed"
        if probe.codex:
            discovered = codex.hooks()
            own = [hook for hook in discovered if Path(hook["sourcePath"]).is_relative_to(codex.codex_home / "plugins" / "cache" / probe.name / "once")]
            assert len(own) == 3 and all(hook["trustStatus"] == "untrusted" for hook in own), own
        initial = probe.doctor(workspace=workspace)
        assert initial["installation"] == "enabled" and initial["version_matches"], initial
        assert initial["data"]["project"]["daily"], initial
        if not probe.codex:
            _, installed = probe._inventory()
            hook = Path(installed["installPath"]) / "hooks" / "observe.py"
            hook.unlink()
            broken = probe.doctor(workspace=workspace)
            assert broken["capture"]["state"] == "installed_runtime_incomplete", broken
            assert probe.install(bundle)["error"] == "installed_runtime_incomplete"
            result = probe.install(bundle, update=True)
            assert result["state"] == "updated" and hook.is_file(), result
            assert probe.doctor(workspace=workspace)["capture"]["state"] == "awaiting_first_hook"
        assert probe.uninstall()["state"] == "uninstalled"
        assert probe.uninstall()["state"] == "already_uninstalled"

        # Pre-existing native install created by the manual instructions.
        probe._market_add(previous / probe.folder)
        probe._plugin_add()
        old = probe.doctor(workspace=workspace)
        assert old["installed_version"] == historical and not old["version_matches"], old
        assert probe.install(bundle)["error"] == "update_required"
        native_run = probe.run

        def registration_failed(*args):
            if args[:4] == ("plugin", "marketplace", "add", str(bundle / probe.folder)):
                raise ValueError("native_command_failed")
            return native_run(*args)

        with patch.object(probe, "run", registration_failed):
            failure = probe.install(bundle, update=True)
        assert failure == {"error": "native_command_failed", "phase": "register_marketplace", "rollback": "restored"}, failure
        assert probe.doctor()["installed_version"] == historical

        def interrupted(*args):
            if (args[:2] in (("plugin", "add"), ("plugin", "install"))
                    and probe._market_source(probe._inventory()[0]) == bundle / probe.folder):
                raise ValueError("native_command_failed")
            return native_run(*args)

        with patch.object(probe, "run", interrupted):
            failure = probe.install(bundle, update=True)
        assert failure == {"error": "native_command_failed", "phase": "install_plugin", "rollback": "restored"}, failure
        assert probe.doctor()["installed_version"] == historical
        assert probe.installed_data_directory() == data
        updated = probe.install(bundle, update=True)
        assert updated["state"] == "updated", updated
        current = probe.doctor(workspace=workspace)
        assert current["installed_version"] == PLUGIN_VERSION and current["data"]["project"]["daily"], current
        assert probe.install(bundle, update=True)["state"] == "already_installed"
        assert probe.uninstall()["state"] == "uninstalled"
        assert probe.doctor(data, workspace)["installation"] == "not_installed"
        results[probe.host] = {"version": current["host_version"], "installed": True, "retry_idempotent": True,
                               "updated_from": historical, "updated_to": PLUGIN_VERSION, "uninstalled": True,
                               "interrupted_install_retried": True}
    assert db.read_bytes() == baseline and store.project_status(workspace)["daily"]
    store.disable_daily("demo", workspace)
    assert all(not probe.doctor(data, workspace)["data"]["project"]["daily"] for probe in (codex_probe, claude_probe))
    return {"hosts": results, "previous_source": "checkout" if previous_source else "fixture", "migration": migration,
            "shared_database_preserved": True, "codex_hook_review_required": True,
            "project_daily_disable_visible": True}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-source", type=Path, help="Trusted older Once checkout with a compatible schema")
    arguments = parser.parse_args()
    previous_source = arguments.previous_source.resolve(strict=True) if arguments.previous_source else None
    with tempfile.TemporaryDirectory(prefix="once-lifecycle-") as directory, server(DailyClaudeFixture) as model:
        print(json.dumps(run(Path(directory).resolve(), model, previous_source), indent=2))

"""Install and inspect Once through each host's native plugin manager."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess

from once.adapters.installation import build_daily_bundle
from once.adapters.packaging import PLUGIN_VERSION, local_python, validate_marketplace_name
from once.store import EventStore, StoreUnavailable
from once.store.health import project_health
from once.store.backup import backup_data
from once.store.database import Database, SCHEMA_VERSION
from once.store.events import workspace_policy
from once.store.keys import ProjectKeys


def select_host(host, *, which=shutil.which):
    available = [name for name, binary in (("codex", "codex"), ("claude-code", "claude")) if which(binary)]
    if host is not None:
        if host not in available:
            raise ValueError("host_not_found")
        return host
    if len(available) == 1:
        return available[0]
    raise ValueError("select_host" if available else "host_not_found")


def lifecycle_guidance(result):
    suggestions = {
        "host_not_found": "Install Codex CLI or Claude Code CLI and ensure its command is on PATH.",
        "select_host": "Both hosts are available. Select --host codex or --host claude-code.",
        "update_required": "Run update for the same host to replace the existing Once version.",
        "marketplace_conflict": "Inspect the existing marketplace with doctor; choose another --name if needed.",
        "data_directory_conflict": "Keep the data directory reported by doctor or explicitly resolve the existing installation.",
        "data_directory_override": "Use the bound data directory or unset ONCE_DATA_DIR before retrying.",
        "migration_required": "Close the hosts and retry update with --migration-backup PATH (a new private directory).",
        "newer_schema": "Use a Once version that supports the existing data schema.",
        "unavailable": "Check access to the Once data directory and run doctor.",
        "native_command_failed": "Run doctor, resolve the host plugin-manager error and retry.",
        "lifecycle_unavailable": "Check host availability and access to the Once data directory, then retry.",
    }
    if result.get("error"):
        result["next_step"] = suggestions.get(result["error"], "Run doctor for this host before retrying.")
    elif result.get("state") in ("installed", "updated", "already_installed"):
        result["next_step"] = ("Open or restart the selected host, review its plugin permissions, then ask: "
                               "Enable Once for this project with local structured evidence learning.")
    return result


def data_status(directory, workspace=None):
    root = Path(directory).expanduser().resolve()
    database = root / "once.sqlite3"
    expected = SCHEMA_VERSION
    report = {"directory": str(root), "expected_schema": expected}
    if database.is_symlink() or root.exists() and not root.is_dir():
        return report | {"state": "unavailable"}
    if not database.exists():
        return report | {"state": "not_initialized"}
    if not database.is_file():
        return report | {"state": "unavailable"}
    try:
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.25)
        try:
            connection.row_factory = sqlite3.Row
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            state = "ready" if version == expected else "migration_required" if version < expected else "newer_schema"
            report |= {"state": state, "schema": version}
            if state == "ready":
                keys = ProjectKeys(root, create=False)
                if workspace is not None:
                    policy = workspace_policy(connection, workspace)
                    project = {"state": "unregistered"}
                    if policy is not None:
                        daily = connection.execute("SELECT 1 FROM daily_projects WHERE project_id = ?",
                                                   (policy.project_id,)).fetchone()
                        keys.read(policy.key_ref)
                        project = {"state": "registered", "mode": policy.mode,
                                   "paused": policy.paused, "daily": daily is not None}
                        project["counts"] = {table: connection.execute(
                            f"SELECT count(*) FROM {table} WHERE project_id = ?", (policy.project_id,)).fetchone()[0]
                            for table in ("events", "pending_events", "workflows", "procedures")}
                        if policy.mode != "off":
                            project["health"] = project_health(EventStore(root, create=False), workspace)
                    report["project"] = project
        finally:
            connection.close()
        return report
    except (OSError, sqlite3.Error, StoreUnavailable):
        return report | {"state": "unavailable"}


def _object(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("invalid_bundle")
    with path.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("invalid_bundle")
    try:
        item = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError("invalid_bundle") from None
    if type(item) is not dict:
        raise ValueError("invalid_bundle")
    return item


class NativePlugin:
    def __init__(self, host, name, run=None):
        if host not in ("codex", "claude-code"):
            raise ValueError("invalid_host")
        validate_marketplace_name(name)
        self.host, self.name = host, name
        self.plugin = "once@" + name
        self.codex = host == "codex"
        self.folder = "codex" if self.codex else "claude"
        self.catalog = ".agents/plugins" if self.codex else ".claude-plugin"
        self.manifest = ".codex-plugin" if self.codex else ".claude-plugin"
        self.binary = shutil.which(self.folder) if run is None else self.folder
        self.run = run or self._run

    def _run(self, *arguments):
        if self.binary is None:
            raise ValueError("host_not_found")
        result = subprocess.run([self.binary, *arguments], stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=30)
        if result.returncode:
            raise ValueError("native_command_failed")
        return result.stdout

    def _inventory(self):
        try:
            markets = json.loads(self.run("plugin", "marketplace", "list", "--json"))
            options = ("--marketplace", self.name) if self.codex else ()
            plugins = json.loads(self.run("plugin", "list", "--json", *options))
            if self.codex:
                markets, plugins = markets["marketplaces"], plugins["installed"]
            if type(markets) is not list or type(plugins) is not list:
                raise TypeError
            market = next((row for row in markets if row.get("name") == self.name), None)
            selected = [row for row in plugins if row.get("pluginId" if self.codex else "id") == self.plugin]
            if len(selected) > 1:
                raise ValueError("installation_scope_conflict")
            plugin = selected[0] if selected else None
            return market, plugin
        except (AttributeError, KeyError, TypeError, json.JSONDecodeError, RecursionError):
            raise ValueError("invalid_host_inventory") from None

    def _market_source(self, market):
        if market is None:
            return None
        if self.codex:
            source = market.get("marketplaceSource")
            value = source.get("source") if isinstance(source, dict) and source.get("sourceType") == "local" else None
        else:
            value = market.get("path") if market.get("source") == "directory" else None
        if type(value) is not str or not Path(value).is_absolute():
            raise ValueError("marketplace_conflict")
        return Path(value).resolve()

    def _bundle(self, root, *, current=False):
        info = _object(root / "install.json")
        source = root / self.folder
        plugin = source / "plugins" / "once"
        catalog = _object(source / self.catalog / "marketplace.json")
        expected_source = {"source": "local", "path": "./plugins/once"} if self.codex else "./plugins/once"
        entries = catalog.get("plugins")
        manifest = _object(plugin / self.manifest / "plugin.json")
        runtime = _object(plugin / "once-runtime.json")
        version = info.get("version")
        data = info.get("data_directory")
        if (info.get("marketplace") != self.name or catalog.get("name") != self.name
                or not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict)
                or entries[0].get("name") != "once" or entries[0].get("source") != expected_source
                or manifest.get("name") != "once" or not isinstance(version, str)
                or manifest.get("version") != version or current and version != PLUGIN_VERSION
                or type(data) is not str or not Path(data).is_absolute()
                or runtime != {"schema_version": 1, "data_directory": data}):
            raise ValueError("invalid_bundle")
        data = Path(data).resolve()
        if data.is_relative_to(root) or root.is_relative_to(data):
            raise ValueError("data_directory_overlap")
        if current:
            launcher_path = plugin / "scripts" / "once"
            if launcher_path.is_symlink() or not launcher_path.is_file() or not os.access(launcher_path, os.X_OK):
                raise ValueError("invalid_bundle")
            with launcher_path.open(encoding="utf-8") as stream:
                launcher = stream.read(4097)
            if not launcher.startswith("#!/bin/sh\nexec " + local_python() + " -B "):
                raise ValueError("bundle_python_mismatch")
        return source, data, version

    def _owned_source(self, market):
        source = self._market_source(market)
        if source is None:
            return None, None
        try:
            expected, data, _ = self._bundle(source.parent)
        except (OSError, ValueError):
            raise ValueError("marketplace_conflict") from None
        if source != expected:
            raise ValueError("marketplace_conflict")
        return source, data

    def _scope(self, plugin):
        if plugin and not self.codex and plugin.get("scope") != "user":
            raise ValueError("installation_scope_conflict")

    def _market_remove(self):
        scope = () if self.codex else ("--scope", "user")
        self.run("plugin", "marketplace", "remove", self.name, *scope)

    def _plugin_remove(self):
        arguments = ("remove", self.plugin) if self.codex else ("uninstall", self.plugin, "--scope", "user", "--keep-data")
        self.run("plugin", *arguments)

    def _market_add(self, source):
        scope = ("--json",) if self.codex else ("--scope", "user")
        self.run("plugin", "marketplace", "add", str(source), *scope)

    def _plugin_add(self):
        arguments = ("add", self.plugin, "--json") if self.codex else ("install", self.plugin, "--scope", "user")
        self.run("plugin", *arguments)

    def installed_data_directory(self):
        try:
            market, _ = self._inventory()
        except (OSError, subprocess.TimeoutExpired):
            raise ValueError("lifecycle_unavailable") from None
        _, directory = self._owned_source(market)
        return directory

    def _restore_installation(self, source, old_source, old_plugin):
        """Repair only registrations belonging to this installation attempt."""
        try:
            market, plugin = self._inventory()
            current = self._market_source(market)
            if current not in (None, source, old_source):
                return "manual_recovery_required"
            if current == source and source != old_source:
                if plugin:
                    self._scope(plugin)
                    self._plugin_remove()
                self._market_remove()
                current, plugin = None, None
            if current is None and old_source is not None:
                self._market_add(old_source)
            if old_plugin and not plugin:
                if old_plugin.get("enabled") is False:
                    # Reconstructing a disabled registration is host-version dependent.
                    return "manual_recovery_required"
                self._plugin_add()
            market, plugin = self._inventory()
            if self._market_source(market) != old_source or bool(plugin) != bool(old_plugin):
                return "manual_recovery_required"
            if old_plugin and (plugin.get("version"), plugin.get("enabled")) != (old_plugin.get("version"), old_plugin.get("enabled")):
                return "manual_recovery_required"
            return "restored"
        except (ValueError, OSError, subprocess.TimeoutExpired):
            return "manual_recovery_required"

    def install(self, root, *, update=False, migration_backup=None):
        phase = "preflight"
        snapshot = None
        try:
            source, data, version = self._bundle(Path(root).resolve(), current=True)
            market, plugin = self._inventory()
            plugin_before = plugin
            old_source, old_data = self._owned_source(market)
            self._scope(plugin)
            if plugin and old_source is None:
                raise ValueError("marketplace_conflict")
            if old_data is not None and data != old_data:
                raise ValueError("data_directory_conflict")
            if os.environ.get("ONCE_DATA_DIR") and Path(os.environ["ONCE_DATA_DIR"]).expanduser().resolve() != data:
                raise ValueError("data_directory_override")
            if old_source is not None and old_source != source and not update:
                raise ValueError("update_required")
            status = data_status(data)
            migrating = status["state"] == "migration_required" and update and migration_backup is not None
            if status["state"] not in ("ready", "not_initialized") and not migrating:
                raise ValueError(status["state"])
            same = old_source == source and plugin and plugin.get("version") == version and plugin.get("enabled") is True
            if same and not migrating:
                return {"state": "already_installed", "version": version}
            if migrating:
                snapshot = backup_data(data, migration_backup)
                if snapshot.get("error"):
                    raise ValueError(snapshot["error"])
            data.mkdir(mode=0o700, parents=True, exist_ok=True)
            if update and old_source != source and old_source is not None:
                phase = "remove_old_registration"
                if plugin:
                    self._plugin_remove()
                self._market_remove()
            if old_source != source:
                phase = "register_marketplace"
                self._market_add(source)
            if not same:
                phase = "install_plugin"
                if not self.codex and old_source == source and plugin and plugin.get("enabled") is False:
                    self.run("plugin", "enable", self.plugin, "--scope", "user")
                self._plugin_add()
            phase = "verify_installation"
            market, plugin = self._inventory()
            if self._market_source(market) != source or not plugin or plugin.get("version") != version or plugin.get("enabled") is not True:
                raise ValueError("installation_unverified")
            result = {"state": "updated" if update else "installed", "version": version, "restart_required": True}
            if migrating:
                phase = "migrate_data"
                Database(data, timeout=0.25, create=True)
                result |= {"schema_version": SCHEMA_VERSION, "migration_backup": snapshot["directory"]}
            return result
        except ValueError as error:
            result = {"error": str(error), "phase": phase}
        except (OSError, StoreUnavailable, subprocess.TimeoutExpired):
            result = {"error": "lifecycle_unavailable", "phase": phase}
        if phase != "preflight" and source != old_source:
            result["rollback"] = self._restore_installation(source, old_source, plugin_before)
        if snapshot and snapshot.get("state") == "backed_up":
            result["migration_backup"] = snapshot["directory"]
        return result

    def uninstall(self):
        phase = "preflight"
        try:
            market, plugin = self._inventory()
            if market is None and plugin is None:
                return {"state": "already_uninstalled"}
            if market is None:
                raise ValueError("marketplace_conflict")
            self._owned_source(market)
            self._scope(plugin)
            phase = "uninstall_plugin"
            if plugin:
                self._plugin_remove()
            phase = "remove_marketplace"
            self._market_remove()
            phase = "verify_uninstall"
            if self._inventory() != (None, None):
                raise ValueError("uninstall_unverified")
            return {"state": "uninstalled", "restart_required": True}
        except ValueError as error:
            return {"error": str(error), "phase": phase}
        except (OSError, subprocess.TimeoutExpired):
            return {"error": "lifecycle_unavailable", "phase": phase}

    def doctor(self, directory=None, workspace=None):
        report = {"state": "diagnosed", "host": self.host, "plugin": self.plugin,
                  "expected_version": PLUGIN_VERSION}
        override = os.environ.get("ONCE_DATA_DIR")
        bound = None
        try:
            report["host_version"] = self.run("--version").strip()
            market, plugin = self._inventory()
            report["installation"] = ("not_installed" if plugin is None else
                                      "enabled" if plugin.get("enabled") is True else "disabled")
            if plugin:
                report["installed_version"] = plugin.get("version")
                report["version_matches"] = plugin.get("version") == PLUGIN_VERSION
                report["scope"] = plugin.get("scope", "user")
            source, bound = self._owned_source(market)
            if source is not None:
                interpreter = _object(source.parent / "install.json").get("python")
                if isinstance(interpreter, str):
                    path = Path(interpreter)
                    report["bundle_python_available"] = path.is_absolute() and path.is_file() and os.access(path, os.X_OK)
            if self.codex and plugin:
                report["hook_trust"] = "review_in_host"
            if bound is not None and override:
                report["data_override_matches_bundle"] = Path(override).expanduser().resolve() == bound
        except ValueError as error:
            report["host_issue"] = str(error)
        except (OSError, subprocess.TimeoutExpired):
            report["host_issue"] = "lifecycle_unavailable"
        report["data"] = data_status(directory or override or bound or default_data_directory(), workspace)
        return report


def default_data_directory():
    return Path.home() / ".local/share/once/data"


def prepared_bundle(directory, name):
    validate_marketplace_name(name)
    data = Path(directory).expanduser().resolve()
    data_id = hashlib.sha256(os.fsencode(data)).hexdigest()[:16]
    python_id = hashlib.sha256(local_python().encode()).hexdigest()[:12]
    root = data.parent / "once-bundles" / name / data_id / PLUGIN_VERSION / python_id
    if not root.exists():
        try:
            build_daily_bundle(root, data, name=name)
        except FileExistsError:
            # A concurrent build may have claimed the destination.
            raise ValueError("bundle_build_in_progress") from None
    return root

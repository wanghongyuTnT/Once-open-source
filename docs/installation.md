# Installation and everyday use

## Requirements

Python 3.11 or newer, a supported local Codex or Claude Code CLI, and an actual project directory. The bundled runtime currently targets local environments with the filesystem primitives available on macOS and Linux. The optional Claude Code integration probe requires macOS.

## Compatibility

| Layer | Versions and platforms | Validation |
|---|---|---|
| Once core and bundled launchers | Python 3.11 and 3.14 on Ubuntu and macOS | CI runs the offline suite and generated launcher checks |
| Native Codex CLI | 0.180.0 on macOS and Linux arm64 | Isolated installation, upgrade and native Hook recovery |
| Native Claude Code CLI | 2.1.358 on macOS, 2.1.226 on Linux arm64 | Isolated installation, upgrade and native Hook recovery with a local model fixture |

Native tests use disposable profiles and synthetic workspaces. The Linux arm64 results were obtained with Once 0.23.11 in a Debian 12 container. Linux x86_64 and desktop clients still need native verification. Codex was also checked with a signed-in model on a synthetic build task and a follow-up task. Other host versions may differ in their plugin commands or hook handling.

## Install

Download and review the version-pinned `install.sh` from the release tag. Run `sh install.sh --host codex` or `sh install.sh --host claude-code`. The script requires Git and Python 3.11+. It downloads the fixed release and builds a persistent local native bundle. To update, use `sh install.sh update --host codex` with the new release script. The installer can auto-detect a single host. When both are present it requests an explicit choice.

From the Once source checkout, the equivalent commands are:

```bash
python3 -m once install --host codex
python3 -m once install --host claude-code
```

The installer registers a local marketplace and installs `once@once-local` through the native plugin manager. It uses the configured shared data directory or defaults to `$HOME/.local/share/once/data`. Use the global `--data-dir` option before `install` to select a different directory on first install. Versioned source bundles live in `once-bundles` beside the shared data directory. Keep their paths available to the host. Use `--name` for a different local marketplace and repeat it on subsequent commands.

Restart the host. In Codex, review the bundled hooks through the host’s native review flow. If workspace-write mode requires access to Once data, add the exact data directory to the existing writable roots. Claude Code uses its usual plugin and tool permission prompts.

## Build a manual installation bundle

From the repository:

```bash
python3 -m once build-daily-bundle ./dist/once-daily-0.23.13 \
  --shared-data-dir "$HOME/.local/share/once/data"
```

Choose an output directory that does not already exist. The bundle provides native marketplaces for both hosts, an installation guide, and local launchers bound to the Python interpreter used to build the bundle. Rebuild the bundle when moving it to a different machine or changing the interpreter.

Before installation, prepare the selected local directory:

```bash
mkdir -p -m 700 "$HOME/.local/share/once/data"
```

### Codex

```bash
codex plugin marketplace add "$(pwd)/dist/once-daily-0.23.13/codex"
codex plugin add once@once-local
```

Review the bundled hooks through the host's hook review flow and start a new session. If your workspace-write sandbox requires explicit access to the shared data directory, authorize that exact directory in the existing writable roots configuration using its absolute path. Preserve your other permission settings.

### Claude Code

```bash
claude plugin marketplace add "$(pwd)/dist/once-daily-0.23.13/claude"
claude plugin install once@once-local --scope user
```

Follow the native plugin and tool permission prompts and open a new session. Each host manages its own approvals. Both plugins can use the same selected Once data directory.

For host-specific configuration, consult [Codex Hooks](https://learn.chatgpt.com/docs/hooks), [Codex configuration](https://learn.chatgpt.com/docs/config-file/config-reference), and [Claude Code marketplace reference](https://code.claude.com/docs/en/plugins/marketplace-reference).

## Enable a project

In the host, ask to enable Once for the current repository. The bundled `once-project` Skill checks the actual project root and sets up the selected mode:

- **metadata** — minimal event recording and local archiving.
- **evidence** — additionally allows supported workflows to collect limited structured evidence, generate candidates, remember observed check commands and learn host-summarized multi-step workflows.

For manual setup, use the [CLI](usage.md). Existing registered projects must explicitly opt into daily mode. The host continues to handle ordinary development tasks and permission checks.

Once can prepare and validate a capability candidate for a supported successful task. The user explicitly approves activation. Later relevant requests can receive context for the appropriate Skill; actual file writes require the version-specific authorization and per-run confirmation.

## Upgrade from earlier preview versions

Get the [v0.23.13 source](https://github.com/wanghongyuTnT/Once-open-source/releases/tag/v0.23.13) or its version-pinned install script. Close both hosts before updating. Versions 0.11.0 through 0.18.0 use schema 14. Version 0.23.13 uses schema 15. `doctor` reports whether migration is required.

For a schema 14 data directory, choose a **new private backup directory** and run:

```bash
python3 -m once update --host codex --migration-backup "$HOME/once-schema14-backup"
python3 -m once update --host claude-code
```

Use the installed hosts only. The installer snapshots the previous data, verifies the native plugin update, then performs the database migration. With the version-pinned script, the equivalent first command is `sh install.sh update --host codex --migration-backup <new-private-directory>`. If the installation fails before migration, Once attempts to restore the previous plugin registration and keeps the original database. Review its rollback state and run doctor before retrying. For an already-compatible schema, the usual update command is sufficient. Restart the hosts and review their permissions.

Backups contain private project keys and structured local data. Keep them outside repositories and shareable folders.

## Diagnose, update, or uninstall

```bash
python3 -m once doctor --host codex --workspace "$PWD"
python3 -m once update --host codex
python3 -m once uninstall --host codex
```

Substitute `claude-code` for the Claude Code profile. `doctor` reports host and plugin state, data binding, schema compatibility, and whether daily mode is enabled for the workspace. Hook trust is reviewed inside Codex. If the database reports `migration_required`, follow the migration-backup update steps above. The project status includes local event, pending event, workflow and procedure counts plus project health diagnostics for collection gaps, capacity and retention.

Use `doctor --host claude-code --workspace "$PWD"` to identify the current capture state. If it reports `installed_runtime_incomplete`, run `update --host claude-code` with the current installer or source, then restart Claude Code. The update refreshes the installed plugin files and preserves the shared data and project authorization.

Run `update` from the new source checkout. It reuses the registered bundle’s data directory and re-registers the local source. The existing source bundle must still be readable. If a native command fails after registration changes, retry the same update command. Restart the host and review its hooks or permissions after updating. For host CLI details, see [Codex plugins](https://developers.openai.com/codex/plugins) and [Claude Code plugins reference](https://code.claude.com/docs/en/plugins-reference).

To stop daily integration in one project, use the project Skill or `disable-daily`. `uninstall` removes the selected host’s Once plugin and local marketplace and preserves the shared data directory. Restart any running host sessions after removal.

Project data maintenance is explicit. See [privacy and execution boundaries](privacy.md) for retention and forgetting.

## Local backup and recovery

Close the hosts before taking a snapshot. For the bound data directory, run the CLI with its `--data-dir` if it differs from the default:

```bash
python3 -m once backup-data "$HOME/once-private-snapshot"
python3 -m once restore-data "$HOME/once-private-snapshot" "$HOME/once-recovered-data"
```

Both commands require a new destination. Restore pauses all projects and disables previous execution grants and schedules; it does not overwrite the original directory. Review the restored project's scope and authorization before resuming. To switch an installed host to the recovered data directory, uninstall the old plugin registration, install with `--data-dir` pointing to the recovered directory and restart the host. Existing directories and project paths remain under the user's control. Delete obsolete private snapshots separately when forgetting data.

After enabling evidence mode, keep using the original agent for ordinary development. Eligible development requests can carry Once workflow context; the host uses the bundled `once-workflows` Skill when it completes a genuinely reusable task with a supported successful check. No separate conversation is required. The host may make two local CLI calls to read observations and submit the structured summary.

## Verify in an isolated project

```bash
python3 -B -m unittest discover -s tests -v
python3 -B tools/probe_workflows.py
python3 -B tools/probe_workflows.py --paired-pilot
python3 -B tools/probe_lifecycle.py --previous-source /path/to/trusted-0.18.0-source
python3 -B tools/probe_hook_budget.py
```

The workflow probe learns from a synthetic change, recalls it across hosts, corrects it, verifies the reused checks, and records feedback. The lifecycle probe builds the earlier source to exercise native updates, migration backups and rollback. The Hook budget probe invokes bundled Hook subprocesses against synthetic inputs and measures latency and failure handling. The native probes require both host CLIs on macOS.

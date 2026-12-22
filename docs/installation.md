# Installation and everyday use

## Requirements

Python 3.11 or newer, a supported local Codex or Claude Code CLI, and an actual project directory. The bundled runtime currently targets local environments with the filesystem primitives available on macOS and Linux. The optional Claude Code integration probe requires macOS.

## Build native plugins

From the repository:

```bash
python3 -m once build-daily-bundle ./dist/once-daily-0.7.0 \
  --shared-data-dir "$HOME/.local/share/once/data"
```

Choose an output directory that does not already exist. The bundle provides native marketplaces for both hosts, an installation guide, and local launchers bound to the Python interpreter used to build the bundle. Rebuild the bundle when moving it to a different machine or changing the interpreter.

Before installation, prepare the selected local directory:

```bash
mkdir -p -m 700 "$HOME/.local/share/once/data"
```

### Codex

```bash
codex plugin marketplace add "$(pwd)/dist/once-daily-0.7.0/codex"
codex plugin add once@once-local
```

Review the bundled hooks through the host's hook review flow and start a new session. If your workspace-write sandbox requires explicit access to the shared data directory, authorize that exact directory in the existing writable roots configuration using its absolute path. Preserve your other permission settings.

### Claude Code

```bash
claude plugin marketplace add "$(pwd)/dist/once-daily-0.7.0/claude"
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

## Update or disable

To migrate an existing data directory:

```bash
python3 -m once --data-dir "$HOME/.local/share/once/data" migrate
```

Use the host's plugin update and hook review flows, or generate a new local bundle for a new version. To stop daily integration for a project, use the project Skill or `disable-daily` command. To uninstall, use the host's native commands:

```bash
codex plugin remove once@once-local
claude plugin uninstall once@once-local
```

Project data maintenance is explicit. See [privacy and execution boundaries](privacy.md) for retention and forgetting.

After enabling evidence mode, keep using the original agent for ordinary development. Eligible development requests can carry Once workflow context; the host uses the bundled `once-workflows` Skill when it completes a genuinely reusable task with a supported successful check. No separate conversation is required. The host may make two local CLI calls to read observations and submit the structured summary.

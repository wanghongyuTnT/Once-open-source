# Privacy and execution boundaries

## Project authorization

Once checks the actual working directory against explicit project registration. Daily mode is opt-in. The metadata mode records minimal events. The evidence mode permits additional structured observations for supported tasks.

Raw prompts, unfiltered tool inputs and outputs, transcripts, environment credentials, and the original registry contents are excluded from default event persistence. Host-provided raw inputs are processed locally for event normalization or authorized intent matching. Stored project data can include the registered scope, structured evidence, target keys for explicitly planned operations, capability definitions, run records and local HMAC references.

Once does not run a separate hosted model service. The original coding agent retains its model and network configuration; data sent to that host may be processed according to the host's settings and policies.

## Execution gates

Capabilities must pass independent validation and be explicitly activated. A proposed write is bound to its project, active version, input, baseline and expected output. A version-specific write grant and confirmation of the individual run are required. Unknown results are reconciled against actual state.

The current automatic file writer handles a single Boolean addition to `flags.json`. Scope and file identity are checked, and the result is compared with the expected output. Independent simultaneous editors can still race with filesystem replacement, so use controlled workspaces for write-enabled tasks.

## Stored information and maintenance

SQLite and per-project keys are stored locally in the configured data directory. The evidence records carry expiration times. Explicit retention pruning uses a project-level policy; the default event retention window is 30 days. A project can be paused, revoked or forgotten using the CLI. Forgetting requires a current preview ticket, removes known project records and retires its key.

External exports, backups, host-side conversation records and unverified file remnants follow their own retention and ownership rules. Local SQLite cleanup cannot guarantee physical erasure of these external copies.

Never commit local state or generated installation bundles containing a personal data path. Keep the local Once data directory separate from source repositories.

## Testing

Bundled tests and examples use synthetic data and disposable local projects. Native-host probes use mock loopback model responses and isolated configuration. The Codex hook run option is restricted to reviewed synthetic hooks in an isolated test configuration. Everyday plugin installation follows the actual host's native permission and trust process.

## Procedure memory

The bounded check catalog stores normalized command identifiers, classified outcomes, local evidence references, source host, timestamps and a keyed digest of selected project configuration files. Raw prompt text, command strings and tool output are excluded from procedure persistence. Only authorized project-root daily evidence is eligible. Temporary observations have a two-hour lifetime and a project limit of 256 entries. Recall checks current configuration, authorization and source references. Project forgetting removes procedure records. The procedure feature provides advice and leaves command execution to the host's normal permission controls.

## Multi-step workflow memory

A workflow can contain short project topic words, selected preconditions, ordered action categories, existing project-relative file anchors, anonymous event references and normalized catalog-check outcomes. The original host chooses the inspection/edit classifications; a successful check is evidence for that check. Once rejects arbitrary instruction text, absolute or escaping anchors, symlink anchors and obvious sensitive identifiers. A staged summary is eligible only within its original authorized native turn; a complete live checkpoint is required for publication. Open observations are limited to 16 concurrent turns per project, 128 tool observations per turn and two hours. Up to 64 workflows per project can be retained, with a 30-day recall window. Recall also checks source references, scope, configuration and file anchors. Pausing, withdrawing consent, expiration and project forgetting are handled locally. The memory has no command execution capability.

## Module checks and local recovery

Once binds supported checks to an observed project-relative working directory and configuration fingerprints. Independently registered child projects, symlinked or out-of-scope directories, and arbitrary compound shell commands cannot become parent workflow checks.

Explicit local snapshots include the database, project keys and collection-loss markers. Restore creates a new data directory with paused projects, disabled execution grants and schedules, and invalidated open turns. Review consent before resuming. Snapshot directories contain private material; keep them outside shared repositories. Forgetting a project in the live store does not remove separate snapshots.

A revision-bound `workflow-remove` command retires a selected saved workflow and its reuse receipts after the user chooses it. Original project events follow the existing retention and forgetting policy. Future independent successful tasks may learn a new workflow.

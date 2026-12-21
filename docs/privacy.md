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

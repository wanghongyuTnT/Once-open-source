# CLI and usage

The plugin scripts resolve their configured data directory. When running directly from the source repository, use `--data-dir` or the `ONCE_DATA_DIR` environment variable.

## Local example

```bash
DEMO=$(mktemp -d)
mkdir "$DEMO/work"
python3 -m once --data-dir "$DEMO/data" authorize demo \
  --scope "$DEMO/work" --mode evidence --daily
python3 -m once --data-dir "$DEMO/data" project-status --workspace "$DEMO/work"
python3 -m once --data-dir "$DEMO/data" import-history demo \
  examples/history-v1.jsonl --workspace "$DEMO/work"
python3 -m once --data-dir "$DEMO/data" events demo
```

The export is a minimal synthetic fixture. For a complete demonstration of learning, validation, activation, reuse, and correction:

```bash
python3 -B tools/demo_m3.py
```

## Project and capability commands

| Command | Purpose |
|---|---|
| `project-status --workspace <directory>` | Resolve the registered project from the actual directory |
| `enable-daily --workspace <directory> --mode evidence` | Explicitly register the daily integration |
| `disable-daily <project> --workspace <directory>` | Disable daily integration for a project |
| `pause <project>` / `resume <project>` | Control project collection |
| `revoke <project>` | Withdraw project authorization |
| `tasks <project>` | Rebuild and inspect task projections |
| `capabilities <project> --workspace <directory>` | Inspect capability versions |
| `discover <project> --workspace <directory>` | Resolve a structured request against the active capability |
| `get-capability` / `validation-report` | Inspect a selected version and its independent validation |
| `migrate` | Migrate an existing local database |

For command syntax, run `python3 -m once <command> --help`.

## Supported daily workflow

The first runnable workflow uses a project-root JSON registry with a stable layout:

```json
{
  "layout": "flags-v1",
  "flags": {"home.tip": true}
}
```

An example request is “Add a new boolean flag mobile.share with default false.” On a supported observed task, Once compares the actual semantic increment with the captured baseline. An approved and independently validated capability can later provide a match for a new flag. Missing defaults are resolved through the host or explicitly confirmed rules. Existing-key edits and out-of-scope requests are handled through the normal host workflow.

Structured requests to `discover` and `plan-run` use JSON on stdin:

```json
{"intent":"add_boolean_flag","key":"mobile.share","default":false}
```

The execution lifecycle includes `plan-run`, `authorize-write`, `confirm-run`, `apply-run` and `run-status`. Capability activation, version-specific write permission, and individual run confirmation are separate decisions.

## Additional features

The native plugin also provides Skills for structured learning and correction, build failure diagnosis, bug reproduction and review, and local scheduled tasks. Explicit timers and event triggers produce work awaiting the designated host. An optional local console can be opened with `console <project> --workspace <directory>`.

Local maintenance includes `retention-prune`, `cleanup-project`, `forget-preview` and `forget-project`. Review the removal preview before confirming a project forgetting operation.

## Everyday procedure memories

With evidence mode and daily integration enabled, Once observes a fixed catalog of commands for test, lint, typecheck and build workflows. This includes selected common Python, JavaScript, Go, Rust and Gradle checks. Commands with arbitrary arguments, compound shell syntax, background execution or an alternate working directory are skipped.

Once uses completed native turns and success evidence to remember up to four steps per check category. Claude Code can provide a structured host success result. On Codex versions with text-only Bash results, recognizable successful unittest or pytest reports can provide reported success. Unknown outcomes are skipped. An observed failure can invalidate an earlier suggestion.

Applicable memories may automatically appear in later relevant Chinese or English prompts in either host when the project shares one data directory. They are advisory and the agent rechecks the current task and permissions before executing.

| Command | Purpose |
|---|---|
| `procedures --workspace <directory>` | Inspect observed steps, source, state, evidence references and revision |
| `recall <query> --workspace <directory>` | Search applicable project memories |
| `procedure-pause <kind> --workspace <directory> --expected-revision <n>` | Pause suggestions for a category |
| `procedure-resume <kind> --workspace <directory> --expected-revision <n>` | Resume suggestions for a category |

Categories are `test`, `lint`, `typecheck` and `build`. Use the current revision from `procedures`. Availability depends on project authorization, the evidence, recent observation and configuration integrity. Memories expire for recall after 30 days. The bundled `once-procedures` Skill can also inspect and use these suggestions inside the native host.

Run `python3 -B tools/probe_procedures.py` to exercise native two-host recall with disposable projects and local fixture replies.

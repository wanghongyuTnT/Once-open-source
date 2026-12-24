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

Local maintenance includes `retention-prune`, `cleanup-project`, `forget-preview`, `forget-project`, `backup-data` and `restore-data`. See [local backup and recovery](installation.md#local-backup-and-recovery). Review the removal preview before confirming a project forgetting operation.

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

## Multi-step workflows

After enabling project-root daily evidence mode, use everyday requests such as “Fix validation handling” or “修复参数校验”. For eligible requests the hook provides `Once workflow context` and the installed `once-workflows` Skill can summarize the completed work from live observations. The agent should do this only when a successful supported check and reusable development steps are present.

The workflow stores a small set of topics, preconditions, ordered inspect/edit/verify actions and optional existing project-relative file anchors. Inspection and edit classifications are host summaries. Verification steps retain the actual recorded command and outcome. Successful task memories can be recalled in a later relevant Chinese or English coding request. Natural-language recall combines the development intent with topics and ranks the applicable workflows.

| Command | Purpose |
|---|---|
| `workflow-evidence --request-id <ref> --workspace <root>` | Inspect current turn's observed tool references and supported check outcomes |
| `workflow-submit --request-id <ref> --workspace <root>` | Stage a structured JSON summary on stdin; publication requires the complete native checkpoint |
| `workflows --workspace <root>` | List stored work, provenance and revisions |
| `workflow-recall <query> --workspace <root>` | Retrieve applicable advisory workflows |
| `workflow-pause <id> --workspace <root> --expected-revision <n>` | Pause a workflow |
| `workflow-resume <id> --workspace <root> --expected-revision <n>` | Resume a workflow when its evidence is still applicable |
| `workflow-remove <id> --workspace <root> --expected-revision <n>` | Explicitly remove a saved workflow, its reuse receipts and pending selections |

The installed Skill documents the submission schema and accepted preconditions. It requires 1–4 concise topics, 1–4 preconditions, and 2–6 ordered steps containing an edit and ending with a supported successful check. Each step must link to an observed event in the current turn. A same-structure success can refresh the record. To change the remembered steps, explicitly ask the host to correct the workflow and complete a new task with a successful check. The submission includes the existing workflow ID and revision. Once increments the revision after checking the complete turn.

For an actual two-host synthetic example, run:

```bash
python3 -B tools/probe_workflows.py
```

The probe runs three distinct coding tasks, recalls the initial workflow from Codex in Claude Code, then uses the corrected workflow in Codex. Model replies are local fixtures.

## Workflow recall options

```bash
python3 -m once --data-dir "$HOME/.local/share/once/data" workflow-recall "Fix input checking" --workspace "$PWD" --semantic
```

Natural queries first consider explicit compatible project paths, then direct topic coverage, phrase specificity and optional concept coverage. Equally ranked top matches return `ambiguous` with up to three candidates and no automatic reuse plan. An exact workflow ID still retrieves a specific record. When the 64-workflow limit is reached, submissions of new workflows report `workflow_capacity`. Review `workflows` and explicitly remove an unused workflow to make room. Pending new workflows reserve slots. Historical project events follow the established retention and forgetting policy. The native hooks enable the limited local bilingual concept dictionary by default; set `ONCE_LOCAL_SEMANTIC_RECALL=0` to disable it. The manual CLI accepts `--semantic`; explicit corrections use direct topic matches.

Native workflow and check suggestions share a 2,048 UTF-8 byte budget. When a workflow is too large for its 1,536-byte share, the host receives a workflow ID and revision for on-demand lookup. CLI results include full evidence references. Existing project authorization and evidence requirements apply to each lookup.

## Guarded workflow reuse

When the current development request matches a saved workflow, `once-workflows` can plan it before editing. Use the active request ID from the hook and the actual project root with each `workflow-reuse <action> --request-id <ID> --workspace <root>` command.

1. `plan` binds the top match, workflow revision, project root and recorded file anchors to a ticket. Every remembered edit needs a file anchor.
2. `confirm` receives JSON on stdin with the `ticket`, `approved: true` and the complete `preconditions` list. The host verifies the conditions and confirms that the current request authorizes the work. It asks the user when the scope needs clarification. Changed anchors require a new plan.
3. The host makes the authorized edits to the planned files and runs the remembered checks in order and in each recorded `cwd`. `cwd` is relative to the authorized project; omitted cwd means the project root. A check from another module cannot satisfy the recorded verification. The runtime recognizes either the actual tool workdir or a single literal `cd <directory> && <catalog check>`. At the normal end of the turn, Once automatically rechecks the recorded anchors and fresh checks before writing feedback. Optional `verify` takes JSON with `ticket` and returns `checks_verified` for the current state.
4. `cancel` takes JSON with `ticket` and closes the plan. Existing edits stay in the workspace for host and user review. Ending or disabling the turn invalidates its plan.

For older schemas, `doctor` reports whether migration is required. See [versioned upgrade and migration backup](installation.md#upgrade-from-earlier-preview-versions).

## Workflow feedback and portable drafts

Use `workflow-feedback --workspace <root>` to view up to 100 recent check receipts. A complete confirmed reuse turn records a passed check receipt when the final anchors and checks agree. Optional `workflow-reuse verify` previews that result; feedback is finalized at turn end. A complete turn with a confirmed plan can record a failed receipt for an expected check whose last observed attempt failed. Receipts identify the original workflow revision and observed check. Use an explicit correction and a new successful run to revise a workflow.

```bash
python3 -m once --data-dir <data> workflow-export --workspace <source> > drafts.json
python3 -m once --data-dir <data> workflow-import --workspace <target> < drafts.json
python3 -m once --data-dir <data> workflow-drafts --workspace <target>
```

The JSON includes workflow intent, topics, preconditions, and action categories. Review topic words before sharing the file. Import deduplicates within the destination project and stores reviewable drafts. Relearn the workflow using live target-project evidence to make it available for recall. Feedback and drafts expire from views after 30 days. Retention pruning and project forgetting remove local records. Treat external JSON exports as separate files.

Upgrading from 0.9.0 requires `python3 -m once --data-dir <directory> migrate` before updating the host plugin.

## Paired workflow pilot

The paired pilot compares the baseline workflow with Once under the same host version, model and permissions. The synthetic probe uses a local model fixture, resets the workspace before each arm, records elapsed CLI time, and compares the resulting file bytes. It leaves human minutes and dollar cost unknown.

```bash
python3 -B tools/probe_workflows.py --paired-pilot --repetitions 3
python3 -m once workflow-pilot-report --suite suite.json --receipts receipts.json
```

Use the `suite` and `receipts` members from the probe output as separate JSON files to replay the report. A suite uses schema version 1 and case IDs labeled `match` or `silent`. For a production pilot, use `source: pilot` and a de-identified `authorization_ref` checked by the pilot owner. Reserve distinct evaluation tasks that were absent from training. Use the same independent task acceptance checks for both arms and enter their results as `task_passed`.

Record one receipt per case, host and arm. Use `baseline` or `once` for `arm` and provide `host`, `host_version`, `model`, and `permissions` in `controls`. `suggestion` takes `relevant`, `irrelevant`, `none`, or null. `wall_seconds`, `human_minutes`, and `cost` are measured per run, with `cost` in USD. Use null for any unmeasured values. Paired savings use positive cases that both arms passed. The report exposes the number of known observations and planned cases for each metric.

Set `repetitions` in the suite to plan 1–10 paired attempts. In each receipt, `attempt` identifies the repetition and `execution` records `completed`, `timeout`, or `host_error`. Older suites and receipts default to one completed attempt. Timeouts and host errors require `task_passed: false`. Keep `suggestion` null when the host response could not be observed. Repeated synthetic runs measure variability on the same tasks. Use distinct holdouts for a production pilot.

## Prepare an authorized pilot

Copy the [sample manifest template](../examples/pilot/workflow-samples-template.json). Replace the placeholders with an approved authorization reference, de-identified sample IDs, dates, families, and the two hosts’ actual controls. Give near-duplicate tasks the same family. Training dates must precede all holdout dates, and families must stay in one split. The pilot owner checks permission, sample identity and independent acceptance evidence.

```bash
python3 -m once workflow-pilot-prepare --samples samples.json --repetitions 2 > plan.json
python3 -m once workflow-pilot-report --plan plan.json --samples samples.json --receipts receipts.json
```

Run the assignments in the generated order. Copy the `run_id`, `case_id`, `attempt`, `arm`, and `controls` values into each receipt and add the measured fields from the paired pilot format. Keep the original sample manifest for report validation. The report regenerates the plan, checks receipt assignments, and lists missing run IDs. Legacy receipts can still use `--suite`. Keep the plan, sample manifest and any supporting evidence in the approved local trial workspace.

### Record observations one at a time

Use the plan’s `run_id` to record each observation. The command reads `suggestion`, `task_passed`, `wall_seconds`, `human_minutes`, `cost` and optional `execution` from stdin and fills in the assignment fields from the plan. Use the paired pilot format for those values and null for unmeasured metrics.

```bash
python3 -m once workflow-pilot-record --plan plan.json --samples samples.json --receipt-dir receipts --run-id "$RUN_ID" < observation.json
python3 -m once workflow-pilot-report --plan plan.json --samples samples.json --receipt-dir receipts
```

The parent directory must exist. The recorder creates a private receipt directory on first use and binds it to the plan. Identical submissions return `duplicate`, and conflicting submissions fail. You can report before recording or resume reporting at any point. Keep the original manifest and plan with the directory. Batch reports can still read a JSON array through `--receipts`.

### Compare with an ordinary Skill

The [sample manifest template](../examples/pilot/workflow-samples-template.json) includes `arms` and `once_version`. Set the version used in the trial and provide a `skill_ref` in each host's controls. Use the corresponding Skill revision for the `skill` arm, enable Once in the `once` arm and start each run from the same project state. The prior two-arm manifests still work. For a synthetic rehearsal set `source` to `synthetic` and `authorization_ref` to `null`.

Each completed three-arm observation with a known `task_passed` value carries an `acceptance_ref` for an independent test or review. Observations can also include `interventions`, `input_tokens` and `output_tokens`. Keep missing measurements as `null`. Timeouts and host errors count as failed tasks. Store trial receipts and supporting materials locally.

```bash
python3 -m once workflow-pilot-report --plan plan.json --samples samples.json \
  --receipt-dir receipts --costs workflow-costs.json
```

Use the [overhead template](../examples/pilot/workflow-costs-template.json) for one-time setup, maintenance and additional failure recovery minutes for each arm and host. Count each minute once. The report exposes precision and recall, intervention and token totals, cost per passed task, and both comparisons from the same assignments. Relative changes use median durations from matched positive tasks where both arms passed. Net human time includes all planned task outcomes and the measured overhead. The net value is `null` until each task and overhead measurement is present. The unique holdout count counts each case ID once across repetitions.

### Resume a confirmed reuse plan

Retrying the same valid confirmation preserves its original check boundary after edits have begun. `workflow-reuse status` takes the current request ID, workspace and ticket JSON on stdin and returns the plan state and current verification result. It can show a cancelled plan. A verification preview can be cancelled before Stop. A cancelled plan produces no passed feedback. Normal task completion still uses automatic checkpoint verification.

## Inspect remembered experience

Ask the agent “Show my saved Once workflows” or “Once 为什么推荐这条经验？” to inspect saved experience in the current project. The native Skill lists workflows and checks the chosen workflow with `workflow-inspect <workflow_id> --workspace <root>`. The read-only result includes its source, revision, scope, expiry and current eligibility. Queries preserve the original evidence and lifetime. Explicit management questions do not create learning turns or execution plans. Pausing, resuming or removing a workflow requires the user to choose it.

Eligibility can report `available`, `paused`, `expired`, `configuration_changed`, `module_configuration_changed`, `anchor_unavailable`, `module_unavailable` or `source_missing`. The check uses the same eligibility logic as recall. Inspection requires current project evidence authorization and cannot read another project’s workflow.

## Diagnose project learning

Ask “Why has Once not learned anything?” or “Once 学习是否正常？” in the host. Its Skill can run `project-health --workspace <root>`. The read-only result reports active, paused, daily-disabled or metadata-only collection; event and workflow counts; capture gaps and loss markers; the 64-workflow capacity; and old data eligible for the default 30-day maintenance policy. `doctor` includes the same health result.

When Once is active and has yet to record a live Hook, the report can show `awaiting_first_hook`. Review Hook trust in the selected host and verify that the plugin and project use the same data directory. After an ordinary task, compare the selected host’s `live_events_by_host` count. The counts cover locally recorded live events. Imported history and queued events are reported separately.

A healthy report means no listed data issues were detected. It does not assert successful learning or current task correctness. Incomplete historical sessions retain their evidence gaps. Check hook trust and directory access when capture is incomplete. Review and explicitly remove unwanted workflows when capacity is reached; explicitly run retention-prune after reviewing retention needs. Diagnostics never clear gaps, delete data or change project authorization.

### Tool retries and workflow corrections

Codex tool events with session, turn, and tool-use IDs keep a single local event reference across identical retries. New invocations in later turns retain their own evidence. When asking the host to correct a remembered workflow, describe the desired change and continue through the usual check and review. Explicit read-only questions about saved workflows still use workflow inspection.

### Finish learning after a successful check

Codex can receive one reminder after an observed edit and a verified supported check during a learning turn. The native Skill can summarize reusable steps from those observations before the regular reply. Explicit corrections use the current workflow ID and revision with fresh evidence. If a later supported check also passes, it can coexist with the checks required for a reuse receipt. A later failure or workspace change still prevents a passed receipt.

Live-model smoke tests used disposable synthetic projects. Independent task results and Once reuse receipts are measured separately.

Supported Python module checks accept `-B` or the literal `PYTHONDONTWRITEBYTECODE=1` prefix and keep the same verification identity. Other shell prefixes and arbitrary commands stay outside the check catalog.

With semantic matching enabled, a request can also match part of a compound topic when it names an exact saved edit file and has the same development intent. The shared word must occur outside the file path. Complete topic matches take priority and equally ranked candidates remain ambiguous.

### Confirm a prepared plan

When recall returns a complete, unambiguous workflow with a `reuse_ticket`, the host can confirm the prepared plan in one call after reviewing scope, user authorization and the listed preconditions. Submit the ticket, `approved: true`, and the checked preconditions to `workflow-reuse confirm` for the current request. The original `plan` command remains available for a reference-only result or changed files. Confirmation and the final verification still enforce the current project, revision and observed checks.

### Retry a tool delivery or request

A tool event and its local observation commit together. If observation fails, Once rolls back the delivery and records a gap when the local store permits it. A same-turn Codex request retry can recover the original prepared ticket before later tool events, when the current request still selects the same workflow. The host checks approval and preconditions before confirmation as usual.

### Review personal pilot evidence

If you are joining a pilot, confirm the fixed version and a project you are allowed to use with the organizer. Follow the [installation guide](installation.md), start a new host session and enable Once in that project. After your first completed task, record the host and Once versions, OS, installation result, and time spent actively setting up. Use the agent as usual for subsequent tasks and report redacted task IDs and independent checks to the organizer. Use the preview feedback form for product issues and keep pilot records local.

Use the [personal observations template](../examples/pilot/personal-observations-template.json) and record de-identified installation, task and observation dates. `observed_through` is the last day actually observed for that participant. A continued user needs a validated task from the second week. Record natural learning and independent checks in `learning`.

Holdout records can include `scenario` (`feature`, `build`, or `bugfix`), `language` (`zh` or `en`), and `near_miss` (only for an expected silent case). Workflow observations can include `once_events` and `skill_invoked` to audit control isolation. The baseline and ordinary Skill arms require zero Once events. The completed ordinary Skill arm needs observed Skill invocation to count as checked. Older receipts remain readable.

```bash
python3 -m once workflow-pilot-report --plan plan.json --samples samples.json --receipt-dir receipts --costs workflow-costs.json > workflow-report.json
python3 -m once personal-pilot-report --observations personal-observations.json \
  --workflow-report workflow-report.json --release-evidence release-evidence.json
```

To reproduce first capture, learning, reuse and revoked-directory isolation in Claude Code with a local model fixture, run `python3 -B tools/probe_workflows.py --claude-only` on macOS.

Use a path that has yet to be created for an empty receipt ledger. The first `workflow-pilot-record` creates the private directory and binds it to the plan.

The optional release evidence file adds privacy checks and reliability measurements per supported host and platform. Use `null` for observations still pending and a de-identified reference for executed checks. Use `native` for timings from Hooks actually launched by the host and `synthetic` for direct invocations of generated scripts. Run `python3 -B tools/probe_native_reliability.py --host codex` for a Codex-only timing and recovery check with a local model fixture. Omit `--host` to check both CLIs. On Linux, use a disposable Docker container with `--network none`, no host credentials or personal mounts, and the selected CLIs preinstalled. [Release evidence template](../examples/pilot/release-evidence-template.json)

Assign a distinct `acceptance_ref` to each installation receipt and each real task receipt. Use the same receipt reference when correcting or reclassifying an existing observation.

All inputs must use the same authorization reference and Once version. Near-duplicate holdout tasks use the same `family`. The report counts each family once toward the required independent sample count when all its cases have the same expected outcome. For older reports, regenerate the summary from the original plan and receipts. The report keeps missing or synthetic measurements explicit and returns `review_required` when every measured target is met.

### Resume after a transient capture error

New anonymous loss counters track when the last loss occurred. Projects can learn again on a fresh, complete request after the error is resolved. Earlier incomplete observations stay blocked and legacy markers without a reliable boundary keep their conservative handling. Backup and restore preserve the loss boundary.

### Learn directly from a successful check reminder

Codex and Claude Code can receive a `PostToolUse` reminder with the current request ID and two opaque edit and successful-check references. Use the installed Skill to add actual topics, file anchors, resources, and preconditions and submit once with `workflow-submit`. If the turn changes after the reminder, refresh the evidence and run the documented check again. Once validates the proposal before staging and again at the end of the turn. The existing `workflow-evidence` command remains available when fuller context is needed.

Filename tokens do not contribute topic matching. Use the task description to express the related concept and name the affected file when it helps establish scope.

Preview feedback can include the host, version, operating system, a minimal synthetic reproduction and a redacted diagnostic summary. [Feedback form](../.github/ISSUE_TEMPLATE/once-preview.md)

# Once

English | [简体中文](README.zh-CN.md)

[![CI](https://github.com/wanghongyuTnT/Once-open-source/actions/workflows/ci.yml/badge.svg)](https://github.com/wanghongyuTnT/Once-open-source/actions/workflows/ci.yml)

**Local learning and reuse inside Codex and Claude Code.**

Once is a local plugin for everyday coding agents. It observes development in authorized projects, captures reusable experience from verifiable tasks, and supplies relevant workflow context to the host on later requests.

## What it does

- Native Codex and Claude Code plugins with a shared local data directory.
- Project-scoped, opt-in observation and structured evidence.
- Versioned capabilities, independent validation, explicit activation and controlled execution.
- Cross-host discovery and reuse during ordinary conversations.
- Advisory memories for supported test, lint, type-check and build commands.
- Host-assisted multi-step development workflow learning, recall, and explicit correction.
- Local task scheduling, build diagnosis and bug reproduction assistance.

Version 0.23.11 is a public preview. The controlled write example adds a single Boolean flag to the project-root `flags.json`. Check memories use a fixed command catalog with Chinese and English recall. Multi-step workflows cover eligible fixes, features, refactors and code changes through host summaries grounded in observed successful checks. Module checks keep their observed working directory and configuration context. The preview includes local backup, paused recovery, schema-aware native updates and explicit removal of a saved workflow when personal capacity is reached.

## Quick start

Requires Python 3.11+ and a compatible local Codex or Claude Code CLI. The core uses the Python standard library.

```bash
installer=$(mktemp) && curl -fsSLo "$installer" https://raw.githubusercontent.com/wanghongyuTnT/Once-open-source/v0.23.11/install.sh && sh "$installer" --host codex
# For Claude Code, replace codex with claude-code.
```

The version-pinned bootstrap downloads the release source with Git and installs only the selected host. If exactly one supported host is on PATH, `--host` can be omitted. Review the script before running it.

Restart the selected host and review the Codex hooks if applicable. The default shared data directory is `$HOME/.local/share/once/data`. See [installation, updates, and diagnostics](docs/installation.md).

Enable Once explicitly through a normal conversation in the project.

> Enable Once for this project with local structured evidence learning.

Continue asking the agent to develop as usual. Supported tasks can enter observation, verification and candidate generation. After explicit activation, relevant later requests can receive a matching capability and Skill. Controlled writes use host permissions and the separate Once confirmation gates.

Joining a pilot? Follow the [pilot walkthrough](docs/usage.md#review-personal-pilot-evidence).

## Diagnose project learning

Ask “Why has Once not learned anything?” to inspect project collection mode, evidence gaps, capacity and retention needs through the host. The same read-only report is available in doctor or `project-health --workspace <root>`.

## Inspect saved experience

Ask “Show my saved Once workflows” or “Why is this Once workflow unavailable?” in the host. The workflow Skill can explain recorded sources, file scope, expiry and eligibility, then apply an explicitly requested pause, resume or removal.

## Everyday procedure recall

After enabling evidence mode for a project, run a supported check during an ordinary Codex or Claude Code task. On a later relevant request, Once can suggest the observed command steps in either host. The agent checks the current goal, configuration and execution permissions. For example, a successful Python unittest run can be recalled by asking “run the tests”.

```bash
python3 -m once --data-dir "$HOME/.local/share/once/data" procedures --workspace "$PWD"
python3 -m once --data-dir "$HOME/.local/share/once/data" recall "run the tests" --workspace "$PWD"
```

Read [CLI usage](docs/usage.md) for supported behavior and controls. The integration probe has verified both directions on Codex CLI 0.179.0 and Claude Code 2.1.226 with actual synthetic commands and local fixture model replies.

## Learn repeatable development workflows

For an eligible everyday coding request, Once provides the native host with a short workflow context. After the coding task and a supported successful check, the host can invoke the bundled `once-workflows` Skill to summarize observed steps using `workflow-evidence` and `workflow-submit`. A normal turn checkpoint validates the source links and publishes the advisory memory. Relevant later requests can receive the workflow in either host.

```bash
python3 -m once --data-dir "$HOME/.local/share/once/data" workflows --workspace "$PWD"
python3 -m once --data-dir "$HOME/.local/share/once/data" workflow-recall "Fix validation" --workspace "$PWD"
```

The host summarizes inspection and edit steps and selected preconditions. The check retains its observed outcome provenance. The original agent verifies the task and follows its normal permissions. Explicit user corrections can update the same topic with evidence from a new successful task.

The native integration probe verifies four distinct synthetic coding tasks, two-host recall, and use of a corrected workflow. It uses local fixture model replies with actual project file changes and checks. See [usage](docs/usage.md) for the full CLI and limitations.

### Bilingual workflow recall

Natural queries rank matching topics and explicit project paths. Tied top matches do not select an automatic reuse plan. Use `workflow-recall <workflow_id>` for a specific record. The native hooks enable the limited local Chinese and English concept dictionary by default; set `ONCE_LOCAL_SEMANTIC_RECALL=0` to disable it. Manual CLI queries accept `--semantic`. See [workflow recall options](docs/usage.md#workflow-recall-options).

### Reuse a matched workflow

The native `once-workflows` Skill can plan a matched workflow for the current request and check its preconditions before edits. Stop automatically rechecks fresh checks and recorded files. Confirmation can be retried after editing, and `workflow-reuse status` can inspect the current state. A verification preview can still be cancelled before the turn ends. The host edits using its usual permissions. See [guarded workflow reuse](docs/usage.md#guarded-workflow-reuse).

### Review and share workflow experience

Inspect project-local check feedback and export a workflow’s structure as a draft for another project. Imported drafts are available for review and require fresh local evidence before they can become recallable workflows. See [feedback and portable drafts](docs/usage.md#workflow-feedback-and-portable-drafts).

### Run a paired workflow pilot

Run `python3 -B tools/probe_workflows.py --paired-pilot` to observe recall, independent workspace checks, and elapsed CLI time on isolated synthetic tasks. Use `workflow-pilot-report` to summarize your own explicitly authorized receipts. See [paired workflow pilot](docs/usage.md#paired-workflow-pilot).

The authorized workflow trial also supports original host, ordinary Skill, and Once. Its report summarizes accuracy, interventions, time and cost for each host. [Three-arm workflow trial](docs/usage.md#compare-with-an-ordinary-skill)

## Try the project

```bash
python3 -m unittest discover -s tests -v
python3 -m experiments.flag_demo
python3 -B tools/demo_m3.py
python3 -B tools/demo_m5.py
```

The examples and tests use synthetic fixtures and disposable projects. See [Examples](examples/README.md) for native host integration checks.

## Documentation

- [Installation and everyday use](docs/installation.md)
- [CLI and examples](docs/usage.md)
- [Architecture](docs/architecture.md)
- [Privacy and execution boundaries](docs/privacy.md)

## License

[MIT License](LICENSE).

# Once

[![CI](https://github.com/wanghongyuTnT/Once-open-source/actions/workflows/ci.yml/badge.svg)](https://github.com/wanghongyuTnT/Once-open-source/actions/workflows/ci.yml)

**Local learning and reuse inside Codex and Claude Code.**

Once 是一款面向日常编码 Agent 的本地插件。它在已授权的项目中观察开发过程，从可独立校验的任务中提取可复用经验，并在后续符合条件的请求中向宿主提供能力提示。

## What it does

- Native Codex and Claude Code plugins with a shared local data directory.
- Project-scoped, opt-in observation and structured evidence.
- Versioned capabilities, independent validation, explicit activation and controlled execution.
- Cross-host discovery and reuse during ordinary conversations.
- Advisory memories for supported test, lint, type-check and build commands.
- Host-assisted multi-step development workflow learning, recall, and explicit correction.
- Local task scheduling, build diagnosis and bug reproduction assistance.

当前 0.14.0 是公开预览版，自动学习及受控写入的端到端示例覆盖项目根目录 `flags.json` 中单键布尔实验新增。日常工程检查经验支持固定命令目录及相关中英文请求的自动召回。通用多步经验支持修复、实现、重构及代码变更等开发意图，使用宿主归纳与实际成功检查形成项目内建议。

## Quick start

Requires Python 3.11+ and a compatible local Codex or Claude Code CLI. The core uses the Python standard library.

```bash
git clone --branch v0.14.0 --single-branch https://github.com/wanghongyuTnT/Once-open-source.git
cd Once-open-source
python3 -m once --version

python3 -m once install --host codex
# For Claude Code, use: python3 -m once install --host claude-code
```

Restart the selected host and review the Codex hooks if applicable. The default shared data directory is `$HOME/.local/share/once/data`. See [installation, updates, and diagnostics](docs/installation.md).

在项目中通过普通对话明确启用 Once，例如：

> 为这个项目启用 Once，允许本地结构化证据学习。

后续照常向 Agent 提出开发请求。符合已支持工作流的任务会进入本地观察、校验及候选生成流程。用户批准启用候选后，后续同类请求可以收到匹配提示与 Skill 入口。业务写入须经宿主权限与 Once 的独立确认关卡。

## Everyday procedure recall

After enabling evidence mode for a project, run a supported check during an ordinary Codex or Claude Code task. On a later relevant request, Once can suggest the observed command steps in either host. The agent checks the current goal, configuration and execution permissions. For example, a successful Python unittest run can be recalled by asking “运行项目测试” or “run the tests”.

```bash
python3 -m once --data-dir "$HOME/.local/share/once/data" procedures --workspace "$PWD"
python3 -m once --data-dir "$HOME/.local/share/once/data" recall "运行项目测试" --workspace "$PWD"
```

Read [CLI usage](docs/usage.md) for supported behavior and controls. The integration probe has verified both directions on Codex CLI 0.179.0 and Claude Code 2.1.226 with actual synthetic commands and local fixture model replies.

## Learn repeatable development workflows

For an eligible everyday coding request, Once provides the native host with a short workflow context. After the coding task and a supported successful check, the host can invoke the bundled `once-workflows` Skill to summarize observed steps using `workflow-evidence` and `workflow-submit`. A normal turn checkpoint validates the source links and publishes the advisory memory. Relevant later requests can receive the workflow in either host.

```bash
python3 -m once --data-dir "$HOME/.local/share/once/data" workflows --workspace "$PWD"
python3 -m once --data-dir "$HOME/.local/share/once/data" workflow-recall "修复参数校验" --workspace "$PWD"
```

The host summarizes inspection and edit steps and selected preconditions. The check retains its observed outcome provenance. The original agent verifies the task and follows its normal permissions. Explicit user corrections can update the same topic with evidence from a new successful task.

The native integration probe verifies three distinct synthetic coding tasks, two-host recall, and use of a corrected workflow. It uses local fixture model replies with actual project file changes and checks. See [usage](docs/usage.md) for the full CLI and limitations.

### Bilingual workflow recall

Natural queries rank workflows by matching topics. Use `workflow-recall <workflow_id>` for a specific record. Add `--semantic` to a natural query to try the built-in Chinese and English concept dictionary, or set `ONCE_LOCAL_SEMANTIC_RECALL=1` in the environment that launches Codex or Claude Code to enable it for native hooks. See [workflow recall options](docs/usage.md#workflow-recall-options).

### Reuse a matched workflow

The native `once-workflows` Skill can plan a matched workflow for the current request, check its preconditions before edits, and verify fresh checks afterward. The host edits using its usual permissions. See [guarded workflow reuse](docs/usage.md#guarded-workflow-reuse).

### Review and share workflow experience

Inspect project-local check feedback and export a workflow’s structure as a draft for another project. Imported drafts are available for review and require fresh local evidence before they can become recallable workflows. See [feedback and portable drafts](docs/usage.md#workflow-feedback-and-portable-drafts).

### Run a paired workflow pilot

Run `python3 -B tools/probe_workflows.py --paired-pilot` to observe recall, independent workspace checks, and elapsed CLI time on isolated synthetic tasks. Use `workflow-pilot-report` to summarize your own explicitly authorized receipts. See [paired workflow pilot](docs/usage.md#paired-workflow-pilot).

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

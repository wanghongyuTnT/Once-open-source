# Once

**Local learning and reuse inside Codex and Claude Code.**

Once 是一款面向日常编码 Agent 的本地插件。它在已授权的项目中观察开发过程，从可独立校验的任务中提取可复用经验，并在后续符合条件的请求中向宿主提供能力提示。

## What it does

- Native Codex and Claude Code plugins with a shared local data directory.
- Project-scoped, opt-in observation and structured evidence.
- Versioned capabilities, independent validation, explicit activation and controlled execution.
- Cross-host discovery and reuse during ordinary conversations.
- Local task scheduling, build diagnosis and bug reproduction assistance.

当前 0.4.0 是实验性版本，自动学习及受控写入的端到端示例覆盖项目根目录 `flags.json` 中单键布尔实验新增。其他工作流需要各自的结构化契约和独立验收。

## Quick start

Requires Python 3.11+ and a compatible local Codex or Claude Code CLI. The core uses the Python standard library.

```bash
git clone https://github.com/wanghongyuTnT/Once-open-source.git
cd Once-open-source

python3 -m once build-daily-bundle ./dist/once-daily-0.4.0 \
  --shared-data-dir "$HOME/.local/share/once/data"
```

Follow [the installation guide](docs/installation.md) and the generated `dist/once-daily-0.4.0/INSTALL.md` to install the native plugin for your host.

在项目中通过普通对话明确启用 Once，例如：

> 为这个项目启用 Once，允许本地结构化证据学习。

后续照常向 Agent 提出开发请求。符合已支持工作流的任务会进入本地观察、校验及候选生成流程。用户批准启用候选后，后续同类请求可以收到匹配提示与 Skill 入口。业务写入须经宿主权限与 Once 的独立确认关卡。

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

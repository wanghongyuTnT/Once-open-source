# Once

[English](README.md) | 简体中文

[![CI](https://github.com/wanghongyuTnT/Once-open-source/actions/workflows/ci.yml/badge.svg)](https://github.com/wanghongyuTnT/Once-open-source/actions/workflows/ci.yml)

**在 Codex 或 Claude Code 里教一次工作流程，以后在普通对话里直接用。**

1. **教流程。** “记住这套发布检查流程：构建包、跑测试、整理一份发布说明草稿。”
2. **用流程。** “对当前分支跑一次发布检查。”
3. **改规则。** “以后发布检查都要先跑 lint，再跑测试。”

Once 将流程保存在项目中。明确的长期变更会写回流程，一次性要求只影响当前任务。原宿主通过平时使用的工具执行各步骤，继续遵守原有权限。

### 轻量 Skill

把 [`once-workflow` 的 SKILL.md](once/skills/once-workflow/SKILL.md) 放到当前项目的 `.agents/skills/once-workflow/`（Codex）或 `.claude/skills/once-workflow/`（Claude Code），打开新会话，直接描述想保存的流程。轻量版只需要这一份文件。完整插件也内置该 Skill，并可额外启用日常经验提取。

## 快速开始

需要 Python 3.11+ 及兼容的本地 Codex 或 Claude Code CLI。核心使用 Python 标准库。

```bash
installer=$(mktemp) && curl -fsSLo "$installer" https://raw.githubusercontent.com/wanghongyuTnT/Once-open-source/v0.24.0/install.sh && sh "$installer" --host codex
# Claude Code 用户将 codex 换为 claude-code。
```

固定版本安装脚本通过 Git 获取发行源码，仅安装选择的宿主。PATH 中只有一个受支持的宿主时可以省略 `--host`。运行前可查看脚本。

重启选定的宿主，并按 Codex 的流程审查 Hook。默认共享数据目录为 `$HOME/.local/share/once/data`。详见 [安装、升级和诊断](docs/installation.md)。

安装后可直接在项目内教流程。要额外启用日常经验提取时，再通过对话明确授权。

> 为这个项目启用 Once，允许本地结构化证据学习。

此后照常提出开发需求。符合条件的任务进入观察、校验及候选生成流程。用户批准启用能力后，相关请求可以获得匹配提示与 Skill 入口。受控文件写入遵循宿主权限与 Once 的独立确认。

参加试点时，按[试点使用说明](docs/usage.md#review-personal-pilot-evidence)完成首次安装并记录日常任务。

## 日常检查经验

开启 evidence 日常模式后，正常执行受支持的检查。后续相关请求可在任一宿主中获得已观察步骤的建议。宿主仍需核对本次目标、配置及执行权限。

```bash
python3 -m once --data-dir "$HOME/.local/share/once/data" procedures --workspace "$PWD"
python3 -m once --data-dir "$HOME/.local/share/once/data" recall "运行项目测试" --workspace "$PWD"
```

双向原生联调已在 Codex CLI 0.179.0 和 Claude Code 2.1.226 上验证，使用合成命令及本地预设模型回复。支持范围和控制方式见 [CLI 使用说明](docs/usage.md)。

## 多步骤经验学习

适用的普通开发请求会收到简短工作流上下文。宿主完成任务并通过受支持的检查后，可使用 `once-workflows` Skill 调用 `workflow-evidence` 和 `workflow-submit` 归纳步骤。回合结束时核对来源，通过后形成项目内建议，供后续相关请求召回。

```bash
python3 -m once --data-dir "$HOME/.local/share/once/data" workflows --workspace "$PWD"
python3 -m once --data-dir "$HOME/.local/share/once/data" workflow-recall "修复参数校验" --workspace "$PWD"
```

检查和编辑步骤及前置条件由宿主概括，实际检查保留结果来源。本次任务仍由原宿主验收。明确纠正可结合新的成功案例更新同主题流程。原生探针使用四个不同合成研发任务验证学习、纠正和双向复用。详见 [使用说明](docs/usage.md)。

### 双语召回

自然查询结合项目内的明确路径及主题相关度排序。首选并列时不自动选择。`workflow-recall <workflow_id>` 可精确查询。原生 Hook 默认启用内置有限中英文概念词表，设置 `ONCE_LOCAL_SEMANTIC_RECALL=0` 可关闭，手动 CLI 使用 `--semantic`。详见 [召回选项](docs/usage.md#workflow-recall-options)。

### 复用与恢复

原生 Skill 可在编辑前计划当前匹配、核对前置条件，并由宿主按权限执行编辑。Stop 自动复核记录中的文件和本轮检查。编辑后重试确认沿用原检查边界，`workflow-reuse status` 可查看状态。结束前即使预览检查通过也可取消计划。详见 [工作流复用](docs/usage.md#guarded-workflow-reuse)。

### 经验反馈与传递

可查看本地检查反馈并向另一个项目导出流程结构草稿。目标项目需要本地实际证据才能使经验进入召回。详见 [反馈与草稿](docs/usage.md#workflow-feedback-and-portable-drafts)。

### 配对试点

运行 `python3 -B tools/probe_workflows.py --paired-pilot` 测量隔离合成任务的召回、工作区验收与 CLI 墙钟。`workflow-pilot-report` 可汇总显式授权提供的收据。详见 [试点评测](docs/usage.md#paired-workflow-pilot)。

获准的工作流试点可比较原宿主、普通 Skill 与 Once 三组，并按宿主汇总准确率、干预次数、耗时与成本。 [三组对照](docs/usage.md#compare-with-an-ordinary-skill)

## 验证项目

```bash
python3 -m unittest discover -s tests -v
python3 -m experiments.flag_demo
python3 -B tools/demo_m3.py
python3 -B tools/demo_m5.py
```

测试和示例使用合成材料及一次性项目。真实业务效果、人工时间及费用仍需授权试点。原生宿主验证方式见 [示例说明](examples/README.md)。

## 文档

- [安装与日常使用](docs/installation.md)
- [CLI 与示例](docs/usage.md)
- [架构](docs/architecture.md)
- [隐私与执行边界](docs/privacy.md)

## 许可证

[MIT 许可证](LICENSE)。

## 查看经验及其来源

在原宿主里问“Once 保存了哪些流程？”或“Once 为什么推荐这条经验？”，Skill 会查询实际来源、文件范围、修订、有效期和当前可用性。暂停、恢复或删除经验由用户明确选择。管理问题不创建新的学习回合或执行计划。

## 检查学习是否正常

直接问“Once 学习是否正常？”或“Once 为什么没有学到经验？”，宿主可查询项目的采集模式、缺口、容量和保留期维护建议。doctor 提供相同诊断。查询只读，清理、恢复或删除由用户明确选择。

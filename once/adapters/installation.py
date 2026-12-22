"""为原生宿主生成同一数据目录的本地插件市场。"""

import json
from pathlib import Path
import shlex
import shutil
import sys

from once.adapters.claude.plugin import build_marketplace as build_claude_marketplace
from once.adapters.codex.plugin import build_marketplace as build_codex_marketplace
from once.adapters.packaging import PLUGIN_VERSION, validate_marketplace_name


def build_daily_bundle(destination, data_directory, *, name="once-local"):
    validate_marketplace_name(name)
    target = Path(destination).expanduser().absolute()
    if target.exists() or target.is_symlink():
        raise ValueError("output_exists")
    root = target.resolve()
    data = Path(data_directory).expanduser().resolve()
    if data.is_relative_to(root) or root.is_relative_to(data):
        raise ValueError("data_directory_overlap")
    root.mkdir(parents=True)
    try:
        codex = build_codex_marketplace(root / "codex", name=name, data_directory=data)
        claude = build_claude_marketplace(root / "claude", name=name, data_directory=data)
        plugin = "once@" + name
        commands = {
            "codex": [["codex", "plugin", "marketplace", "add", str(codex)], ["codex", "plugin", "add", plugin]],
            "claude-code": [["claude", "plugin", "marketplace", "add", str(claude)], ["claude", "plugin", "install", plugin, "--scope", "user"]],
        }
        prepare = ["mkdir", "-p", "-m", "700", str(data)]
        information = {"version": PLUGIN_VERSION, "data_directory": str(data), "marketplace": name,
                       "python": str(Path(sys.executable).resolve()),
                       "prepare": prepare, "commands": commands}
        (root / "install.json").write_text(json.dumps(information, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        instructions = ["# Once 原生插件", "", "选择日常使用的宿主完成一次本地安装。两个宿主可共享已指定的数据目录。",
                        "此安装包绑定了本机构建时的 Python 解释器，移动到其他机器或更换 Python 后重新生成安装包。",
                        "", "首次安装时准备本地数据目录。", "", "```bash", shlex.join(prepare), "```",
                        "", "## Codex", "", "```bash", *[shlex.join(command) for command in commands["codex"]],
                        "```", "", "按 Codex 的 Hook 审查提示复核和信任 Once 观察脚本。对于 workspace-write 模式，"
                        "可经用户同意一次性把下列 Once 独立数据目录追加到已有的 writable_roots，重新打开会话。"
                        "保留原有沙箱模式、审批策略和其他目录设置。",
                        "", "```toml", "[sandbox_workspace_write]", "writable_roots = [" + json.dumps(str(data), ensure_ascii=False) + "]",
                        "```",
                        "", "## Claude Code", "", "```bash", *[shlex.join(command) for command in commands["claude-code"]],
                        "```", "", "按 Claude Code 的插件与权限提示完成审查，重新打开会话。", "",
                        "## 日常工作", "", "首次在已确认的项目内告诉 Agent“为这个项目启用 Once，允许结构化证据学习”。",
                        "确认项目范围和授权后，由 once-project Skill 完成登记。此后照常提出任务。需要启用新候选或确认文件写入时，原宿主按现有权限与 Once 的关卡处理。",
                        "", "数据目录 " + str(data), "", "从 Once 源码目录运行以下命令可诊断、更新或卸载。",
                        "按需选择宿主。卸载保留独立数据目录。", "", "```bash",
                        *[shlex.join(["python3", "-m", "once", "--data-dir", str(data), action, "--host", host,
                                     "--name", name])
                          for action in ("doctor", "update", "uninstall") for host in commands], "```", ""]
        (root / "INSTALL.md").write_text("\n".join(instructions), encoding="utf-8")
    except Exception:
        shutil.rmtree(root)
        raise
    return root

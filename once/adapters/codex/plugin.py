"""从当前 Python 源码构建可审查的本地 Codex 插件。"""

import json
from pathlib import Path
import shutil

from once.adapters.packaging import PLUGIN_VERSION, build_native_plugin, local_python, validate_marketplace_name


def build_plugin(destination, *, data_directory=None) -> Path:
    manifest = {"name": "once", "version": PLUGIN_VERSION, "description": "Learn and reuse verified development experience in authorized projects",
                "hooks": "./hooks/hooks.json", "skills": "./skills/"}
    python = local_python() if data_directory is not None else "python3"
    handler = {"type": "command", "command": python + ' -B "${PLUGIN_ROOT}/hooks/observe.py"', "timeout": 3}
    hooks = {"hooks": {name: [{"hooks": [handler]}] for name in ("UserPromptSubmit", "PostToolUse", "Stop")}}
    return build_native_plugin(destination, manifest_directory=".codex-plugin", manifest=manifest, hooks=hooks,
                               hook_module="once.adapters.codex.hook", data_directory=data_directory)


def build_marketplace(destination, *, name: str = "once-local", data_directory=None) -> Path:
    """生成标准的本地 marketplace 目录，宿主安装与信任由用户控制。"""
    validate_marketplace_name(name)
    root = Path(destination).absolute()
    if root.exists() or root.is_symlink():
        raise ValueError("output_exists")
    root.mkdir(parents=True)
    try:
        build_plugin(root / "plugins" / "once", data_directory=data_directory)
        catalog = root / ".agents" / "plugins"
        catalog.mkdir(parents=True)
        definition = {"name": name, "plugins": [{"name": "once",
                      "source": {"source": "local", "path": "./plugins/once"},
                      "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
                      "category": "Productivity"}]}
        (catalog / "marketplace.json").write_text(json.dumps(definition, indent=2) + "\n", encoding="utf-8")
    except Exception:
        shutil.rmtree(root)
        raise
    return root

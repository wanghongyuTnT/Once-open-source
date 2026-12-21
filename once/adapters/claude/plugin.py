"""Claude Code 标准插件及本地 marketplace。"""

import json
from pathlib import Path
import shutil

from once.adapters.claude.events import HOOK_KINDS
from once.adapters.packaging import PLUGIN_VERSION, build_native_plugin, local_python, validate_marketplace_name


def build_plugin(destination, *, data_directory=None) -> Path:
    manifest = {"name": "once", "version": PLUGIN_VERSION, "description": "Learn and reuse verified development experience in authorized projects"}
    python = local_python() if data_directory is not None else "python3"
    handler = {"type": "command", "command": python + ' -B "${CLAUDE_PLUGIN_ROOT}/hooks/observe.py"', "timeout": 3}
    hooks = {"hooks": {name: [{"hooks": [handler]}] for name in HOOK_KINDS}}
    return build_native_plugin(destination, manifest_directory=".claude-plugin", manifest=manifest, hooks=hooks,
                               hook_module="once.adapters.claude.hook", data_directory=data_directory)


def build_marketplace(destination, *, name="once-local", data_directory=None) -> Path:
    validate_marketplace_name(name)
    root = Path(destination).absolute()
    if root.exists() or root.is_symlink():
        raise ValueError("output_exists")
    root.mkdir(parents=True)
    try:
        build_plugin(root / "plugins" / "once", data_directory=data_directory)
        catalog = root / ".claude-plugin"
        catalog.mkdir()
        definition = {"name": name, "owner": {"name": "Once Local"},
                      "plugins": [{"name": "once", "source": "./plugins/once",
                                   "description": "Project-authorized learning and reuse"}]}
        (catalog / "marketplace.json").write_text(json.dumps(definition, indent=2) + "\n", encoding="utf-8")
    except Exception:
        shutil.rmtree(root)
        raise
    return root

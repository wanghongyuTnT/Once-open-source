"""两个宿主插件共用的 Skill 与本地运行时打包。"""

import json
from pathlib import Path
import re
import shlex
import shutil
import sys

from once.adapters.codex.assistance_skills import BUILD_SKILL, BUG_SKILL
from once.adapters.codex.learning_skill import LEARNING_SKILL
from once.adapters.codex.reuse_skill import REUSE_SKILL
from once.adapters.schedule_skill import SCHEDULE_SKILL
from once.adapters.project_skill import PROJECT_SKILL
from once.adapters.procedure_skill import PROCEDURE_SKILL
from once.adapters.workflow_skill import WORKFLOW_SKILL
from once.console.server import STATIC_DIR, STATIC_FILES


PLUGIN_VERSION = "0.24.0"
TAUGHT_SKILL = Path(__file__).resolve().parents[1] / "skills" / "once-workflow" / "SKILL.md"
SKILLS = (("once-learn", LEARNING_SKILL), ("once-add-boolean-flag", REUSE_SKILL),
          ("once-diagnose-build", BUILD_SKILL), ("once-bug-review", BUG_SKILL),
          ("once-scheduled-tasks", SCHEDULE_SKILL), ("once-project", PROJECT_SKILL),
          ("once-procedures", PROCEDURE_SKILL), ("once-workflows", WORKFLOW_SKILL))


def validate_marketplace_name(name):
    if type(name) is not str or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}", name) is None:
        raise ValueError("invalid_context")


def local_python():
    return shlex.quote(str(Path(sys.executable).resolve()))


def _entry(module):
    return f'''import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from {module} import main

if __name__ == "__main__":
    raise SystemExit(main())
'''


def build_native_plugin(destination, *, manifest_directory, manifest, hooks, hook_module, data_directory=None):
    root = Path(destination).absolute()
    if root.exists() or root.is_symlink():
        raise ValueError("output_exists")
    root.mkdir(parents=True)
    try:
        manifest_dir = root / manifest_directory
        hooks_dir = root / "hooks"
        scripts_dir = root / "scripts"
        manifest_dir.mkdir()
        hooks_dir.mkdir()
        scripts_dir.mkdir()
        (manifest_dir / "plugin.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        (hooks_dir / "hooks.json").write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
        (hooks_dir / "observe.py").write_text(_entry(hook_module), encoding="utf-8")
        (scripts_dir / "once_cli.py").write_text(_entry("once.__main__"), encoding="utf-8")
        launcher = scripts_dir / "once"
        launcher.write_text('#!/bin/sh\nexec ' + local_python() + ' -B "${0%/*}/once_cli.py" "$@"\n',
                            encoding="utf-8")
        launcher.chmod(0o755)
        if data_directory is not None:
            configuration = {"schema_version": 1, "data_directory": str(Path(data_directory).expanduser().resolve())}
            (root / "once-runtime.json").write_text(json.dumps(configuration, indent=2) + "\n", encoding="utf-8")
        for name, content in SKILLS:
            directory = root / "skills" / name
            directory.mkdir(parents=True)
            (directory / "SKILL.md").write_text(content, encoding="utf-8")
        taught_skill = root / "skills" / TAUGHT_SKILL.parent.name / TAUGHT_SKILL.name
        taught_skill.parent.mkdir(parents=True)
        shutil.copy2(TAUGHT_SKILL, taught_skill)
        source = Path(__file__).resolve().parents[1]
        bundled_skill_source = root / "once" / TAUGHT_SKILL.relative_to(source)
        bundled_skill_source.parent.mkdir(parents=True)
        shutil.copy2(TAUGHT_SKILL, bundled_skill_source)
        for file in source.rglob("*.py"):
            if file.is_symlink() or not file.is_file():
                raise ValueError("invalid_source")
            installed = root / "once" / file.relative_to(source)
            installed.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file, installed)
        static = root / "once" / "console" / "static"
        static.mkdir(parents=True, exist_ok=True)
        for name in STATIC_FILES:
            asset = STATIC_DIR / name
            if asset.is_symlink() or not asset.is_file():
                raise ValueError("invalid_source")
            shutil.copy2(asset, static / name)
    except Exception:
        shutil.rmtree(root)
        raise
    return root

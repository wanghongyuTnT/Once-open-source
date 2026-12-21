"""插件安装时绑定的数据目录优先于各宿主自己的缺省目录。"""

import os
from pathlib import Path

from once.domain.canonical import strict_loads


def data_directory(host=None):
    if os.environ.get("ONCE_DATA_DIR"):
        return os.environ["ONCE_DATA_DIR"]
    configuration = Path(__file__).resolve().parents[2] / "once-runtime.json"
    if configuration.exists() or configuration.is_symlink():
        if configuration.is_symlink() or not configuration.is_file():
            raise ValueError("invalid_plugin_configuration")
        with configuration.open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise ValueError("invalid_plugin_configuration")
        try:
            item = strict_loads(raw)
        except (ValueError, TypeError, RecursionError):
            raise ValueError("invalid_plugin_configuration") from None
        if (type(item) is not dict or set(item) != {"schema_version", "data_directory"} or item["schema_version"] != 1
                or type(item["data_directory"]) is not str or not Path(item["data_directory"]).is_absolute()
                or "\x00" in item["data_directory"]):
            raise ValueError("invalid_plugin_configuration")
        return item["data_directory"]
    if host == "codex":
        return os.environ.get("PLUGIN_DATA")
    if host == "claude-code":
        return os.environ.get("CLAUDE_PLUGIN_DATA")
    return os.environ.get("PLUGIN_DATA") or os.environ.get("CLAUDE_PLUGIN_DATA")

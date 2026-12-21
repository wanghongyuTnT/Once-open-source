"""首个受支持工作流的稳定标识及参数边界。"""

import re


INTENT = "add_boolean_flag"
WORKFLOW = "flags-v1-add-boolean"
LAYOUT = "flags-v1"
REGISTRY_PATH = "flags.json"
MODULE_PATTERN = r"[a-z][a-z0-9_]{0,39}"
KEY_PATTERN = MODULE_PATTERN + r"[.][a-z][a-z0-9_]{0,79}"
_MODULE = re.compile(MODULE_PATTERN)
_KEY = re.compile(KEY_PATTERN)


def valid_module(value: object) -> bool:
    return type(value) is str and _MODULE.fullmatch(value) is not None


def valid_flag_key(value: object) -> bool:
    return type(value) is str and _KEY.fullmatch(value) is not None


def capability_id(project_id: str) -> str:
    return f"{project_id}.add-flag"

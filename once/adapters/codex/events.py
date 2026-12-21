"""将授权的 Codex Hook 观察转换为不含正文的最小事件。"""

from once.adapters.events import normalize_hook


_HOOK_KINDS = {
    "UserPromptSubmit": "request",
    "PostToolUse": "tool_finished",
    "Stop": "checkpoint",
}
_TOOL_TYPES = {"Bash": "shell", "apply_patch": "patch"}


def normalize_event(payload: object, *, project_id: str, authorized: bool,
                    project_key: bytes, delivery_id: str) -> dict:
    return normalize_hook(payload, project_id=project_id, authorized=authorized, project_key=project_key,
                          delivery_id=delivery_id, host="codex", hook_kinds=_HOOK_KINDS, tool_types=_TOOL_TYPES)

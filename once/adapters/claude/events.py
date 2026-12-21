"""Claude Code 生命周期事件及工具调用引用的归一化。"""

from once.adapters.events import normalize_hook


HOOK_KINDS = {"UserPromptSubmit": "request", "PostToolUse": "tool_finished",
              "PostToolUseFailure": "tool_finished", "Stop": "checkpoint"}
TOOL_TYPES = {"Bash": "shell", "Edit": "patch", "Write": "patch", "MultiEdit": "patch", "NotebookEdit": "patch"}


def normalize_event(payload: object, *, project_id: str, authorized: bool,
                    project_key: bytes, delivery_id: str) -> dict:
    return normalize_hook(payload, project_id=project_id, authorized=authorized, project_key=project_key,
                          delivery_id=delivery_id, host="claude-code", hook_kinds=HOOK_KINDS,
                          tool_types=TOOL_TYPES, native_tool_delivery=True)

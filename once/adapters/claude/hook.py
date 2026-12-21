"""Claude Code Hook 默认静默，日常模式可注入当前请求的本地能力上下文。"""

import json
from pathlib import Path
import sys

from once.adapters.claude.events import normalize_event
from once.adapters.observation import capture, observe as observe_hook
from once.adapters.observation import prompt_hook_output
from once.adapters.runtime import data_directory


def capture_event(queue, payload, context, *, delivery_id=None):
    return capture(queue, payload, context, normalize_event, delivery_id=delivery_id)


def observe(stream, data_directory, directory):
    return observe_hook(stream, data_directory, directory, normalize_event, check_payload_cwd=True)


def main() -> int:
    try:
        data = data_directory("claude-code")
        if data:
            output = prompt_hook_output(observe(sys.stdin.buffer, data, Path.cwd()))
            if output:
                print(json.dumps(output, ensure_ascii=False))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

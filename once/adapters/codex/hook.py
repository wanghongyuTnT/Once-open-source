"""Codex Hook 的短路径入口，只读授权项目的单次 stdin 投递。"""

import json
from pathlib import Path
import sys

from once.adapters.codex.events import normalize_event
from once.adapters.observation import capture, observe as observe_hook
from once.adapters.observation import prompt_hook_output
from once.adapters.runtime import data_directory
from once.domain.projects import CaptureContext
from once.store.queue import EventQueue

def capture_event(queue: EventQueue, payload: object, context: CaptureContext,
                  *, delivery_id: str | None = None) -> dict:
    return capture(queue, payload, context, normalize_event, delivery_id=delivery_id)


def observe(stream, data_directory, directory) -> dict:
    return observe_hook(stream, data_directory, directory, normalize_event)


def main() -> int:
    output = {}
    try:
        data = data_directory("codex")
        if data:
            output = prompt_hook_output(observe(sys.stdin.buffer, data, Path.cwd()))
    except Exception:
        # 宿主入口必须退化为正常对话，错误和原始输入均不返回给宿主。
        pass
    print(json.dumps(output, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

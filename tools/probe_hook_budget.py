"""Measure bundled Hook subprocess time and fault isolation with synthetic events."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from once.adapters.installation import build_daily_bundle
from once.store import EventStore


def probe(root, repetitions):
    workspace = root / "project"
    workspace.mkdir()
    data = root / "data"
    store = EventStore(data)
    store.authorize_project("demo", workspace, mode="evidence", daily=True)
    bundle = build_daily_bundle(root / "bundle", data)
    env = {"PATH": os.environ["PATH"], "HOME": str(root), "LANG": "en_US.UTF-8"}
    result = {}

    def invoke(script, payload, *, directory=workspace, overrides=None):
        start = time.perf_counter()
        run = subprocess.run([sys.executable, "-B", str(script)], input=json.dumps(payload), cwd=directory,
                             env=env | (overrides or {}), text=True, capture_output=True, timeout=3)
        elapsed = (time.perf_counter() - start) * 1000
        assert run.returncode == 0 and not run.stderr, run.returncode
        response = json.loads(run.stdout) if run.stdout.strip() else {}
        assert type(response) is dict
        return elapsed, response

    for host in ("codex", "claude"):
        script = bundle / host / "plugins" / "once" / "hooks" / "observe.py"
        timings = []
        prefix = {"cwd": str(workspace)}
        for index in range(repetitions):
            turn = prefix | {"session_id": f"{host}-{index}"}
            if host == "codex":
                turn["turn_id"] = "turn"
            check = "Ran 2 tests in 0.01s\nOK" if host == "codex" else {"stdout": "", "stderr": "", "interrupted": False, "isImage": False}
            payloads = (
                turn | {"hook_event_name": "UserPromptSubmit", "prompt": "Fix validation and run tests"},
                turn | {"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_use_id": "check",
                        "tool_input": {"command": "python3 -m unittest discover -s tests -q"}, "tool_response": check},
                turn | {"hook_event_name": "Stop"},
            )
            for payload in payloads:
                elapsed, _ = invoke(script, payload)
                timings.append(elapsed)
        fault = prefix | {"session_id": f"{host}-fault", "turn_id": "turn", "hook_event_name": "UserPromptSubmit", "prompt": "Fix validation"}
        with sqlite3.connect(data / "once.sqlite3") as lock:
            lock.execute("BEGIN EXCLUSIVE")
            locked, response = invoke(script, fault)
            assert response == {}, response
        invalid = root / "invalid"
        invalid.mkdir(exist_ok=True)
        (invalid / "once.sqlite3").write_bytes(b"invalid")
        corrupted, response = invoke(script, fault, overrides={"ONCE_DATA_DIR": str(invalid)})
        assert response == {}, response
        blocked = root / "data-is-a-file"
        blocked.write_text("fixture")
        blocked_ms, response = invoke(script, fault, overrides={"ONCE_DATA_DIR": str(blocked)})
        assert response == {}, response
        outside, response = invoke(script, fault | {"cwd": str(root)}, directory=root)
        assert response == {}, response
        result[host] = {"calls": len(timings), "p95_ms": round(sorted(timings)[math.ceil(len(timings)*0.95)-1], 2),
                        "max_ms": round(max(timings), 2), "locked_ms": round(locked, 2),
                        "corrupt_ms": round(corrupted, 2), "unwritable_path_ms": round(blocked_ms, 2),
                        "outside_ms": round(outside, 2)}
    result["recorded_events"] = len(store.list_events("demo"))
    assert result["recorded_events"] == repetitions * 6
    # Independent host processes may contend for the same SQLite writer. They
    # must all exit normally even if a bounded lock wait drops an observation.
    def parallel_turn(index):
        host = "codex" if index % 2 == 0 else "claude"
        script = bundle / host / "plugins" / "once" / "hooks" / "observe.py"
        payload = {"cwd": str(workspace), "session_id": f"parallel-{index}", "turn_id": "turn"}
        invoke(script, payload | {"hook_event_name": "UserPromptSubmit", "prompt": "Fix validation"})
        invoke(script, payload | {"hook_event_name": "Stop"})

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(parallel_turn, range(4)))
    with sqlite3.connect(data / "once.sqlite3") as connection:
        integrity = connection.execute("PRAGMA quick_check").fetchone()[0]
    assert integrity == "ok"
    result["parallel"] = {"calls_completed": 8,
                          "additional_events": len(store.list_events("demo")) - result["recorded_events"],
                          "database_integrity": integrity}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repetitions", type=int, default=34, choices=range(1, 101))
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="once-hook-budget-") as temporary:
        print(json.dumps(probe(Path(temporary).resolve(), args.repetitions), indent=2))

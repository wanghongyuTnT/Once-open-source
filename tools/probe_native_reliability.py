"""Measure Hooks launched by native CLIs with local model fixtures."""

import argparse
from collections import Counter
from contextlib import closing
import json
from math import ceil
from pathlib import Path
import shutil
from sqlite3 import connect
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from once.adapters.installation import build_daily_bundle
from once.adapters.lifecycle import NativePlugin
from once.adapters.packaging import PLUGIN_VERSION
from once.store import EventStore
from tools.probe_claude import ClaudeProbe, MessagesFixture
from tools.probe_codex import IsolatedProbe, MockResponses, linux_container_isolated
from tools.probe_daily import server


NAME = "once-reliability"


def instrument(bundle, log):
    observe = bundle / "plugins" / "once" / "hooks" / "observe.py"
    observe.rename(observe.with_name("observe_runtime.py"))
    observe.write_text(f"""import json
from pathlib import Path
import subprocess
import sys
import time

log = Path({str(log)!r})
delay = log.with_suffix(".delay")
if delay.is_file():
    delay.unlink()
    time.sleep(15)

payload = sys.stdin.buffer.read()
start = time.perf_counter()
result = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("observe_runtime.py"))], input=payload)
elapsed = (time.perf_counter() - start) * 1000
with log.open("a") as stream:
    print(json.dumps([json.loads(payload)["hook_event_name"], elapsed, result.returncode]), file=stream)
raise SystemExit(result.returncode)
""", encoding="utf-8")


def read_timings(log):
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def probe(store, turn, log, repetitions):
    db = store.database.path
    session = None
    for _ in range(repetitions):
        session = turn()
    entries = read_timings(log)
    expected = Counter(dict.fromkeys(("UserPromptSubmit", "PostToolUse", "Stop"), repetitions))
    assert Counter(name for name, _, _ in entries) == expected
    assert all(code == 0 for _, _, code in entries)
    assert len(store.list_events("demo")) == len(entries)
    timings = sorted(elapsed for _, elapsed, _ in entries)

    def complete_without_capture():
        previous = len(read_timings(log))
        turn()
        rows = read_timings(log)[previous:]
        assert len(rows) == 3 and all(code == 0 for _, _, code in rows)

    with closing(connect(db)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        complete_without_capture()
    saved = db.with_suffix(".saved")
    db.rename(saved)
    try:
        complete_without_capture()
        assert not db.exists()
        db.write_bytes(b"invalid fixture database")
        complete_without_capture()
        assert db.read_bytes() == b"invalid fixture database"
    finally:
        saved.replace(db)
    data = db.parent
    saved_data = data.with_name("saved-data")
    data.rename(saved_data)
    try:
        data.write_text("unavailable data path", encoding="utf-8")
        complete_without_capture()
        assert data.read_text(encoding="utf-8") == "unavailable data path"
    finally:
        data.unlink(missing_ok=True)
        saved_data.rename(data)
    assert len(store.list_events("demo")) == len(entries)

    assert turn(session) == session
    after = store.list_events("demo")
    assert len(after) == len(entries) + 3 and after[-1]["session_ref"] == after[-4]["session_ref"]
    with closing(connect(db)) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"

    # Only this temporary plugin delays one Hook. Time it separately from normal calls.
    delay = log.with_suffix(".delay")
    delay.touch()
    previous = len(read_timings(log))
    turn()
    assert not delay.exists() and len(read_timings(log)) == previous + 2
    assert len(store.list_events("demo")) <= len(after) + 2
    turn()
    recovered = store.list_events("demo")
    assert len(recovered) >= 3 and {row["kind"] for row in recovered[-3:]} == {"request", "tool_finished", "checkpoint"}
    assert len({row["session_ref"] for row in recovered[-3:]}) == 1
    return {"hook_calls": len(entries), "p95_ms": round(timings[ceil(0.95 * len(timings)) - 1], 3),
            "max_ms": round(timings[-1], 3), "host_blocks": 0, "fault_turns_completed": 7,
            "checks": {"storage_failure": True, "session_recovery": True, "hook_timeout": True}}


def run(root, repetitions, *, selected_host=None):
    results = {}
    for host, handler in (("codex", MockResponses), ("claude-code", MessagesFixture)):
        if selected_host is not None and host != selected_host:
            continue
        host_root = root / host
        host_root.mkdir()
        with server(handler) as model:
            if host == "codex":
                model.total = 0
                cli = IsolatedProbe(host_root, shutil.which("codex"), model.server_port,
                                    use_container_isolation=sys.platform == "linux")
                manager = NativePlugin(host, NAME, cli.run)

                def turn(session=None):
                    return cli.turn(model, approved=True, resume=session)[0]
            else:
                cli = ClaudeProbe(host_root, model)
                manager = NativePlugin(host, NAME, lambda *args: cli.run(list(args), cli.workspace))

                def turn(session=None):
                    return cli.turn(enabled=False, session=session, resume=session is not None, setting_sources="user,project",
                                    marker="once-claude-probe")[0]

            store = EventStore(host_root / "data")
            store.authorize_project("demo", cli.workspace, mode="evidence", daily=True)
            bundle = build_daily_bundle(host_root / "bundle", store.database.path.parent, name=NAME)
            log = host_root / "timings.jsonl"
            instrument(bundle / manager.folder, log)
            installed = manager.install(bundle)
            assert installed["state"] == "installed", installed
            try:
                version = manager.doctor()["host_version"]
                results[host] = {"host_version": version} | probe(store, turn, log, repetitions)
            finally:
                assert manager.uninstall()["state"] == "uninstalled"
    return {"once_version": PLUGIN_VERSION, "platform": "macos" if sys.platform == "darwin" else "linux", "model": "local_fixture",
            "measurement": "native_host_invokes_instrumented_hook", "hosts": results}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--turns", type=int, default=34, choices=range(1, 101), metavar="1–100")
    parser.add_argument("--host", choices=("codex", "claude-code"), help="Run only the selected native CLI")
    args = parser.parse_args()
    for host, binary in (("codex", "codex"), ("claude-code", "claude")):
        if args.host in (None, host) and not shutil.which(binary):
            parser.error(f"{host} CLI is required")
    if sys.platform != "darwin" and not linux_container_isolated():
        parser.error("Use macOS or a disposable Linux Docker container with --network none")
    with tempfile.TemporaryDirectory(prefix="once-native-reliability-") as tmp:
        print(json.dumps(run(Path(tmp).resolve(), args.turns, selected_host=args.host), indent=2))

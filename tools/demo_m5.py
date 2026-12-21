"""不启动宿主模型的调度、双宿主历史导入和本地清理演示。"""

from datetime import timedelta
from pathlib import Path
import json
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from once.store.evidence import timestamp, utc_time
from tools.demo_m3 import M3Demo


def materialize_offline(demo):
    process = subprocess.Popen([sys.executable, "-B", "-m", "once", "--data-dir", str(demo.data),
                                "schedule-worker", "--interval", "0.05"], cwd=ROOT, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("scheduler worker stopped")
            tasks = demo.call("schedules", *demo.project())["tasks"]
            if tasks:
                return tasks[0]
            time.sleep(0.05)
        raise RuntimeError("scheduler worker did not materialize the timer")
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
        try:
            stdout, stderr = process.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise RuntimeError("scheduler worker did not stop") from None
        assert process.returncode == 0 and json.loads(stdout) == {"state": "stopped"}, stderr


def run(demo):
    source = demo.workspace / "flags.json"
    source.write_text('{"layout":"flags-v1","flags":{"mobile.home":true}}\n')
    original = source.read_bytes()
    scope = demo.project()
    config = json.loads((ROOT / "examples" / "m5-schedule.json").read_text())
    trigger = {"type": "timer", "at": utc_time().isoformat()}
    demo.call("schedule-create", "demo", "offline-review", "--workspace", str(demo.workspace), body=config | {"trigger": trigger})
    queued = materialize_offline(demo)
    assert queued["state"] == "pending" and queued["host"] == "claude-code"
    assert demo.call("schedule-inbox", *scope, "--host", "codex")["tasks"] == []
    claim_args = ("demo", queued["task_id"], "--workspace", str(demo.workspace), "--host", "claude-code", "--consumer-id", "fixture-session")
    claimed = demo.call("schedule-claim", *claim_args)
    assert demo.call("schedule-claim", *claim_args)["ticket"] == claimed["ticket"]
    complete = ("demo", queued["task_id"], "--workspace", str(demo.workspace))
    assert demo.call("schedule-complete", *complete, body={"ticket": claimed["ticket"], "outcome": "reviewed"})["state"] == "completed"

    demo.call("schedule-create", "demo", "event-review", "--workspace", str(demo.workspace), body=config)
    event_args = ("demo", "event-review", "--workspace", str(demo.workspace), "--event-id", "fixture-event")
    event = demo.call("schedule-trigger", *event_args)
    assert event["state"] == "queued" and demo.call("schedule-trigger", *event_args) == {"state": "duplicate", "task_id": event["task_id"]}
    demo.call("schedule-cancel", "demo", event["task_id"], "--workspace", str(demo.workspace))
    past = {"type": "timer", "at": (utc_time() - timedelta(minutes=2)).isoformat()}
    demo.call("schedule-create", "demo", "expired-review", "--workspace", str(demo.workspace),
              body=config | {"trigger": past, "ttl_seconds": 1})
    assert demo.call("schedule-tick")["expired_created"] == 1
    assert demo.call("schedule-inbox", *scope, "--host", "claude-code")["tasks"] == []
    task_states = sorted(task["state"] for task in demo.call("schedules", *scope)["tasks"])
    assert task_states == ["cancelled", "completed", "expired"]

    for name in ("history-v1.jsonl", "claude-history-v1.jsonl"):
        arguments = ("demo", str(ROOT / "examples" / name), "--workspace", str(demo.workspace))
        assert demo.call("import-history", *arguments)["recorded"] == 3
        assert demo.call("import-history", *arguments)["duplicate"] == 3
    hosts = sorted({event["host"] for event in demo.call("events", "demo")})
    assert hosts == ["claude-code", "codex"]
    with demo.store.database.transaction(write=True) as connection:
        connection.execute("UPDATE events SET received_at = ? WHERE project_id = ? AND host = 'codex'",
                           (timestamp(utc_time() - timedelta(days=31)), "demo"))
    pruned = demo.call("retention-prune", *scope, "--days", "30")
    assert pruned["removed"]["events"] == 3
    before_forget = demo.call("forget-preview", *scope)
    old_key = demo.store.get_project("demo").key_ref
    forgotten = demo.call("forget-project", *scope, "--ticket", before_forget["ticket"])
    assert forgotten["state"] == "forgotten" and all(value == 0 for value in forgotten["remaining"].values())
    assert demo.store.get_project("demo").key_ref != old_key
    assert not (demo.store.keys.root / old_key).exists()
    assert demo.call("cleanup-project", *scope)["retired_pending"] == 0
    assert source.read_bytes() == original
    return {"model_calls": 0, "offline_worker": True, "host_filtered_inbox": True, "claim_idempotent": True,
            "event_deduplicated": True, "scheduled_states": task_states, "history_hosts": hosts,
            "expired_events_removed": pruned["removed"]["events"], "project_forgotten": forgotten["state"],
            "key_rotated": True, "remaining_records": sum(forgotten["remaining"].values()), "source_preserved": True}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="once-m5-demo-") as temporary:
        root = Path(temporary).resolve()
        workspace = root / "workspace"
        workspace.mkdir()
        print(json.dumps(run(M3Demo(root, workspace, None)), indent=2))

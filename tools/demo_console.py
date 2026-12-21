"""为本地管理台准备一次性 M3 运行和 M4 评测样例。"""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from once.console.server import serve_console
from once.console.service import ConsoleService
from tools.demo_m3 import M3Demo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="once-console-demo-") as temporary:
        root = Path(temporary).resolve()
        workspace = root / "workspace"
        workspace.mkdir()
        demo = M3Demo(root, workspace, None)
        demo.run(None)
        index = demo.call("capabilities", *demo.project())["capabilities"][0]
        latest = index["versions"][-1]
        active = demo.call("activate-capability", "demo", index["capability_id"], str(latest["version"]),
                           "--workspace", str(workspace), "--digest", latest["manifest_digest"],
                           "--expected-revision", str(index["revision"]))
        assert active["version"] == 3 and active["state"] == "enabled"
        now = datetime.now(timezone.utc)
        review = {"host": "claude-code", "trigger": {"type": "timer", "at": now.isoformat(), "interval_seconds": 3600},
                  "task": {"kind": "review_tasks"}, "ttl_seconds": 1800}
        demo.call("schedule-create", "demo", "hourly-review", "--workspace", str(workspace), body=review)
        scheduled = {"host": "codex", "trigger": {"type": "event"},
                     "task": {"kind": "reuse_flag", "request": {"intent": "add_boolean_flag", "key": "mobile.scheduled"}},
                     "ttl_seconds": 1800}
        demo.call("schedule-create", "demo", "flag-event", "--workspace", str(workspace), body=scheduled)
        demo.call("schedule-trigger", "demo", "flag-event", "--workspace", str(workspace), "--event-id", "synthetic-demo")
        demo.call("schedule-tick")
        report = ROOT / "examples" / "m4-pilot-generated" / "report.json"
        service = ConsoleService(demo.data, "demo", workspace, pilot_report=report if report.is_file() else None)
        serve_console(service, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

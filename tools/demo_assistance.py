"""构建失败信息与 Bug 单的隔离端到端演示，实际运行修改前后测试。"""

import argparse
import difflib
import hashlib
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from once.domain.canonical import digest
from tools.demo_m2 import Demo
from tools.demo_m3 import ReuseHost, ToolFixture


BUGGY_SOURCE = '''class Page:
    def __init__(self, group="old"):
        self.group = group
        self.layout = group + "-layout"

    def switch_group(self, group):
        self.group = group
'''
FIXED_SOURCE = BUGGY_SOURCE + '        self.layout = group + "-layout"\n'
TEST_SOURCE = '''import unittest
from layout import Page


class LayoutTest(unittest.TestCase):
    def test_switch_updates_layout(self):
        page = Page()
        page.switch_group("new")
        self.assertEqual(page.layout, "new-layout")

    def test_initial_layout(self):
        self.assertEqual(Page().layout, "old-layout")

    def test_same_group(self):
        page = Page("new")
        page.switch_group("new")
        self.assertEqual(page.layout, "new-layout")
'''
RUNNER_SOURCE = '''import json
import sys
import unittest

sys.path.insert(0, sys.argv[1])
import test_layout


class Recorder(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.rows = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.rows.append({"id": test.id().split(".")[-1], "outcome": "passed", "failure": None})

    def addFailure(self, test, error):
        super().addFailure(test, error)
        failure = "assertion_mismatch" if isinstance(error[1], AssertionError) else "test_failure"
        self.rows.append({"id": test.id().split(".")[-1], "outcome": "failed", "failure": failure})

    def addError(self, test, error):
        super().addError(test, error)
        self.rows.append({"id": test.id().split(".")[-1], "outcome": "error", "failure": "execution_error"})

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.rows.append({"id": test.id().split(".")[-1], "outcome": "skipped", "failure": None})


result = Recorder()
unittest.defaultTestLoader.loadTestsFromModule(test_layout).run(result)
print(json.dumps(result.rows))
raise SystemExit(0 if result.wasSuccessful() else 1)
'''


def snapshot(workspace):
    return {path.name: path.read_bytes() for path in workspace.iterdir() if path.is_file()}


def run_tests(workspace, runner, expected_returncode):
    process = subprocess.run([sys.executable, "-B", str(runner), str(workspace)], cwd=workspace,
                             text=True, capture_output=True, timeout=10)
    if process.returncode != expected_returncode:
        raise RuntimeError("unexpected synthetic test outcome")
    results = json.loads(process.stdout)
    return {"source": "project_check", "suite_digest": digest([hashlib.sha256((workspace / "test_layout.py").read_bytes()).hexdigest(),
                                                               hashlib.sha256(runner.read_bytes()).hexdigest()]),
            "source_digest": hashlib.sha256((workspace / "layout.py").read_bytes()).hexdigest(), "results": results}


def run(root, workspace, host):
    demo = Demo(root, workspace, host)
    project = ("demo", "--workspace", str(workspace))
    if host:
        build_skill = next(name for name in host.skills() if name.endswith(":once-diagnose-build"))
        bug_skill = next(name for name in host.skills() if name.endswith(":once-bug-review"))

    def call(command, body, *, through_host=False):
        if host and through_host:
            is_build = command == "diagnose-build"
            return host.execute(demo.data, (command, *project), "请处理这个已经授权的合成研发辅助任务。",
                                body=body, skill=build_skill if is_build else bug_skill,
                                marker="后置 skipped" if is_build else "review_ready 表示本次结构化证据满足审核条件")
        return demo.call(command, *project, body=body)

    fixture = json.loads((ROOT / "examples" / "cases" / "build.json").read_text())
    diagnosis = call("diagnose-build", {"events": fixture["events"], "prefix_complete": True}, through_host=True)
    assert diagnosis["first_failure"] == "b2" and diagnosis["unknown"] == ["why_source_missing"]
    missing = call("diagnose-build", {"events": [fixture["events"][0], fixture["events"][2]], "prefix_complete": True})
    assert missing["state"] == "needs_evidence" and missing["missing_stages"] == ["compile"]
    bug = json.loads((ROOT / "examples" / "cases" / "bug.json").read_text())
    triage = call("bug-triage", {"report": bug["report"]}, through_host=True)
    assert triage["state"] == "needs_input" and triage["ask_for"] == bug["expected"]["ask_for"]

    report = bug["report"] | {"steps": ["进入页面", "切换实验分组"], "revision": "fixture-v1", "observed_group": "new"}
    assert call("bug-triage", {"report": report})["state"] == "ready_to_reproduce"
    (workspace / "layout.py").write_text(BUGGY_SOURCE)
    (workspace / "test_layout.py").write_text(TEST_SOURCE)
    runner = root / "run-fixture-tests.py"
    runner.write_text(RUNNER_SOURCE)
    original = snapshot(workspace)
    before = run_tests(workspace, runner, 1)
    target = "test_switch_updates_layout"
    assert next(row for row in before["results"] if row["id"] == target)["failure"] == "assertion_mismatch"
    packet = call("bug-prepare", {"report": report, "reproduction_id": target,
                                 "regression_ids": ["test_initial_layout", "test_same_group"], "before": before}, through_host=True)
    assert packet["state"] == "reproduced"

    # 合成宿主修复夹具，修改实际源文件，再调用同一独立测试入口。
    (workspace / "layout.py").write_text(FIXED_SOURCE)
    after = run_tests(workspace, runner, 0)
    final = snapshot(workspace)
    changed = sorted(name for name in original.keys() | final.keys() if original.get(name) != final.get(name))
    assert changed == ["layout.py"] and before["suite_digest"] == after["suite_digest"]
    patch = "".join(difflib.unified_diff(original["layout.py"].decode().splitlines(keepends=True),
                                        final["layout.py"].decode().splitlines(keepends=True),
                                        fromfile="a/layout.py", tofile="b/layout.py"))
    diff = {"before_digest": before["source_digest"], "after_digest": after["source_digest"],
            "changed_count": len(changed), "reviewed": True}
    review = call("bug-review", {"plan": packet["plan"], "ticket": packet["ticket"], "after": after, "diff": diff},
                  through_host=True)
    assert review["state"] == "review_ready" and all(review["checks"].values())
    summary = {"host": "codex_cli_loopback_fixture" if host else "structured_fixture",
               "build_diagnosis": diagnosis, "build_incomplete": missing, "bug_triage": triage,
               "bug_review": review, "before_failed_test": target, "after_passed_tests": len(after["results"]),
               "changed_files": changed}
    if host:
        summary["host_tool_calls"] = [{"command": row["command"], "state": row["state"],
                                      "skill_body_seen": row["skill_seen_in_initial_request"],
                                      "tool_result_forwarded": row["tool_result_forwarded"]} for row in host.executions]
    return summary, before, after, patch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-check", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.output and (args.output.exists() or args.output.is_symlink()):
        raise SystemExit("output_exists")
    with tempfile.TemporaryDirectory(prefix="once-assistance-") as temporary:
        root = Path(temporary).resolve()
        if args.host_check:
            with ThreadingHTTPServer(("127.0.0.1", 0), ToolFixture) as model:
                model.observations = []
                model.commands = []
                thread = threading.Thread(target=model.serve_forever, daemon=True)
                thread.start()
                try:
                    host_root = root / "host"
                    host_root.mkdir()
                    host = ReuseHost(host_root, model)
                    try:
                        summary, before, after, patch = run(root, host.probe.workspace, host)
                    finally:
                        host.close()
                finally:
                    model.shutdown()
                    thread.join()
        else:
            workspace = root / "workspace"
            workspace.mkdir()
            summary, before, after, patch = run(root, workspace, None)
        if args.output:
            args.output.mkdir(parents=True)
            try:
                for name, value in (("summary", summary), ("before-tests", before), ("after-tests", after)):
                    (args.output / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
                (args.output / "fixture-fix.diff").write_text(patch)
            except Exception:
                shutil.rmtree(args.output)
                raise
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

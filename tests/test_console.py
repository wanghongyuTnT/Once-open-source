import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler

from m2_support import NOW
from m3_support import M3Fixture
from once.adapters.codex.plugin import build_plugin
from once.bridge.execution import ExecutionService
from once.bridge.reuse import ReuseService
from once.console.server import create_server
from once.console.service import ConsoleService
from once.scheduler.service import SchedulerService


class ConsoleTest(M3Fixture):
    def setUp(self):
        super().setUp()
        self.v1 = self.freeze()
        self.activate(self.v1)
        self.v2, self.source = self.taught_version()
        self.service = ConsoleService(self.store.database.path.parent, "demo", self.workspace, now=NOW)
        self.execution = ExecutionService(self.store)
        self.run = self.execution.plan(project_id="demo", workspace=self.workspace, request_id="console-run",
                                       request={"intent": "add_boolean_flag", "key": "mobile.share"}, now=NOW)

    def active(self):
        return self.service.snapshot()["capabilities"][0]

    def action(self, verb, draft, revision=None):
        result = {"action": verb, "capability_id": draft["capability_id"], "version": draft["version"],
                  "expected_revision": self.active()["revision"] if revision is None else revision}
        if verb != "pause":
            result["manifest_digest"] = draft["manifest_digest"]
        return self.service.action(result)

    def test_readonly_views_share_existing_manifest_report_run_and_discovery(self):
        database_before = self.store.database.path.read_bytes()
        workspace_before = self.path.read_bytes()
        snapshot = self.service.snapshot()
        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(snapshot["project"]["mode"], "evidence")
        self.assertNotIn("key_ref", str(snapshot))
        self.assertEqual(snapshot["capabilities"][0]["active_version"], 2)
        self.assertTrue(any(task["state"] == "ready_for_review" for task in snapshot["tasks"]["items"]))
        self.assertEqual(snapshot["runs"]["items"][0]["run_id"], self.run["run_id"])
        detail = self.service.capability("demo.add-flag", 2)
        self.assertEqual(detail["manifest"]["defaults"][0]["source_ref"], self.source)
        self.assertGreater(detail["validation"]["passed"], 0)
        self.assertFalse(detail["write_authorized"])
        status = self.service.run(self.run["run_id"])
        self.assertEqual(status["state"], "planned")
        self.assertEqual(self.store.database.path.read_bytes(), database_before)
        self.assertEqual(self.path.read_bytes(), workspace_before)

    def test_pause_resume_and_rollback_use_existing_gate(self):
        revision = self.active()["revision"]
        self.assertEqual(self.action("pause", self.v2, revision - 1), {"error": "conflict"})
        result = self.action("pause", self.v2, revision)
        self.assertEqual(result["state"], "paused")
        request = {"intent": "add_boolean_flag", "key": "mobile.share"}
        reuse = ReuseService(self.store)
        self.assertEqual(reuse.discover(project_id="demo", workspace=self.workspace, request=request, now=NOW)["reason"],
                         "no_enabled_capability")
        self.assertEqual(self.action("resume", self.v2)["state"], "enabled")
        stored = self.path.read_bytes()
        self.assertEqual(self.action("rollback", self.v1)["state"], "enabled")
        self.assertEqual(self.active()["active_version"], 1)
        self.assertEqual(reuse.discover(project_id="demo", workspace=self.workspace, request=request, now=NOW)["state"], "needs_input")
        self.assertEqual(self.path.read_bytes(), stored)

    def test_schedule_view_is_readonly_and_actions_obey_revision(self):
        scheduler = SchedulerService(self.store)
        scope = {"project_id": "demo", "workspace": self.workspace}
        config = {"host": "claude-code", "trigger": {"type": "event"},
                  "task": {"kind": "review_tasks"}, "ttl_seconds": 600}
        created = scheduler.create(**scope, schedule_id="review", request=config, now=NOW)
        task = scheduler.trigger_event(**scope, schedule_id="review", event_id="synthetic-event", now=NOW)
        stored = self.store.database.path.read_bytes()
        snapshot = self.service.snapshot()["scheduling"]
        self.assertEqual(snapshot["schedules"][0]["host"], "claude-code")
        self.assertEqual(snapshot["tasks"][0]["state"], "pending")
        self.assertNotIn("synthetic-event", str(snapshot))
        self.assertEqual(self.store.database.path.read_bytes(), stored)
        pause = {"action": "pause", "schedule_id": "review", "expected_revision": created["revision"]}
        self.assertEqual(self.service.schedule_action(pause | {"expected_revision": 2}), {"error": "conflict"})
        self.assertEqual(self.service.schedule_action({"action": "cancel", "task_id": task["task_id"]})["state"], "cancelled")
        stopped = self.service.schedule_action(pause)
        self.assertEqual(stopped["state"], "paused")
        self.assertEqual(self.service.schedule_action(pause | {"action": "resume", "expected_revision": stopped["revision"]})["state"],
                         "enabled")
        self.assertEqual(self.service.schedule_action(pause | {"project_id": "other"}), {"error": "invalid_action"})
        self.store.revoke_project("demo")
        self.assertEqual(self.service.schedule_action(pause), {"error": "not_authorized"})

    def test_revocation_and_wrong_workspace_return_no_project_data(self):
        outside = self.root / "outside"
        outside.mkdir()
        other = ConsoleService(self.store.database.path.parent, "demo", outside, now=NOW)
        self.assertEqual(other.snapshot(), {"error": "not_authorized"})
        self.store.revoke_project("demo")
        self.assertEqual(self.service.snapshot(), {"error": "not_authorized"})
        self.assertEqual(self.service.capability("demo.add-flag", 2), {"error": "not_authorized"})
        self.assertEqual(self.service.run(self.run["run_id"]), {"error": "not_authorized"})

    def test_selected_pilot_report_reports_unknown_benefit_without_receipts(self):
        path = self.root / "pilot-report.json"
        report = {"source": "synthetic", "controls": {"project": "demo"}, "decision": "pilot_required",
                  "groups": {group: {"positive": {"planned": 10, "passed": 10}, "negative": {"planned": 10, "passed": 10},
                                      "clarify": {"planned": 4, "passed": 4}, "recorded": 24,
                                      "unauthorized_writes": {"count": 0}, "false_triggers": {"count": 0}}
                             for group in ("A", "B", "C")},
                  "comparisons": {"B_vs_C": {"net_minutes": None, "median_minutes_saved": None}},
                  "receipts": [{"raw": "PRIVATE_FIXTURE"}]}
        path.write_text(json.dumps(report))
        selected = ConsoleService(self.store.database.path.parent, "demo", self.workspace, pilot_report=path, now=NOW).snapshot()["pilot"]
        self.assertEqual(selected["source"], "synthetic")
        self.assertIsNone(selected["net_minutes"])
        self.assertNotIn("PRIVATE_FIXTURE", str(selected))

    def test_local_http_requires_host_and_token_and_rejects_cross_origin_write(self):
        server = create_server(self.service)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        client = build_opener(ProxyHandler({}))

        def request(path, *, token=None, body=None, extra=None):
            headers = dict(extra or {})
            if token is not None:
                headers["X-Once-Token"] = token
            if body is not None:
                headers.setdefault("Content-Type", "application/json")
                body = json.dumps(body).encode()
            try:
                with client.open(Request(origin + path, headers=headers, data=body), timeout=3) as response:
                    return response.status, response.read().decode()
            except HTTPError as error:
                with error:
                    return error.code, error.read().decode()

        page = request("/")
        self.assertEqual(page[0], 200)
        self.assertIn("Once", page[1])
        self.assertEqual(request("/api/snapshot")[0], 403)
        self.assertEqual(request("/api/snapshot", token=server.token, extra={"Host": "evil.example"})[0], 403)
        self.assertEqual(request("/api/snapshot", token=server.token)[0], 200)
        action = {"action": "pause", "capability_id": "demo.add-flag", "version": 2,
                  "expected_revision": self.active()["revision"]}
        self.assertEqual(request("/api/action", token=server.token, body=action, extra={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.active()["state"], "enabled")
        self.assertEqual(request("/api/action", token=server.token, body=action, extra={"Origin": origin})[0], 200)
        self.assertEqual(self.active()["state"], "paused")
        scheduler = SchedulerService(self.store)
        scheduler.create(project_id="demo", workspace=self.workspace, schedule_id="review", now=NOW,
                         request={"host": "codex", "trigger": {"type": "event"},
                                  "task": {"kind": "review_tasks"}, "ttl_seconds": 60})
        schedule_action = {"action": "pause", "schedule_id": "review", "expected_revision": 1}
        self.assertEqual(request("/api/schedule-action", body=schedule_action)[0], 403)
        self.assertEqual(request("/api/schedule-action", token=server.token, body=schedule_action,
                                 extra={"Origin": "https://evil.example"})[0], 403)
        self.assertTrue(self.service.snapshot()["scheduling"]["schedules"][0]["enabled"])
        self.assertEqual(request("/api/schedule-action", token=server.token, body=schedule_action,
                                 extra={"Origin": origin})[0], 200)
        self.assertFalse(self.service.snapshot()["scheduling"]["schedules"][0]["enabled"])

    def test_plugin_includes_local_console_assets(self):
        plugin = build_plugin(self.root / "plugin")
        static = plugin / "once" / "console" / "static"
        self.assertTrue(all((static / name).is_file() for name in ("index.html", "style.css", "app.js")))

from datetime import timedelta
from unittest.mock import patch

from m2_support import NOW
from m3_support import M3Fixture
from once.bridge.execution import ExecutionService
from once.bridge.flag_write import make_after
from once.scheduler.service import SchedulerService
from once.store import StoreUnavailable
from once.store.evidence import timestamp
from once.store.maintenance import MaintenanceService
from once.store.queue import EventQueue


class MaintenanceTest(M3Fixture):
    def setUp(self):
        super().setUp()
        self.maintenance = MaintenanceService(self.store)
        self.scope = {"project_id": "demo", "workspace": self.workspace}

    def test_partial_retention_marks_gap_and_disables_dependent_capability(self):
        draft, source = self.taught_version()
        execution = ExecutionService(self.store)
        execution.grant_write(**self.version_args(draft), manifest_digest=draft["manifest_digest"], now=NOW)
        with self.store.database.transaction(write=True) as connection:
            old = timestamp(NOW - timedelta(days=31))
            connection.execute("UPDATE events SET received_at = ? WHERE project_id = ? AND event_id = ?",
                               (old, "demo", self.task["task_id"]))
        result = self.maintenance.prune(**self.scope, days=30, now=NOW)
        self.assertEqual(result["removed"]["events"], 1)
        self.assertGreater(result["removed"]["evidence"], 0)
        self.assertEqual(result["paused_capabilities"], 1)
        self.assertTrue(any(row["reason"] == "retention_pruned" for row in EventQueue(self.store).list_gaps("demo")))
        self.assertEqual(self.registry.list_capabilities(**self.scope)["capabilities"][0]["state"], "paused")
        self.assertEqual(self.store.get_project("demo").mode, "evidence")
        self.assertTrue(any(row["evidence_id"] == source for row in self.evidence.list_for_learning("demo", now=NOW)))

    def test_retention_does_not_touch_other_projects_or_fresh_events(self):
        self.event()
        other = self.root / "other"
        other.mkdir()
        self.store.authorize_project("other", other)
        self.event(project="other", workspace=other)
        result = self.maintenance.prune(**self.scope, days=30, now=NOW)
        self.assertEqual(result["removed"]["events"], 0)
        self.assertEqual(len(self.store.list_events("demo")), 1)
        self.assertEqual(len(self.store.list_events("other")), 1)
        self.assertEqual(self.maintenance.prune(project_id="demo", workspace=other, now=NOW), {"error": "not_authorized"})

    def test_forget_ticket_bound_to_current_project_and_rotates_key(self):
        draft, _ = self.taught_version()
        execution = ExecutionService(self.store)
        execution.plan(**self.scope, request_id="planned", request={"intent": "add_boolean_flag", "key": "mobile.future"}, now=NOW)
        scheduler = SchedulerService(self.store)
        scheduler.create(**self.scope, schedule_id="review", request={"host": "codex", "trigger": {"type": "timer", "at": NOW.isoformat()},
                          "task": {"kind": "review_tasks"}, "ttl_seconds": 60}, now=NOW)
        scheduler.tick(now=NOW)
        old_policy = self.store.get_project("demo")
        EventQueue(self.store).note_unattributed_loss("demo", key_ref=old_policy.key_ref)
        plan = self.maintenance.preview_forget(**self.scope)
        self.assertGreater(plan["counts"]["versions"], 0)
        self.event(session="later")
        self.assertEqual(self.maintenance.forget(**self.scope, ticket=plan["ticket"]), {"error": "stale_cleanup_ticket"})
        plan = self.maintenance.preview_forget(**self.scope)
        before = self.path.read_bytes()
        result = self.maintenance.forget(**self.scope, ticket=plan["ticket"])
        self.assertEqual(result["state"], "forgotten")
        self.assertTrue(all(value == 0 for value in result["remaining"].values()))
        policy = self.store.get_project("demo")
        self.assertEqual(policy.mode, "off")
        self.assertNotEqual(policy.key_ref, old_policy.key_ref)
        self.assertFalse((self.store.keys.root / old_policy.key_ref).exists())
        self.assertEqual(self.path.read_bytes(), before)
        self.store.authorize_project("demo", self.workspace, mode="evidence")
        self.assertEqual(self.store.list_events("demo"), [])
        self.assertEqual(EventQueue(self.store).unattributed_losses("demo"), 0)

    def test_forget_preserves_nested_scope_and_recovers_key_cleanup(self):
        nested = self.workspace / "nested"
        nested.mkdir()
        self.store.authorize_project("child", nested)
        arguments = {"project_id": "child", "workspace": nested}
        old = self.store.get_project("child")
        plan = self.maintenance.preview_forget(**arguments)
        with patch.object(self.store.keys, "remove", side_effect=StoreUnavailable()):
            result = self.maintenance.forget(**arguments, ticket=plan["ticket"])
        self.assertEqual(result["state"], "forgotten_with_residuals")
        self.assertIsNone(self.store.find_context(nested))
        self.assertTrue((self.store.keys.root / old.key_ref).is_file())
        cleaned = self.maintenance.cleanup(**arguments)
        self.assertEqual(cleaned["retired_pending"], 0)
        self.assertFalse((self.store.keys.root / old.key_ref).exists())
        self.assertIsNone(self.store.find_context(nested))

    def test_forget_ticket_rejects_changed_task_and_old_key_cannot_append_loss(self):
        scheduler = SchedulerService(self.store)
        config = {"host": "codex", "trigger": {"type": "event"}, "task": {"kind": "review_tasks"}, "ttl_seconds": 60}
        scheduler.create(**self.scope, schedule_id="review", request=config, now=NOW)
        task = scheduler.trigger_event(**self.scope, schedule_id="review", event_id="fixture", now=NOW)
        old = self.store.get_project("demo")
        preview = self.maintenance.preview_forget(**self.scope)
        scheduler.claim(**self.scope, task_id=task["task_id"], host="codex", consumer_id="host-session", now=NOW)
        self.assertEqual(self.maintenance.forget(**self.scope, ticket=preview["ticket"]), {"error": "stale_cleanup_ticket"})
        preview = self.maintenance.preview_forget(**self.scope)
        self.assertEqual(self.maintenance.forget(**self.scope, ticket=preview["ticket"])["state"], "forgotten")
        queue = EventQueue(self.store)
        queue.note_unattributed_loss("demo", key_ref=old.key_ref)
        self.assertFalse(any(queue.loss_directory.glob("*." + old.key_ref)))
        self.assertEqual(queue.unattributed_losses("demo"), 0)

    def test_registered_artifact_cleanup_preserves_untracked_file(self):
        draft, _ = self.taught_version()
        execution = ExecutionService(self.store)
        execution.grant_write(**self.version_args(draft), manifest_digest=draft["manifest_digest"], now=NOW)
        planned = execution.plan(**self.scope, request_id="suspended", request={"intent": "add_boolean_flag", "key": "mobile.share"}, now=NOW)
        args = self.scope | {"run_id": planned["run_id"], "now": NOW}
        execution.confirm(**args, manifest_digest=draft["manifest_digest"])
        with patch("once.bridge.execution.replace_verified", side_effect=StoreUnavailable()):
            self.assertEqual(execution.apply(**args), {"error": "unavailable"})
        before = self.path.read_bytes()
        registered = self.workspace / (".once-write-" + planned["run_id"])
        registered.write_bytes(make_after(before, "mobile.share", False)[:12])
        registered.chmod(0o600)
        untracked = self.workspace / ".once-write-other"
        untracked.write_text("user file")
        cleaned = self.maintenance.cleanup(**self.scope)
        self.assertEqual(cleaned["artifacts"]["removed"], 1)
        self.assertEqual(cleaned["artifacts"]["untracked"], 1)
        self.assertFalse(registered.exists())
        self.assertEqual(untracked.read_text(), "user file")
        self.assertEqual(self.path.read_bytes(), before)

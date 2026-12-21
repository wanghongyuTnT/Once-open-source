from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

from m2_support import NOW
from m3_support import M3Fixture
from once.bridge.execution import ExecutionService
from once.scheduler.service import SchedulerService
from once.store import StoreUnavailable


class SchedulerTest(M3Fixture):
    def setUp(self):
        super().setUp()
        self.service = SchedulerService(self.store)
        self.scope = {"project_id": "demo", "workspace": self.workspace}

    def create(self, schedule="job", *, host="codex", at=NOW, interval=None, ttl=60, kind="review_tasks", event=False):
        trigger = {"type": "event"} if event else {"type": "timer", "at": at.isoformat()}
        if interval is not None:
            trigger["interval_seconds"] = interval
        task = {"kind": kind}
        if kind == "reuse_flag":
            task["request"] = {"intent": "add_boolean_flag", "key": "mobile.scheduled"}
        return self.service.create(**self.scope, schedule_id=schedule,
                                   request={"host": host, "trigger": trigger, "task": task, "ttl_seconds": ttl}, now=NOW)

    def inbox(self, host="codex", now=NOW):
        return self.service.inbox(**self.scope, host=host, now=now)["tasks"]

    def claim(self, task, *, host="codex", consumer="session-one", now=NOW, lease=20):
        return self.service.claim(**self.scope, task_id=task["task_id"], host=host, consumer_id=consumer,
                                  lease_seconds=lease, now=now)

    def complete(self, claim, *, outcome="reviewed", run_id=None, now=NOW):
        return self.service.complete(**self.scope, task_id=claim["task_id"], ticket=claim["ticket"],
                                     outcome=outcome, run_id=run_id, now=now)

    def test_offline_timer_only_enqueues_once_and_host_pulls_explicitly(self):
        self.assertEqual(self.create(host="claude-code")["state"], "created")
        before = self.path.read_bytes()
        self.assertEqual(self.service.tick(now=NOW)["queued"], 1)
        self.assertEqual(self.service.tick(now=NOW)["queued"], 0)
        self.assertEqual(self.inbox(), [])
        pending = self.inbox("claude-code")
        self.assertEqual(len(pending), 1)
        claim = self.claim(pending[0], host="claude-code")
        self.assertEqual(claim["state"], "claimed")
        self.assertEqual(self.claim(pending[0], host="claude-code")["ticket"], claim["ticket"])
        self.assertEqual(self.claim(pending[0], host="claude-code", consumer="another")["error"], "already_claimed")
        self.assertEqual(self.complete(claim)["state"], "completed")
        self.assertEqual(self.complete(claim)["state"], "completed")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.inbox("claude-code"), [])

    def test_expiry_and_claim_loss_do_not_requeue_business_work(self):
        self.create("expired", ttl=5)
        self.assertEqual(self.service.tick(now=NOW + timedelta(seconds=6))["expired_created"], 1)
        self.assertEqual(self.inbox(now=NOW + timedelta(seconds=6)), [])
        self.create("lease")
        task = self.inbox()[0]
        claim = self.claim(task, lease=5)
        self.service.tick(now=NOW + timedelta(seconds=6))
        self.assertEqual(self.inbox(now=NOW + timedelta(seconds=6)), [])
        self.assertEqual(self.complete(claim, now=NOW + timedelta(seconds=6))["error"], "claim_expired")
        status = self.service.list(**self.scope)["tasks"]
        self.assertEqual({row["state"] for row in status}, {"expired", "unknown"})
        self.assertEqual(self.service.cancel_task(**self.scope, task_id=task["task_id"], now=NOW + timedelta(seconds=6))["state"], "cancelled")

    def test_event_dedup_concurrency_and_recurring_coalescing(self):
        self.create("event-job", event=True)
        def trigger(_):
            return self.service.trigger_event(**self.scope, schedule_id="event-job", event_id="private-event-ref", now=NOW)
        with ThreadPoolExecutor(max_workers=3) as executor:
            results = list(executor.map(trigger, range(3)))
        self.assertEqual(sorted(row["state"] for row in results), ["duplicate", "duplicate", "queued"])
        self.assertEqual(len({row["task_id"] for row in results}), 1)
        self.assertNotIn(b"private-event-ref", self.store.database.path.read_bytes())
        self.create("recurring", interval=10, ttl=30)
        later = NOW + timedelta(seconds=25)
        self.assertEqual(self.service.tick(now=later)["coalesced"], 2)
        self.assertEqual(self.service.tick(now=NOW + timedelta(seconds=31))["coalesced"], 1)
        tasks = [row for row in self.service.list(**self.scope)["tasks"] if row["schedule_id"] == "recurring"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["state"], "pending")

    def test_revoke_and_schedule_pause_invalidate_existing_claims(self):
        self.create("job")
        claim = self.claim(self.inbox()[0])
        result = self.service.set_enabled(**self.scope, schedule_id="job", enabled=False, expected_revision=1, now=NOW)
        self.assertEqual(result["state"], "paused")
        self.assertEqual(self.complete(claim)["error"], "task_unavailable")
        self.create("another")
        self.service.tick(now=NOW)
        self.store.revoke_project("demo")
        self.assertEqual(self.service.inbox(**self.scope, host="codex", now=NOW), {"error": "not_authorized"})
        self.store.authorize_project("demo", self.workspace, mode="evidence")
        self.assertEqual(self.inbox(), [])

    def test_reuse_job_requires_active_claim_and_normal_write_confirmation(self):
        draft, _ = self.taught_version()
        self.create(kind="reuse_flag")
        task = self.inbox()[0]
        execution = ExecutionService(self.store)
        request = task["task"]["request"]
        args = self.scope | {"request_id": task["task_id"], "request": request, "now": NOW}
        self.assertEqual(execution.plan(**args), {"error": "scheduled_task_unavailable"})
        claim = self.claim(task)
        self.assertEqual(execution.plan(**(args | {"request": request | {"key": "mobile.other"}})),
                         {"error": "scheduled_task_mismatch"})
        plan = execution.plan(**args)
        self.assertEqual(plan["state"], "planned")
        run_args = self.scope | {"run_id": plan["run_id"], "now": NOW}
        self.assertEqual(execution.apply(**run_args), {"error": "not_confirmed"})
        self.assertEqual(execution.confirm(**run_args, manifest_digest=draft["manifest_digest"]), {"error": "write_not_granted"})
        self.assertEqual(self.complete(claim, outcome="succeeded", run_id=plan["run_id"])["error"], "verification_required")
        execution.grant_write(**self.version_args(draft), manifest_digest=draft["manifest_digest"], now=NOW)
        self.assertEqual(execution.confirm(**run_args, manifest_digest=draft["manifest_digest"])["state"], "confirmed")
        self.assertEqual(execution.apply(**run_args)["state"], "succeeded")
        self.assertEqual(self.complete(claim, outcome="succeeded", run_id=plan["run_id"])["state"], "completed")
        self.assertEqual(execution.apply(**run_args)["state"], "succeeded")

    def test_pinned_capability_pause_stops_future_occurrences_and_inbox(self):
        draft, _ = self.taught_version()
        self.create("interval", kind="reuse_flag", interval=10)
        self.create("event", kind="reuse_flag", event=True)
        self.service.tick(now=NOW)
        revision = self.registry.list_capabilities(**self.scope)["capabilities"][0]["revision"]
        self.assertEqual(self.publication.pause(**self.version_args(draft), expected_revision=revision)["state"], "paused")
        self.assertEqual(self.service.trigger_event(**self.scope, schedule_id="event", event_id="new-event", now=NOW),
                         {"error": "schedule_unavailable"})
        self.assertEqual(self.service.tick(now=NOW + timedelta(seconds=11))["queued"], 0)
        state = self.service.list(**self.scope)
        self.assertTrue(all(not row["enabled"] and row["disabled_reason"] == "capability_changed" for row in state["schedules"]))
        self.assertEqual([row["state"] for row in state["tasks"]], ["cancelled"])
        self.assertEqual(self.inbox(), [])

    def test_cancelling_or_expiring_claim_blocks_confirmed_run(self):
        draft, _ = self.taught_version()
        self.create(kind="reuse_flag")
        task = self.inbox()[0]
        self.claim(task)
        execution = ExecutionService(self.store)
        plan = execution.plan(**self.scope, request_id=task["task_id"], request=task["task"]["request"], now=NOW)
        execution.grant_write(**self.version_args(draft), manifest_digest=draft["manifest_digest"], now=NOW)
        run_args = self.scope | {"run_id": plan["run_id"], "now": NOW}
        execution.confirm(**run_args, manifest_digest=draft["manifest_digest"])
        before = self.path.read_bytes()
        self.service.cancel_task(**self.scope, task_id=task["task_id"], now=NOW)
        self.assertEqual(execution.apply(**run_args), {"error": "stale_plan"})
        self.assertEqual(self.path.read_bytes(), before)

    def test_expired_claim_can_reconcile_observed_success_without_new_write(self):
        draft, _ = self.taught_version()
        self.create(kind="reuse_flag")
        task = self.inbox()[0]
        claim = self.claim(task, lease=5)
        execution = ExecutionService(self.store)
        plan = execution.plan(**self.scope, request_id=task["task_id"], request=task["task"]["request"], now=NOW)
        execution.grant_write(**self.version_args(draft), manifest_digest=draft["manifest_digest"], now=NOW)
        run_args = self.scope | {"run_id": plan["run_id"]}
        execution.confirm(**run_args, manifest_digest=draft["manifest_digest"], now=NOW)
        with patch.object(execution, "_complete", side_effect=StoreUnavailable()):
            self.assertEqual(execution.apply(**run_args, now=NOW), {"error": "unavailable"})
        bytes_after = self.path.read_bytes()
        late = NOW + timedelta(seconds=6)
        self.assertEqual(execution.apply(**run_args, now=late), {"error": "stale_plan"})
        self.assertEqual(execution.reconcile(**run_args, now=late)["state"], "succeeded")
        self.assertEqual(self.complete(claim, outcome="succeeded", run_id=plan["run_id"], now=late)["state"], "completed")
        self.assertEqual(self.path.read_bytes(), bytes_after)

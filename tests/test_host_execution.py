from concurrent.futures import ThreadPoolExecutor
import json
from unittest.mock import patch

from m2_support import NOW
from m3_support import M3Fixture
from once.bridge.execution import ExecutionService
from once.bridge import flag_write
from once.bridge.flag_write import make_after
from once.bridge.reuse import ReuseService
from once.store import EventStore, StoreUnavailable


class HostExecutionTest(M3Fixture):
    def setUp(self):
        super().setUp()
        self.draft, _ = self.taught_version()
        self.execution = ExecutionService(self.store)

    def plan(self, request_id="once-request-1", key="mobile.share", **overrides):
        return self.execution.plan(project_id="demo", workspace=self.workspace, request_id=request_id,
                                   request={"intent": "add_boolean_flag", "key": key} | overrides, now=NOW)

    def grant(self):
        return self.execution.grant_write(**self.version_args(self.draft), manifest_digest=self.draft["manifest_digest"], now=NOW)

    def args(self, run):
        return {"project_id": "demo", "workspace": self.workspace, "run_id": run["run_id"]}

    def confirm(self, run):
        return self.execution.confirm(**self.args(run), manifest_digest=self.draft["manifest_digest"], now=NOW)

    def apply(self, run):
        return self.execution.apply(**self.args(run), now=NOW)

    def ready_run(self):
        self.grant()
        run = self.plan()
        self.assertEqual(self.confirm(run)["state"], "confirmed")
        return run

    def test_explicit_grant_and_confirmation_before_file_write(self):
        before = self.path.read_bytes()
        run = self.plan()
        self.assertEqual(run["state"], "planned")
        self.assertEqual(run["preview"]["add"], {"mobile.share": False})
        self.assertEqual(self.apply(run), {"error": "not_confirmed"})
        self.assertEqual(self.confirm(run), {"error": "write_not_granted"})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.grant()["state"], "granted")
        self.assertEqual(self.confirm(run)["state"], "confirmed")
        result = self.apply(run)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(json.loads(self.path.read_text())["flags"], {"home.tip": True, "mobile.speed": False, "mobile.share": False})
        self.assertEqual(self.path.read_bytes(), make_after(before, "mobile.share", False))
        after = self.path.read_bytes()
        self.assertEqual(self.apply(run)["state"], "succeeded")
        self.assertEqual(self.plan()["run_id"], run["run_id"])
        self.assertEqual(self.path.read_bytes(), after)

    def test_reused_request_id_cannot_change_input(self):
        self.plan()
        self.assertEqual(self.plan(key="mobile.other"), {"error": "run_conflict"})

    def test_workspace_drift_before_confirmation_and_before_apply(self):
        self.grant()
        run = self.plan()
        changed = '{"layout":"flags-v1","flags":{"new.external":true}}'
        self.path.write_text(changed)
        self.assertEqual(self.confirm(run)["reason"], "workspace_drift")
        self.assertEqual(self.path.read_text(), changed)
        another = self.plan(request_id="another-request")
        self.assertEqual(self.confirm(another)["state"], "confirmed")
        self.path.write_text(changed + "\n")
        self.assertEqual(self.apply(another)["reason"], "workspace_drift")
        self.assertEqual(self.path.read_text(), changed + "\n")

    def test_revoked_grant_cannot_resume_confirmed_run(self):
        run = self.ready_run()
        before = self.path.read_bytes()
        self.execution.revoke_write(**self.version_args(self.draft))
        self.assertEqual(self.apply(run), {"error": "write_not_granted"})
        self.grant()
        self.assertEqual(self.apply(run), {"error": "stale_plan"})
        self.assertEqual(self.path.read_bytes(), before)

    def test_crash_after_replace_recovers_by_comparing_expected_digest(self):
        run = self.ready_run()
        with patch.object(self.execution, "_complete", side_effect=StoreUnavailable()):
            self.assertEqual(self.apply(run), {"error": "unavailable"})
        after = self.path.read_bytes()
        self.assertIn(b"mobile.share", after)
        self.assertEqual(self.execution.status(**self.args(run))["state"], "applying")
        recovered = self.apply(run)
        self.assertEqual(recovered["state"], "succeeded")
        self.assertEqual(self.path.read_bytes(), after)

    def test_concurrent_apply_serializes_and_reconciles(self):
        run = self.ready_run()
        with ThreadPoolExecutor(max_workers=3) as executor:
            results = list(executor.map(lambda _: self.apply(run), range(3)))
        self.assertEqual({result["state"] for result in results}, {"succeeded"})
        self.assertEqual(len(json.loads(self.path.read_text())["flags"]), 3)

    def test_reconcile_host_supplied_exact_plan_and_symlink_refusal(self):
        run = self.ready_run()
        after = make_after(self.path.read_bytes(), "mobile.share", False)
        self.path.write_bytes(after)
        self.assertEqual(self.execution.reconcile(**self.args(run), now=NOW)["state"], "succeeded")
        outside = self.root / "outside.json"
        outside.write_bytes(after)
        self.path.unlink()
        self.path.symlink_to(outside)
        self.assertEqual(self.plan(request_id="new-request", key="mobile.other")["reason"], "invalid_registry")
        self.assertEqual(outside.read_bytes(), after)

    def test_scope_swapped_during_last_file_check_does_not_write_either_directory(self):
        scope = self.workspace.resolve()
        snapshot = flag_write.read_snapshot(scope)
        moved = self.root / "original-work"
        outside = self.root / "other-work"
        outside.mkdir()
        (outside / "flags.json").write_bytes(snapshot.raw)
        read_at = flag_write._read_at

        def swap(directory):
            current = read_at(directory)
            scope.rename(moved)
            scope.symlink_to(outside, target_is_directory=True)
            return current

        with patch.object(flag_write, "_read_at", side_effect=swap):
            with self.assertRaises(flag_write.WorkspaceDrift):
                flag_write.replace_verified(scope, snapshot, make_after(snapshot.raw, "mobile.share", False))
        self.assertEqual((moved / "flags.json").read_bytes(), snapshot.raw)
        self.assertEqual((outside / "flags.json").read_bytes(), snapshot.raw)
        self.assertEqual([item.name for item in moved.iterdir()], ["flags.json"])

    def test_v6_database_upgrade_keeps_validated_preview_without_write_grant(self):
        with self.store.database.transaction(write=True) as connection:
            for table in ("workflow_feedback", "workflow_imports", "workflow_reuse", "workflow_observations", "workflow_turns", "workflows", "procedure_observations", "procedures", "daily_turns", "daily_projects", "retired_keys", "scheduled_tasks", "schedules", "corrections", "run_steps", "runs", "execution_grants"):
                connection.execute(f"DROP TABLE {table}")
            connection.execute("PRAGMA user_version = 6")
        migrated = EventStore(self.store.database.path.parent)
        match = ReuseService(migrated).discover(project_id="demo", workspace=self.workspace, now=NOW,
                                               request={"intent": "add_boolean_flag", "key": "mobile.share"})
        self.assertEqual(match["state"], "matched")
        self.assertEqual(match["match"]["manifest_digest"], self.draft["manifest_digest"])
        self.execution = ExecutionService(migrated)
        run = self.plan()
        self.assertFalse(run["write_authorized"])
        self.assertEqual(self.confirm(run), {"error": "write_not_granted"})

    def test_recovery_removes_registered_partial_artifact_and_applies_once(self):
        run = self.ready_run()
        before = self.path.read_bytes()
        updated = make_after(before, "mobile.share", False)
        with patch("once.bridge.execution.replace_verified", side_effect=StoreUnavailable()):
            self.assertEqual(self.apply(run), {"error": "unavailable"})
        temporary = self.workspace / (".once-write-" + run["run_id"])
        temporary.write_bytes(updated[:17])
        temporary.chmod(0o600)
        self.assertEqual(self.apply(run)["state"], "succeeded")
        self.assertEqual(self.path.read_bytes(), updated)
        self.assertFalse(temporary.exists())

    def test_unrecognized_artifact_is_preserved_and_does_not_allow_write(self):
        run = self.ready_run()
        before = self.path.read_bytes()
        temporary = self.workspace / (".once-write-" + run["run_id"])
        temporary.write_bytes(b"other-user-content")
        temporary.chmod(0o600)
        result = self.apply(run)
        self.assertEqual(result["reason"], "unverified_artifact")
        self.assertEqual(temporary.read_bytes(), b"other-user-content")
        self.assertEqual(self.path.read_bytes(), before)

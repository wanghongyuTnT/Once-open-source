from m2_support import NOW
from m3_support import M3Fixture
from once.bridge.execution import ExecutionService
from once.bridge.reuse import ReuseService
from once.registry.corrections import CorrectionService


class CorrectionTest(M3Fixture):
    def setUp(self):
        super().setUp()
        self.initial = self.freeze()
        self.activate(self.initial)
        self.old_source = self.teach_default("mobile", False)
        self.web_source = self.teach_default("web", True)
        self.current = self.freeze([
            {"module": "mobile", "value": False, "source_ref": self.old_source},
            {"module": "web", "value": True, "source_ref": self.web_source},
        ])
        self.activate(self.current)
        self.corrections = CorrectionService(self.store)
        self.execution = ExecutionService(self.store)

    def discover(self, key="mobile.share", **overrides):
        return ReuseService(self.store).discover(project_id="demo", workspace=self.workspace, now=NOW,
                            request={"intent": "add_boolean_flag", "key": key} | overrides)

    def correction_packet(self, event=None, **overrides):
        event = event or self.event(session="correction")
        arguments = self.version_args(self.current) | {"event_id": event, "now": NOW} | overrides
        return arguments, self.corrections.prepare(**arguments)

    def response(self, packet, **overrides):
        return {"ticket": packet["ticket"], "module": "mobile", "source_ref": self.old_source,
                "value": True, "explicit_wins": True} | overrides

    def correct(self):
        arguments, packet = self.correction_packet()
        self.assertEqual(packet["state"], "ready")
        result = self.corrections.submit(**arguments, response=self.response(packet))
        self.assertEqual(result["state"], "recorded", result)
        self.event("Stop", session="correction")
        return result

    def plan(self, request_id, key="mobile.share", **overrides):
        return self.execution.plan(project_id="demo", workspace=self.workspace, request_id=request_id, now=NOW,
                            request={"intent": "add_boolean_flag", "key": key} | overrides)

    def run_args(self, run):
        return {"project_id": "demo", "workspace": self.workspace, "run_id": run["run_id"], "now": NOW}

    def grant(self, draft):
        return self.execution.grant_write(**self.version_args(draft), manifest_digest=draft["manifest_digest"], now=NOW)

    def confirm(self, run, draft):
        return self.execution.confirm(**self.run_args(run), manifest_digest=draft["manifest_digest"])

    def index(self):
        return self.registry.list_capabilities(project_id="demo", workspace=self.workspace)["capabilities"][0]

    def corrected_version(self, correction):
        return self.freeze([
            {"module": "mobile", "value": True, "source_ref": correction["replacement_ref"]},
            {"module": "web", "value": True, "source_ref": self.web_source},
        ])

    def test_correction_blocks_old_implicit_rule_and_run_only_in_its_module(self):
        self.grant(self.current)
        affected = self.plan("affected-run")
        web_run = self.plan("other-module-run", key="web.share")
        self.assertEqual(self.confirm(affected, self.current)["state"], "confirmed")
        self.assertEqual(self.confirm(web_run, self.current)["state"], "confirmed")
        before = self.path.read_bytes()
        correction = self.correct()
        self.assertEqual(self.index()["state"], "enabled")
        self.assertEqual(self.discover()["preview"]["reason"], "pending_correction")
        self.assertEqual(self.discover(default=False)["preview"]["add"], {"mobile.share": False})
        self.assertEqual(self.discover("web.share")["preview"]["add"], {"web.share": True})
        self.assertEqual(self.plan("new-affected")["reason"], "pending_correction")
        self.assertEqual(self.execution.apply(**self.run_args(affected)), {"error": "stale_plan"})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.execution.apply(**self.run_args(web_run))["state"], "succeeded")
        packet = self.learning.prepare(project_id="demo", task_id=self.task["task_id"], workspace=self.workspace, now=NOW)
        refs = {row["ref"] for row in packet["evidence"]}
        self.assertNotIn(self.old_source, refs)
        self.assertIn(correction["replacement_ref"], refs)
        self.assertIn(self.web_source, refs)

    def test_new_version_uses_replacement_on_new_input_and_retains_other_module(self):
        correction = self.correct()
        new = self.corrected_version(correction)
        self.activate(new)
        match = self.discover("mobile.feedback")
        self.assertEqual(match["match"]["version"], new["version"])
        self.assertEqual(match["preview"]["add"], {"mobile.feedback": True})
        self.assertEqual(self.discover("mobile.feedback", default=False)["preview"]["add"], {"mobile.feedback": False})
        self.assertEqual(self.discover("web.feedback")["preview"]["add"], {"web.feedback": True})
        self.assertEqual(self.discover("mobilex.feedback")["preview"]["reason"], "missing_default")
        self.grant(new)
        run = self.plan("third-heldout-task", key="mobile.feedback")
        self.confirm(run, new)
        self.assertEqual(self.execution.apply(**self.run_args(run))["verification"]["outcome"], "passed")
        self.assertIn(b'"mobile.feedback": true', self.path.read_bytes())
        audit = self.corrections.list(project_id="demo", workspace=self.workspace)["corrections"]
        self.assertEqual(audit[0]["state"], "applied")
        self.assertEqual(audit[0]["candidate_version"], new["version"])

    def test_correction_is_scoped_ticket_bound_and_idempotent(self):
        arguments, packet = self.correction_packet()
        self.assertEqual(self.corrections.submit(**arguments, response=self.response(packet, module="web")),
                         {"error": "invalid_default_scope"})
        self.assertEqual(self.corrections.submit(**arguments, response=self.response(packet, ticket="0" * 64)),
                         {"error": "stale_request"})
        response = self.response(packet)
        recorded = self.corrections.submit(**arguments, response=response)
        self.assertEqual(recorded["state"], "recorded")
        duplicate = self.corrections.submit(**arguments, response=response)
        self.assertEqual(duplicate["state"], "duplicate")
        self.assertEqual(duplicate["correction_id"], recorded["correction_id"])
        other_arguments, other_packet = self.correction_packet()
        self.assertEqual(self.corrections.submit(**other_arguments, response=self.response(other_packet)),
                         {"error": "correction_conflict"})
        self.store.pause_project("demo")
        self.assertEqual(self.corrections.prepare(**arguments), {"error": "not_authorized"})
        self.store.resume_project("demo")
        self.assertEqual(self.corrections.submit(**arguments, response=response), {"error": "stale_request"})

    def test_untrusted_or_excluded_event_cannot_correct_default(self):
        replay = self.event(session="replay", source="replay")
        self.assertEqual(self.correction_packet(replay)[1], {"error": "invalid_teaching_event"})
        event = self.event(session="excluded")
        self.add(event, "exclusion", {"reason": "wrong_path"})
        self.assertEqual(self.correction_packet(event)[1], {"error": "invalid_teaching_event"})
        self.assertEqual(self.discover()["preview"]["add"], {"mobile.share": False})

    def test_published_rollback_and_pause_are_revision_checked(self):
        correction = self.correct()
        new = self.corrected_version(correction)
        self.activate(new)
        self.grant(new)
        planned = self.plan("new-version-pending")
        self.confirm(planned, new)
        stored = self.path.read_bytes()
        revision = self.index()["revision"]
        options = {"manifest_digest": self.current["manifest_digest"], "expected_revision": revision, "now": NOW}
        self.assertEqual(self.publication.rollback(**self.version_args(self.current), **options),
                         {"error": "superseded_version"})
        options["manifest_digest"] = self.initial["manifest_digest"]
        self.assertEqual(self.publication.rollback(**self.version_args(self.initial), **(options | {"expected_revision": revision - 1})),
                         {"error": "conflict"})
        rolled_back = self.publication.rollback(**self.version_args(self.initial), **options)
        self.assertEqual(rolled_back["state"], "enabled")
        self.assertEqual(self.discover()["preview"]["reason"], "missing_default")
        self.assertEqual(self.execution.apply(**self.run_args(planned)), {"error": "stale_plan"})
        self.assertEqual(self.path.read_bytes(), stored)
        fresh = self.plan("rollback-explicit", default=True)
        self.assertEqual(self.confirm(fresh, self.initial), {"error": "write_not_granted"})
        stopped = self.publication.pause(**self.version_args(self.initial), expected_revision=rolled_back["revision"])
        self.assertEqual(stopped["state"], "paused")
        self.assertEqual(self.discover()["reason"], "no_enabled_capability")
        resumed = self.publication.activate(**self.version_args(self.initial), manifest_digest=self.initial["manifest_digest"],
                                           expected_revision=stopped["revision"], now=NOW)
        self.assertEqual(resumed["state"], "enabled")
        self.assertEqual(self.discover()["preview"]["reason"], "missing_default")
        self.assertEqual(self.confirm(fresh, self.initial), {"error": "write_not_granted"})

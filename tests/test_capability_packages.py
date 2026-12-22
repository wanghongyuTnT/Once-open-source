from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import shutil
import sqlite3
import threading
import time
from unittest.mock import patch

from m2_support import M2Fixture, NOW
from once.adapters.codex.plugin import build_plugin
from once.learning.extract import LearningService
from once.learning.teaching import TeachingService
from once.registry.capabilities import CapabilityRegistry
from once.registry.flag_workflow import preview_workflow, resolve_tool
from once.registry.package import verify_bundle
from once.store import StoreUnavailable
from once.store import EventStore
from once.store.database import _MIGRATIONS


class CapabilityPackageTest(M2Fixture):
    def setUp(self):
        super().setUp()
        self.learning = LearningService(self.store)
        self.registry = CapabilityRegistry(self.store)

    def packet(self, task):
        return self.learning.prepare(project_id="demo", task_id=task["task_id"], workspace=self.workspace, now=NOW)

    def freeze(self, task, defaults=(), response=None):
        if response is None:
            response = self.proposal(self.packet(task), task, defaults)
        return self.registry.submit(project_id="demo", task_id=task["task_id"], workspace=self.workspace,
                                    response=response, now=NOW)

    def get(self, version):
        return self.registry.get_version(project_id="demo", capability_id="demo.add-flag", version=version,
                                         workspace=self.workspace)

    def teach(self, module="mobile", value=False):
        event = self.event(session="teaching")
        service = TeachingService(self.store)
        packet = service.prepare(project_id="demo", event_id=event, workspace=self.workspace)
        result = service.submit(project_id="demo", event_id=event, workspace=self.workspace, now=NOW,
                                response={"ticket": packet["ticket"], "module": module, "value": value, "explicit_wins": True})
        return result["evidence_id"]

    def test_first_draft_is_versioned_and_idempotent(self):
        task = self.successful_task()
        response = self.proposal(self.packet(task), task)
        first = self.freeze(task, response=response)
        retry = self.freeze(task, response=response)
        self.assertEqual(first["state"], "draft")
        self.assertEqual(retry["state"], "duplicate")
        self.assertEqual((first["version"], first["manifest_digest"]), (retry["version"], retry["manifest_digest"]))
        version = self.get(1)
        self.assertEqual(version["state"], "draft")
        self.assertEqual(version["manifest"]["defaults"], [])
        self.assertEqual(version["manifest"]["permissions"], ["preview_only"])
        self.assertEqual(version["manifest"]["evidence"]["proof"]["change_ref"], task["change"])
        index = self.registry.list_capabilities(project_id="demo", workspace=self.workspace)["capabilities"]
        self.assertEqual(len(index), 1)
        self.assertIsNone(index[0]["active_version"])

    def test_teaching_freezes_new_immutable_version(self):
        task = self.successful_task()
        self.freeze(task)
        original = self.get(1)
        source = self.teach()
        result = self.freeze(task, [{"module": "mobile", "value": False, "source_ref": source}])
        self.assertEqual(result["version"], 2)
        self.assertEqual(self.get(2)["manifest"]["parent_version"], 1)
        self.assertEqual(self.get(2)["manifest"]["defaults"][0]["source_ref"], source)
        self.assertEqual(self.get(1)["manifest"], original["manifest"])
        self.assertEqual(self.get(1)["manifest_digest"], original["manifest_digest"])
        with self.assertRaises(StoreUnavailable):
            with self.store.database.transaction(write=True) as connection:
                connection.execute("UPDATE versions SET manifest_json = '{}' WHERE project_id = 'demo' AND version = 1")

    def test_preview_uses_registered_tools_and_preserves_input(self):
        task = self.successful_task()
        self.freeze(task)
        first = self.get(1)["manifest"]
        source = self.teach()
        self.freeze(task, [{"module": "mobile", "value": False, "source_ref": source}])
        second = self.get(2)["manifest"]
        registry = {"layout": "flags-v1", "flags": {"home.tip": True, "mobile.speed": False}}
        before = json.dumps(registry, sort_keys=True)
        request = {"intent": "add_boolean_flag", "key": "mobile.share"}
        self.assertEqual(preview_workflow(first, request, registry, project_id="demo")["reason"], "missing_default")
        preview = preview_workflow(second, request, registry, project_id="demo")
        self.assertEqual(preview["add"], {"mobile.share": False})
        self.assertEqual(preview["source"], source)
        self.assertEqual(preview_workflow(second, request | {"default": True}, registry, project_id="demo")["add"],
                         {"mobile.share": True})
        for key in ("web.share", "mobilex.share"):
            self.assertEqual(preview_workflow(second, request | {"key": key}, registry, project_id="demo")["reason"],
                             "missing_default")
        self.assertEqual(preview_workflow(second, request | {"default": 1}, registry, project_id="demo")["reason"],
                         "invalid_boolean")
        self.assertEqual(preview_workflow(second, request | {"key": "mobile.speed"}, registry, project_id="demo")["reason"],
                         "existing_key")
        self.assertEqual(preview_workflow(second, request, registry, project_id="other")["reason"], "different_project")
        self.assertEqual(preview_workflow(second, request | {"intent": "modify_flag"}, registry, project_id="demo")["reason"],
                         "intent_mismatch")
        self.assertEqual(preview_workflow(second, request, registry | {"layout": "flags-v2"}, project_id="demo")["reason"],
                         "unsupported_layout")
        self.assertEqual(json.dumps(registry, sort_keys=True), before)
        for step in second["steps"]:
            if "tool_id" in step:
                self.assertTrue(callable(resolve_tool(step["tool_id"])))
        self.assertIsNone(resolve_tool("run_shell_string"))

    def test_package_is_deterministic_and_refuses_overwrite(self):
        task = self.successful_task()
        self.freeze(task)
        version = self.get(1)
        output = self.root / "bundle"
        result = self.registry.export(project_id="demo", capability_id="demo.add-flag", version=1,
                                      workspace=self.workspace, output=output)
        self.assertEqual(result["state"], "exported")
        self.assertTrue(verify_bundle(output, version["manifest"], version["manifest_digest"]))
        text = (output / "SKILL.md").read_text()
        self.assertIn("capability-preview", text)
        self.assertIn(version["manifest_digest"], text)
        self.assertNotIn("PRIVATE_FIXTURE", text)
        self.assertTrue((output / "tools" / "registry.json").is_file())
        self.assertTrue((output / "checks" / "registry.json").is_file())
        self.assertEqual(self.registry.export(project_id="demo", capability_id="demo.add-flag", version=1,
                                             workspace=self.workspace, output=output), {"error": "output_exists"})
        (output / "SKILL.md").write_text(text + "\nchanged")
        self.assertFalse(verify_bundle(output, version["manifest"], version["manifest_digest"]))
        second_output = self.root / "frozen-copy"
        with patch("once.registry.capabilities.bundle_files", side_effect=AssertionError("frozen package was regenerated")):
            self.assertEqual(self.registry.export(project_id="demo", capability_id="demo.add-flag", version=1,
                                                 workspace=self.workspace, output=second_output)["state"], "exported")
        self.assertTrue(verify_bundle(second_output, version["manifest"], version["manifest_digest"]))

    def test_concurrent_submission_and_scope_recheck(self):
        task = self.successful_task()
        response = self.proposal(self.packet(task), task)
        with ThreadPoolExecutor(max_workers=3) as executor:
            results = list(executor.map(lambda _: self.freeze(task, response=response), range(6)))
        self.assertEqual([result.get("state") for result in results].count("draft"), 1, results)
        self.assertTrue(all(result.get("state") in ("draft", "duplicate") for result in results), results)
        self.assertEqual({result["version"] for result in results}, {1})
        other = self.root / "outside"
        other.mkdir()
        self.assertEqual(self.registry.get_version(project_id="demo", capability_id="demo.add-flag", version=1,
                                                  workspace=other), {"error": "not_authorized"})
        self.store.revoke_project("demo")
        self.assertEqual(self.freeze(task, response=response), {"error": "not_authorized"})

    def test_explicit_submission_waits_for_short_competing_writer(self):
        task = self.successful_task()
        response = self.proposal(self.packet(task), task)
        started = threading.Event()

        def submit():
            started.set()
            return self.freeze(task, response=response)

        with ThreadPoolExecutor(max_workers=1) as executor:
            with self.store.database.transaction(write=True):
                future = executor.submit(submit)
                self.assertTrue(started.wait(1))
                time.sleep(0.4)
            self.assertEqual(future.result(timeout=3)["state"], "draft")

    def test_plugin_contains_host_learning_skill_and_fixed_cli(self):
        root = build_plugin(self.root / "plugin")
        skill = root / "skills" / "once-learn" / "SKILL.md"
        text = skill.read_text()
        self.assertIn("learn-prepare", text)
        self.assertIn("teach-submit", text)
        self.assertIn("scripts/once_cli.py", text)
        self.assertTrue((root / "scripts" / "once_cli.py").is_file())
        self.assertEqual(json.loads((root / ".codex-plugin" / "plugin.json").read_text())["skills"], "./skills/")

    def test_migrate_real_v4_schema_preserves_sources_for_learning(self):
        task = self.successful_task()
        legacy = self.root / "v4-data"
        legacy.mkdir()
        shutil.copytree(self.root / "data" / "keys", legacy / "keys")
        with closing(sqlite3.connect(legacy / "once.sqlite3")) as target:
            for migration in _MIGRATIONS[:4]:
                for statement in migration:
                    target.execute(statement)
            with self.store.database.transaction() as connection:
                for table in ("projects", "events", "evidence"):
                    for row in connection.execute(f"SELECT * FROM {table}"):
                        target.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in row)})", tuple(row))
            target.execute("PRAGMA user_version = 4")
            target.commit()
        upgraded = EventStore(legacy)
        packet = LearningService(upgraded).prepare(project_id="demo", task_id=task["task_id"], workspace=self.workspace, now=NOW)
        self.assertEqual(packet["state"], "ready")
        registry = CapabilityRegistry(upgraded)
        draft = registry.submit(project_id="demo", task_id=task["task_id"], workspace=self.workspace,
                                response=self.proposal(packet, task), now=NOW)
        self.assertEqual(draft["version"], 1)
        with upgraded.database.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], len(_MIGRATIONS))
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

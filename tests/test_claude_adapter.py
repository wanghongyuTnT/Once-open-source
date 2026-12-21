import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from once.adapters.claude.events import normalize_event
from once.adapters.claude.hook import capture_event, observe
from once.adapters.claude.plugin import build_plugin
from once.adapters.codex.events import normalize_event as normalize_codex
from once.adapters.history import import_history
from once.domain.events import EVENT_FIELDS, valid_minimal_event
from once.store import EventStore
from once.store.queue import EventQueue


KEY = bytes(range(32))
CONTEXT = {"project_id": "demo", "authorized": True, "project_key": KEY, "delivery_id": "synthetic-delivery"}
REQUEST = {"session_id": "PRIVATE_SESSION", "hook_event_name": "UserPromptSubmit", "prompt": "PRIVATE_FIXTURE"}
TOOL = {"session_id": "PRIVATE_SESSION", "hook_event_name": "PostToolUse", "tool_name": "Edit",
        "tool_use_id": "PRIVATE_TOOL_ID", "tool_input": {"file": "PRIVATE_FIXTURE"}, "tool_response": "PRIVATE_FIXTURE"}


class ClaudeAdapterTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.data = self.root / "data"
        self.store = EventStore(self.data)
        self.store.authorize_project("demo", self.workspace, mode="evidence")
        self.context = self.store.capture_context("demo", self.workspace)
        self.queue = EventQueue(self.store)

    def test_minimal_events_and_host_bound_references(self):
        request = normalize_event(REQUEST, **CONTEXT)
        codex = normalize_codex(REQUEST, **CONTEXT)
        self.assertEqual(set(request), set(EVENT_FIELDS))
        self.assertTrue(valid_minimal_event(request, "demo"))
        self.assertEqual(request["host"], "claude-code")
        self.assertNotEqual(request["session_ref"], codex["session_ref"])
        self.assertNotEqual(request["event_id"], codex["event_id"])
        self.assertEqual(normalize_event(REQUEST | {"project_id": "other", "authorized": False}, **CONTEXT), request)
        self.assertEqual(normalize_event(None, **(CONTEXT | {"authorized": 1})), {"error": "not_authorized"})
        self.assertNotIn("PRIVATE", json.dumps(request))

    def test_native_tool_id_deduplicates_and_failure_is_separate(self):
        event = normalize_event(TOOL, **CONTEXT)
        same = normalize_event(TOOL | {"tool_response": "changed"}, **(CONTEXT | {"delivery_id": "another"}))
        self.assertEqual(event, same)
        self.assertEqual(event["tool"], "patch")
        failed = normalize_event(TOOL | {"hook_event_name": "PostToolUseFailure"}, **CONTEXT)
        self.assertEqual(failed["kind"], "tool_finished")
        self.assertNotEqual(failed["event_id"], event["event_id"])
        self.assertEqual(normalize_event(TOOL | {"tool_use_id": None}, **CONTEXT), {"error": "invalid_event"})
        self.assertNotIn("PRIVATE", json.dumps([event, failed]))
        self.assertEqual(normalize_event(REQUEST | {"hook_event_name": "SessionStart"}, **CONTEXT), {"error": "unsupported_event"})

    def test_both_hosts_share_queue_with_independent_sessions(self):
        first = capture_event(self.queue, TOOL, self.context, delivery_id="one")
        self.assertEqual(first["state"], "queued")
        self.assertEqual(capture_event(self.queue, TOOL, self.context, delivery_id="two")["state"], "duplicate")
        from once.adapters.codex.hook import capture_event as codex_capture
        self.assertEqual(codex_capture(self.queue, REQUEST, self.context, delivery_id="one")["state"], "queued")
        self.assertEqual(self.queue.drain()["recorded"], 2)
        self.assertEqual({row["host"] for row in self.store.list_events("demo")}, {"codex", "claude-code"})
        self.assertNotIn(b"PRIVATE_TOOL_ID", self.store.database.path.read_bytes())

    def test_unauthorized_and_claimed_directory_mismatch(self):
        class Unreadable(io.BytesIO):
            def read(self, *args):
                raise AssertionError("unauthorized payload read")
        outside = self.root / "outside"
        outside.mkdir()
        self.assertEqual(observe(Unreadable(), self.data, outside), {"error": "not_authorized"})
        incoming = json.dumps(REQUEST | {"cwd": str(outside)}).encode()
        self.assertEqual(observe(io.BytesIO(incoming), self.data, self.workspace), {"error": "scope_mismatch"})
        child = self.workspace / "nested"
        child.mkdir()
        self.store.authorize_project("child", child)
        self.store.revoke_project("child")
        self.assertEqual(observe(io.BytesIO(json.dumps(REQUEST | {"cwd": str(child)}).encode()), self.data, self.workspace),
                         {"error": "scope_mismatch"})
        self.assertEqual(self.queue.pending_count("demo"), 0)

    def test_plugin_is_native_and_observer_is_silent(self):
        plugin = build_plugin(self.root / "plugin")
        manifest = json.loads((plugin / ".claude-plugin" / "plugin.json").read_text())
        self.assertEqual(manifest["name"], "once")
        hooks = json.loads((plugin / "hooks" / "hooks.json").read_text())["hooks"]
        self.assertEqual(set(hooks), {"UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "Stop"})
        self.assertTrue((plugin / "skills" / "once-learn" / "SKILL.md").is_file())
        environment = dict(os.environ, ONCE_DATA_DIR=str(self.data))
        result = subprocess.run([sys.executable, "-B", str(plugin / "hooks" / "observe.py")],
                                input=json.dumps(REQUEST | {"cwd": str(self.workspace)}), text=True, capture_output=True,
                                env=environment, cwd=self.workspace, check=True, timeout=5)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.queue.drain()["recorded"], 1)

    def test_explicit_claude_export_import_is_idempotent(self):
        path = self.root / "export.jsonl"
        rows = [{"format": "once.claude-code.hook-export", "version": 1, "project_id": "demo", "export_id": "fixture"},
                {"record_id": "request", "payload": REQUEST},
                {"record_id": "tool", "payload": TOOL},
                {"record_id": "stop", "payload": REQUEST | {"hook_event_name": "Stop"}}]
        path.write_text("\n".join(json.dumps(row) for row in rows))
        result = import_history(self.store, path, project_id="demo", workspace=self.workspace)
        self.assertEqual(result["recorded"], 3)
        self.assertEqual(import_history(self.store, path, project_id="demo", workspace=self.workspace)["duplicate"], 3)
        self.assertEqual({row["host"] for row in self.store.list_events("demo")}, {"claude-code"})
        self.assertNotIn(b"PRIVATE_FIXTURE", self.store.database.path.read_bytes())

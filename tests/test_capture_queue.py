from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from once.adapters.codex.hook import capture_event, observe
from once.adapters.codex.plugin import build_marketplace, build_plugin
from once.store import EventStore
from once.store.queue import EventQueue


REQUEST = {"hook_event_name": "UserPromptSubmit", "session_id": "PRIVATE_SESSION",
           "prompt": "PRIVATE_FIXTURE"}


class CaptureQueueTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.data = self.root / "data"
        self.store = EventStore(self.data, timeout=0.05)
        self.policy = self.store.authorize_project("demo", self.workspace)
        self.context = self.store.capture_context("demo", self.workspace)
        self.queue = EventQueue(self.store, capacity=2)

    def enqueue(self, delivery="delivery-01", payload=REQUEST):
        return capture_event(self.queue, payload, self.context, delivery_id=delivery)

    def test_queue_survives_restart_and_duplicate(self):
        first = self.enqueue()
        self.assertEqual(first["state"], "queued")
        self.assertEqual(self.enqueue(payload=REQUEST | {"prompt": "other"})["state"], "duplicate")
        self.assertEqual(self.store.list_events("demo"), [])
        reopened = EventQueue(EventStore(self.data))
        self.assertEqual(reopened.pending_count("demo"), 1)
        self.assertEqual(reopened.drain()["recorded"], 1)
        self.assertEqual(reopened.pending_count("demo"), 0)
        self.assertEqual(self.enqueue()["state"], "duplicate")
        self.assertEqual(len(self.store.list_events("demo")), 1)
        self.assertNotIn(b"PRIVATE_FIXTURE", self.store.database.path.read_bytes())
        self.assertNotIn(b"PRIVATE_SESSION", self.store.database.path.read_bytes())

    def test_capacity_records_gap_and_does_not_drop_older_items(self):
        first = self.enqueue("one")
        second = self.enqueue("two")
        self.assertEqual(self.enqueue("three"), {"error": "queue_full"})
        self.assertEqual(self.enqueue("four"), {"error": "queue_full"})
        self.assertEqual(self.queue.pending_count("demo"), 2)
        gaps = self.queue.list_gaps("demo")
        self.assertEqual([(gap["reason"], gap["count"]) for gap in gaps], [("queue_full", 2)])
        self.queue.drain()
        self.assertEqual([row["event_id"] for row in self.store.list_events("demo")],
                         [first["event_id"], second["event_id"]])

    def test_pause_after_enqueue_prevents_revival(self):
        self.enqueue()
        self.store.pause_project("demo")
        self.store.resume_project("demo")
        self.assertEqual(self.enqueue("late"), {"error": "not_authorized"})
        result = self.queue.drain()
        self.assertEqual(result["discarded"], 1)
        self.assertEqual(self.store.list_events("demo"), [])
        self.assertEqual(self.queue.list_gaps("demo")[0]["reason"], "consent_changed")

    def test_workers_drain_each_event_at_most_once(self):
        for number in range(10):
            capture_event(EventQueue(self.store, capacity=10), REQUEST, self.context, delivery_id=str(number))
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: EventQueue(self.store).drain(), range(4)))
        self.assertEqual(sum(item["recorded"] for item in results), 10)
        self.assertEqual(len(self.store.list_events("demo")), 10)
        self.assertEqual(self.queue.pending_count("demo"), 0)

    def test_unavailable_records_anonymous_loss_and_recovers(self):
        with closing(sqlite3.connect(self.store.database.path, isolation_level=None)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.assertEqual(self.enqueue(), {"error": "unavailable"})
        self.assertEqual(self.queue.unattributed_losses("demo"), 1)
        self.assertEqual(self.queue.unattributed_losses("other"), 0)
        self.assertEqual(self.enqueue()["state"], "queued")
        self.assertEqual(self.queue.drain()["recorded"], 1)

    def test_unregistered_and_nested_revoked_projects_are_not_read(self):
        class Unreadable(io.BytesIO):
            def read(self, *args, **kwargs):
                raise AssertionError("unapproved hook body was read")

        outside = self.root / "outside"
        outside.mkdir()
        self.assertEqual(observe(Unreadable(), self.data, outside), {"error": "not_authorized"})
        nested = self.workspace / "nested"
        nested.mkdir()
        self.store.authorize_project("nested", nested)
        self.store.revoke_project("nested")
        self.assertEqual(observe(Unreadable(), self.data, nested), {"error": "not_authorized"})
        self.assertEqual(self.queue.pending_count("demo"), 0)

    def test_hook_malformed_payload_and_missing_service(self):
        self.assertEqual(observe(io.BytesIO(b"not json"), self.data, self.workspace),
                         {"error": "invalid_event"})
        self.assertEqual(self.queue.unattributed_losses("demo"), 1)
        missing = self.root / "missing"
        self.assertEqual(observe(io.BytesIO(b"{}"), missing, self.workspace), {"error": "unavailable"})
        self.assertFalse(missing.exists())
        self.assertEqual(self.queue.pending_count("demo"), 0)

    def test_packaged_hook_and_worker_use_only_local_store(self):
        plugin = build_plugin(self.root / "plugin")
        manifest = json.loads((plugin / ".codex-plugin" / "plugin.json").read_text())
        self.assertEqual(manifest["name"], "once")
        hooks = json.loads((plugin / "hooks" / "hooks.json").read_text())["hooks"]
        self.assertEqual(set(hooks), {"UserPromptSubmit", "PostToolUse", "Stop"})
        environment = dict(os.environ, PLUGIN_DATA=str(self.data), PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, "-B", str(plugin / "hooks" / "observe.py")],
                                input=json.dumps(REQUEST), text=True, capture_output=True,
                                env=environment, cwd=self.workspace, check=True, timeout=5)
        self.assertEqual(json.loads(result.stdout), {})
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.queue.pending_count("demo"), 1)
        repo = Path(__file__).resolve().parents[1]
        worker = subprocess.run([sys.executable, "-B", "-m", "once", "--data-dir", str(self.data), "drain"],
                                cwd=repo, text=True, capture_output=True, check=True, timeout=5)
        self.assertEqual(json.loads(worker.stdout)["recorded"], 1)
        self.assertEqual(len(self.store.list_events("demo")), 1)

    def test_long_running_worker_consumes_and_stops(self):
        repo = Path(__file__).resolve().parents[1]
        # The observer uses a 50 ms Hook budget in this fixture. Monitoring a
        # worker's progress can wait for its writer transaction to finish.
        self.store.database.timeout = 2.0
        process = subprocess.Popen([sys.executable, "-B", "-m", "once", "--data-dir", str(self.data),
                                    "worker", "--interval", "0.05"], cwd=repo, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            self.enqueue()
            deadline = time.monotonic() + 5
            while self.queue.pending_count("demo") and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(self.store.list_events("demo")), 1)
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0)
            self.assertEqual(json.loads(stdout), {"state": "stopped"})
            self.assertEqual(stderr, "")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

    def test_marketplace_build_is_explicit_and_does_not_overwrite(self):
        root = build_marketplace(self.root / "marketplace", name="once-local")
        catalog = json.loads((root / ".agents" / "plugins" / "marketplace.json").read_text())
        entry = catalog["plugins"][0]
        self.assertEqual(catalog["name"], "once-local")
        self.assertTrue((root / entry["source"]["path"] / "hooks" / "observe.py").is_file())
        with self.assertRaisesRegex(ValueError, "output_exists"):
            build_marketplace(root)


if __name__ == "__main__":
    unittest.main()

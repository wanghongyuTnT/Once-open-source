import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from once.adapters.codex.history import import_history
from once.store import EventStore


HEADER = {"format": "once.codex.hook-export", "version": 1, "project_id": "demo", "export_id": "fixture"}
PAYLOAD = {"hook_event_name": "UserPromptSubmit", "session_id": "PRIVATE_SESSION", "prompt": "PRIVATE_FIXTURE"}
FIXTURE = Path(__file__).resolve().parents[1] / "examples" / "history-v1.jsonl"


class HistoryImportTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.store = EventStore(self.root / "data")
        self.store.authorize_project("demo", self.workspace)

    def write(self, *records, header=HEADER):
        path = self.root / "selected.jsonl"
        with path.open("wb") as stream:
            stream.write(json.dumps(header).encode() + b"\n")
            for record in records:
                body = record if isinstance(record, bytes) else json.dumps(record).encode()
                stream.write(body + b"\n")
        return path

    def load(self, path):
        return import_history(self.store, path, project_id="demo", workspace=self.workspace)

    def test_selected_fixture_is_repeatable(self):
        first = self.load(FIXTURE)
        self.assertEqual(first, {"state": "completed", "records": 3, "recorded": 3,
                                 "duplicate": 0, "rejected": 0, "reasons": {}})
        second = self.load(FIXTURE)
        self.assertEqual(second["recorded"], 0)
        self.assertEqual(second["duplicate"], 3)
        rows = self.store.list_events("demo")
        self.assertEqual([row["kind"] for row in rows], ["request", "tool_finished", "checkpoint"])
        self.assertEqual({row["source"] for row in rows}, {"history"})
        self.assertNotIn(b"PRIVATE_FIXTURE", self.store.database.path.read_bytes())
        self.assertNotIn(b"sample-session", self.store.database.path.read_bytes())

    def test_bad_lines_are_counted_without_retaining_contents(self):
        path = self.write({"record_id": "one", "payload": PAYLOAD}, b"PRIVATE_INVALID_JSON",
                          {"record_id": "two", "payload": PAYLOAD | {"hook_event_name": "SessionStart"}},
                          {"record_id": None, "payload": PAYLOAD},
                          {"record_id": "three", "payload": PAYLOAD | {"session_id": None}},
                          b"x" * (1024 * 1024 + 10),
                          {"record_id": "four", "payload": PAYLOAD | {"hook_event_name": "Stop"}})
        result = self.load(path)
        self.assertEqual(result["records"], 7)
        self.assertEqual(result["recorded"], 2)
        self.assertEqual(result["rejected"], 5)
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["reasons"], {"invalid_json": 1, "unsupported_event": 1,
                                             "invalid_record": 1, "invalid_event": 1, "too_large": 1})
        with self.store.database.transaction() as connection:
            receipt = connection.execute("SELECT incomplete, rejected_count FROM history_imports").fetchone()
            self.assertEqual(tuple(receipt), (1, 5))
        self.load(path)
        with self.store.database.transaction() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM history_imports").fetchone()[0], 1)
        self.assertNotIn(b"PRIVATE_INVALID_JSON", self.store.database.path.read_bytes())

    def test_declared_format_version_and_project_are_checked(self):
        record = {"record_id": "one", "payload": PAYLOAD}
        for header, expected in ((HEADER | {"version": 2}, "unsupported_format"),
                                 (HEADER | {"version": True}, "unsupported_format"),
                                 (HEADER | {"project_id": "other"}, "scope_mismatch")):
            self.assertEqual(self.load(self.write(record, header=header)), {"error": expected})
        self.assertEqual(self.load(self.root / "missing"), {"error": "unreadable"})
        self.assertEqual(self.load(self.workspace), {"error": "unreadable"})
        self.assertEqual(self.store.list_events("demo"), [])

    def test_denied_project_never_opens_selected_file(self):
        class Unselected:
            def __fspath__(self):
                raise AssertionError("file path was accessed without authorization")

        self.store.pause_project("demo")
        self.assertEqual(self.load(Unselected()), {"error": "not_authorized"})

    def test_record_identity_is_stable_across_exports(self):
        first = self.write({"record_id": "fixed", "payload": PAYLOAD})
        self.load(first)
        second = self.write({"record_id": "fixed", "payload": PAYLOAD | {"prompt": "different"}},
                            header=HEADER | {"export_id": "another"})
        self.assertEqual(self.load(second)["duplicate"], 1)
        self.assertEqual(len(self.store.list_events("demo")), 1)

    def test_withdrawal_during_import_stops_the_remaining_records(self):
        path = self.write(*({"record_id": str(index), "payload": PAYLOAD} for index in range(4)))
        original = self.store.record_event

        def record(*args, **kwargs):
            result = original(*args, **kwargs)
            if result.get("state") == "recorded":
                self.store.pause_project("demo")
            return result

        with patch.object(self.store, "record_event", side_effect=record):
            result = self.load(path)
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["error"], "not_authorized")
        self.assertEqual(result["recorded"], 1)
        self.assertEqual(len(self.store.list_events("demo")), 1)
        with self.store.database.transaction() as connection:
            self.assertEqual(connection.execute("SELECT incomplete FROM history_imports").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()

import contextlib
import hashlib
import hmac
import io
import json
from pathlib import Path
import tempfile
import unittest

from once.adapters.codex.events import normalize_event


KEY = bytes(range(32))
CONTEXT = {
    "project_id": "demo",
    "authorized": True,
    "project_key": KEY,
    "delivery_id": "delivery-01",
}
REQUEST = {"hook_event_name": "UserPromptSubmit", "session_id": "demo-session"}
FIXTURES = Path(__file__).resolve().parents[1] / "examples" / "hook-cases.json"


def normalize(payload=REQUEST, **overrides):
    return normalize_event(payload, **(CONTEXT | overrides))


class CodexEventsTest(unittest.TestCase):
    def test_all_fixture_cases(self):
        fixture = json.loads(FIXTURES.read_text(encoding="utf-8"))
        for case in fixture["cases"]:
            with self.subTest(case=case["name"]):
                actual = normalize_event(
                    case["payload"],
                    **(fixture["context"] | {"project_key": KEY} | case["overrides"]),
                )
                expected = case["expected"]
                if "error" in expected:
                    self.assertEqual(actual, expected)
                else:
                    self.assertEqual({key: actual[key] for key in expected}, expected)

    def test_full_output_and_canonical_hmac(self):
        event = normalize({"hook_event_name": "UserPromptSubmit", "session_id": ' 会"话 '})
        session_message = '[1,"demo","codex"," 会\\"话 "]'.encode("utf-8")
        event_message = '[1,"demo","codex"," 会\\"话 ","request","delivery-01"]'.encode("utf-8")
        self.assertEqual(event, {
            "schema_version": 1,
            "project_id": "demo",
            "host": "codex",
            "session_ref": hmac.new(KEY, session_message, hashlib.sha256).hexdigest(),
            "event_id": hmac.new(KEY, event_message, hashlib.sha256).hexdigest(),
            "kind": "request",
            "tool": None,
            "status": "observed",
        })

    def test_only_literal_true_authorizes(self):
        for value in (False, None, 1, "true", [], {}):
            with self.subTest(value=value):
                self.assertEqual(normalize(None, authorized=value, project_id=""),
                                 {"error": "not_authorized"})
        self.assertEqual(normalize({"hook_event_name": "Unknown", "authorized": True},
                                   authorized=False), {"error": "not_authorized"})

    def test_payload_cannot_change_trusted_project(self):
        self.assertEqual(normalize(REQUEST | {"project_id": "other", "authorized": False}),
                         normalize())

    def test_identifier_boundaries(self):
        for parameter in ("project_id", "delivery_id"):
            for value in ("a", "a" * 80, "a_B-9"):
                with self.subTest(parameter=parameter, valid=value):
                    self.assertIn("event_id", normalize(**{parameter: value}))
            for value in ("", "x" * 81, "a/b", "a.b", "a b", "é", "x\n", 1, True, None):
                with self.subTest(parameter=parameter, invalid=value):
                    self.assertEqual(normalize(**{parameter: value}), {"error": "invalid_context"})

    def test_key_is_exactly_32_bytes(self):
        for key in (b"", b"a" * 31, b"a" * 33, bytearray(KEY), memoryview(KEY), "a" * 32, True):
            with self.subTest(type=type(key), key_length=len(key) if not isinstance(key, bool) else 0):
                self.assertEqual(normalize(project_key=key), {"error": "invalid_context"})

    def test_invalid_payload_and_text(self):
        for payload in (None, [], "{}", 1, {}, {"hook_event_name": "Stop"}):
            with self.subTest(payload=payload):
                self.assertEqual(normalize(payload), {"error": "invalid_event"})
        for field in ("session_id", "hook_event_name"):
            for value in ("", " \t\n", "x" * 257, True, 2, None, "\ud800"):
                with self.subTest(field=field, value=value):
                    self.assertEqual(normalize(REQUEST | {field: value}), {"error": "invalid_event"})
        for value in ("a", "会" * 256):
            self.assertIn("event_id", normalize(REQUEST | {"session_id": value}))

    def test_unsupported_event_after_common_field_validation(self):
        for name in ("SessionStart", "SessionEnd", "UserPromptSubmit ", "x" * 256):
            self.assertEqual(normalize(REQUEST | {"hook_event_name": name}),
                             {"error": "unsupported_event"})
        self.assertEqual(normalize({"hook_event_name": "Unknown", "session_id": None}),
                         {"error": "invalid_event"})

    def test_only_whitelisted_tool_categories(self):
        payload = REQUEST | {"hook_event_name": "PostToolUse"}
        for name, category in (("Bash", "shell"), ("apply_patch", "patch"),
                               ("Bash ", "other"), ("a" * 256, "other")):
            with self.subTest(tool=name):
                self.assertEqual(normalize(payload | {"tool_name": name})["tool"], category)
        for name in ("", " ", "x" * 257, 1, True, None, "\ud800"):
            self.assertEqual(normalize(payload | {"tool_name": name}), {"error": "invalid_event"})
        self.assertIsNone(normalize(REQUEST | {"tool_name": "Bash"})["tool"])

    def test_delivery_identity_and_project_isolation(self):
        first = normalize()
        self.assertEqual(first, normalize(REQUEST | {"prompt": "changed"}))
        for overrides in ({"delivery_id": "delivery-02"}, {"project_id": "other"},
                          {"project_key": bytes(reversed(KEY))}):
            with self.subTest(overrides=overrides):
                other = normalize(**overrides)
                self.assertNotEqual(first["event_id"], other["event_id"])
                if "delivery_id" in overrides:
                    self.assertEqual(first["session_ref"], other["session_ref"])
                else:
                    self.assertNotEqual(first["session_ref"], other["session_ref"])
        checkpoint = normalize(REQUEST | {"hook_event_name": "Stop"})
        self.assertEqual(first["session_ref"], checkpoint["session_ref"])
        self.assertNotEqual(first["event_id"], checkpoint["event_id"])

    def test_no_raw_data_output_or_files(self):
        payload = REQUEST | {
            "hook_event_name": "PostToolUse", "tool_name": "Bash", "prompt": "PRIVATE_FIXTURE",
            "tool_input": {"command": "PRIVATE_FIXTURE"},
            "tool_response": "PRIVATE_FIXTURE", "transcript_path": "/private/sample.jsonl",
            "cwd": "/private/repository", "project_key": "PRIVATE_FIXTURE",
        }
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            with contextlib.chdir(directory), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                result = normalize(payload)
                denied = normalize(payload, authorized=False)
            self.assertEqual(list(Path(directory).iterdir()), [])
        serialized = json.dumps([result, denied]) + stdout.getvalue() + stderr.getvalue()
        for secret in ("PRIVATE_FIXTURE", "demo-session", "delivery-01", "/private/", "Bash"):
            self.assertNotIn(secret, serialized)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(result["status"], "observed")


if __name__ == "__main__":
    unittest.main()

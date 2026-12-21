"""合成成功任务及宿主结构化响应，供 M2 专项测试使用。"""

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from once.adapters.codex.events import normalize_event
from once.store import EventStore
from once.store.evidence import EvidenceStore


NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


class M2Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.store = EventStore(self.root / "data")
        self.policy = self.store.authorize_project("demo", self.workspace, mode="evidence")
        self.evidence = EvidenceStore(self.store)
        self.number = 0

    def event(self, name="UserPromptSubmit", *, session="session-a", source="live", project="demo", workspace=None):
        self.number += 1
        context = self.store.capture_context(project, workspace or self.workspace)
        event = normalize_event({"hook_event_name": name, "session_id": session, "tool_name": "Bash",
                                 "prompt": "PRIVATE_FIXTURE"}, project_id=project, authorized=True,
                                project_key=context.key, delivery_id=f"m2-{self.number}")
        result = self.store.record_event(event, project_id=project, consent_version=context.policy.consent_version,
                                         source=source)
        self.assertEqual(result["state"], "recorded")
        return event["event_id"]

    def add(self, event, kind, value, provenance="user", *, project="demo", now=NOW):
        policy = self.store.get_project(project)
        result = self.evidence.record(project_id=project, consent_version=policy.consent_version,
                                      event_id=event, kind=kind, value=value, provenance=provenance, now=now)
        self.assertIn(result.get("state"), ("recorded", "duplicate"), result)
        return result["evidence_id"]

    def successful_task(self, *, session="session-a", label="flag-task", structural=True, intent="add_boolean_flag"):
        request = self.event(session=session)
        goal = self.add(request, "goal_summary", {"task": label, "intent": intent})
        change_event = self.event("PostToolUse", session=session)
        change = None
        if structural:
            change = self.add(change_event, "structural_change", {"operation": "add", "resource": "registry",
                              "count": 1, "module": "mobile", "value_type": "boolean", "observed_value": False},
                              "tool_observation")
        check_event = self.event("PostToolUse", session=session)
        check = self.add(check_event, "check_result", {"outcome": "passed", "checks": 2, "independent": True}, "project_check")
        self.event("Stop", session=session)
        return {"task_id": request, "goal": goal, "change": change, "change_event": change_event,
                "check": check, "check_event": check_event}

    @staticmethod
    def proposal(packet, task, defaults=()):
        return {"request_id": packet["request_id"], "workflow": "flags-v1-add-boolean",
                "proof": {"goal_ref": task["goal"], "change_ref": task["change"], "check_ref": task["check"]},
                "defaults": list(defaults)}

"""M3 已验证能力和合成工作区的测试准备。"""

import json

from m2_support import M2Fixture, NOW
from once.learning.extract import LearningService
from once.learning.teaching import TeachingService
from once.registry.capabilities import CapabilityRegistry
from once.registry.publication import PublicationService


class M3Fixture(M2Fixture):
    def setUp(self):
        super().setUp()
        self.registry = CapabilityRegistry(self.store)
        self.learning = LearningService(self.store)
        self.publication = PublicationService(self.store)
        self.path = self.workspace / "flags.json"
        self.path.write_text('{\n  "layout": "flags-v1",\n  "flags": {\n    "home.tip": true,\n    "mobile.speed": false\n  }\n}\n')
        self.task = None

    def teach_default(self, module="mobile", value=False):
        event = self.event(session="teaching")
        service = TeachingService(self.store)
        packet = service.prepare(project_id="demo", event_id=event, workspace=self.workspace)
        result = service.submit(project_id="demo", event_id=event, workspace=self.workspace, now=NOW,
                                response={"ticket": packet["ticket"], "module": module, "value": value, "explicit_wins": True})
        self.event("Stop", session="teaching")
        return result["evidence_id"]

    def freeze(self, defaults=()):
        if self.task is None:
            self.task = self.successful_task()
        packet = self.learning.prepare(project_id="demo", task_id=self.task["task_id"], workspace=self.workspace, now=NOW)
        result = self.registry.submit(project_id="demo", task_id=self.task["task_id"], workspace=self.workspace,
                                      response=self.proposal(packet, self.task, defaults), now=NOW)
        self.assertEqual(result["state"], "draft", result)
        return result

    def version_args(self, draft):
        return {"project_id": "demo", "capability_id": "demo.add-flag", "version": draft["version"], "workspace": self.workspace}

    def activate(self, draft):
        report = self.publication.validate(**self.version_args(draft), now=NOW)
        self.assertEqual(report["state"], "validated", report)
        result = self.publication.activate(**self.version_args(draft), manifest_digest=draft["manifest_digest"],
                                           expected_revision=report["revision"], now=NOW)
        self.assertEqual(result["state"], "enabled", result)
        return result

    def taught_version(self):
        source = self.teach_default()
        draft = self.freeze([{"module": "mobile", "value": False, "source_ref": source}])
        self.activate(draft)
        return draft, source

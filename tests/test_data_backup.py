import tempfile
import unittest
from pathlib import Path

from once.store import EventStore
from once.store.backup import backup_data, restore_data
from once.store.queue import EventQueue


class DataBackupTest(unittest.TestCase):
    def test_snapshot_preserves_local_keys_and_loss_evidence_and_restore_is_paused(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "project"
            workspace.mkdir()
            data = root / "data"
            store = EventStore(data)
            policy = store.authorize_project("demo", workspace, mode="evidence", daily=True)
            key = store.keys.read(policy.key_ref)
            queue = EventQueue(store)
            queue.note_unattributed_loss("demo", key_ref=policy.key_ref)
            loss = queue.capture_loss("demo", key_ref=policy.key_ref)
            self.assertIsNotNone(loss.latest_ns)
            before = store.project_status(workspace)
            backup = root / "snapshot"
            restored = root / "restored"
            self.assertEqual(backup_data(data, backup)["state"], "backed_up")
            self.assertEqual(restore_data(backup, restored)["state"], "restored_paused")
            copy = EventStore(restored, create=False)
            self.assertTrue(copy.project_status(workspace)["paused"])
            self.assertEqual(copy.keys.read(policy.key_ref), key)
            self.assertEqual(EventQueue(copy).unattributed_losses("demo", key_ref=policy.key_ref), 1)
            self.assertEqual(EventQueue(copy).capture_loss("demo", key_ref=policy.key_ref), loss)
            self.assertEqual(store.project_status(workspace), before)
            self.assertIsNone(copy.find_context(workspace))
            self.assertEqual(restore_data(backup, data)["error"], "output_exists")
            self.assertEqual(store.project_status(workspace), before)

    def test_invalid_snapshot_never_creates_restore_destination(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            invalid = root / "invalid"
            invalid.mkdir()
            (invalid / "once.sqlite3").write_bytes(b"invalid")
            target = root / "target"
            self.assertEqual(restore_data(invalid, target)["error"], "backup_unavailable")
            self.assertFalse(target.exists())

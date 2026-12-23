"""Bounded restore snapshot inspection and real Qt recovery workflow."""

import json
import os
import shutil
import sys
import threading
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src.core import backup_manager as backup


class SnapshotDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path.cwd() / f".recovery-center-test-{uuid.uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        self.config = SimpleNamespace()
        patcher = patch.object(backup, "_backup_dir_path", return_value=self.root / "backups")
        patcher.start()
        self.addCleanup(patcher.stop)

    def snapshot(self, name="restore-recovery-one", version=3, records=None):
        path = self.root / "backups" / name
        path.mkdir(parents=True)
        (path / "manifest.json").write_text(json.dumps({
            "version": version,
            "files": records if records is not None else [
                {"archive_entry": "textures/a", "destination": "/game/a"},
            ],
        }))
        (path / "commits.jsonl").write_text("")
        return path

    def test_missing_folder_is_not_created_and_snapshot_is_advisory(self):
        self.assertEqual(backup.discover_restore_snapshots(self.config).snapshots, [])
        self.assertFalse((self.root / "backups").exists())
        path = self.snapshot()
        before = {item.name: item.read_bytes() for item in path.iterdir()}
        result = backup.discover_restore_snapshots(self.config)
        self.assertFalse(result.truncated)
        snapshot, = result.snapshots
        self.assertTrue(snapshot.supported)
        self.assertEqual(snapshot.manifest_version, 3)
        self.assertEqual(snapshot.paths, ["/game/a"])
        self.assertIn("not verified", snapshot.diagnostic)
        self.assertEqual(before, {item.name: item.read_bytes() for item in path.iterdir()})

    def test_old_missing_corrupt_oversized_and_symlink_are_uncertain(self):
        old = self.snapshot("restore-recovery-old", version=2)
        corrupt = self.snapshot("restore-recovery-corrupt")
        (corrupt / "manifest.json").write_text("{")
        big = self.snapshot("restore-recovery-big")
        (big / "manifest.json").write_bytes(b" " * (backup._SNAPSHOT_MANIFEST_LIMIT + 1))
        missing = self.snapshot("restore-recovery-missing")
        (missing / "commits.jsonl").unlink()
        link = self.root / "backups" / "restore-recovery-link"
        try:
            link.symlink_to(old, target_is_directory=True)
        except (OSError, NotImplementedError):
            pass
        results = backup.discover_restore_snapshots(self.config).snapshots
        self.assertGreaterEqual(len(results), 4)
        self.assertTrue(all(not item.supported and "Uncertain" in item.diagnostic for item in results))
        self.assertFalse(backup.inspect_restore_snapshot(self.root / "outside", self.config).supported)

    def test_bounded_samples_and_discovery_truncation(self):
        records = [{"archive_entry": str(i), "destination": "x" * 1500} for i in range(25)]
        path = self.snapshot(records=records)
        info = backup.inspect_restore_snapshot(path, self.config)
        self.assertEqual(info.file_count, 25)
        self.assertEqual(len(info.paths), 20)
        self.assertEqual(len(info.paths[0]), 1000)
        self.snapshot("restore-recovery-two")
        with patch.object(backup, "_SNAPSHOT_LIMIT", 1):
            result = backup.discover_restore_snapshots(self.config)
        self.assertEqual(len(result.snapshots), 1)
        self.assertTrue(result.truncated)


class RecoveryCenterQtTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        cls.original = sys.modules.pop("src.ui.widgets", None)
        from src.ui.widgets import BackupManagerDialog, RecoveryCenterDialog
        cls.backup_dialog_class = BackupManagerDialog
        cls.dialog_class = RecoveryCenterDialog

    @classmethod
    def tearDownClass(cls):
        sys.modules.pop("src.ui.widgets", None)
        if cls.original is not None:
            sys.modules["src.ui.widgets"] = cls.original

    def wait_ready(self, dialog):
        from PyQt6.QtTest import QTest
        for _ in range(200):
            self.app.processEvents()
            if not dialog._busy:
                return
            QTest.qWait(10)
        self.fail("Recovery worker did not finish")

    def setUp(self):
        self.info = backup.RestoreSnapshotInfo(
            "/backups/restore-recovery-a", "2026-01-01", supported=True,
            manifest_version=3, paths=["/game/a"], diagnostic="Advisory only",
        )
        self.entry = backup.BackupEntry("/backups/original.zip", "original.zip", "", 0)
        self.config = SimpleNamespace(textures_path="/game")

    def make_dialog(self, supported=True):
        discovery = backup.RestoreSnapshotDiscovery([self.info])
        patches = (
            patch.object(backup, "_supports_interrupted_restore_recovery", return_value=supported),
            patch.object(backup, "discover_restore_snapshots", return_value=discovery),
            patch.object(backup, "list_backups", return_value=[self.entry]),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        dialog = self.dialog_class(self.config)
        self.addCleanup(dialog.close)
        self.wait_ready(dialog)
        return dialog

    def test_explicit_selection_confirmation_worker_and_refresh(self):
        from PyQt6.QtWidgets import QMessageBox
        dialog = self.make_dialog()
        dialog._list.setCurrentRow(0)
        self.assertFalse(dialog._rollback.isEnabled())
        self.assertIn("/game/a", dialog._details.toPlainText())
        dialog._copy.click()
        self.assertIn("/game/a", self.app.clipboard().text())
        dialog._archives.setCurrentIndex(1)
        self.assertTrue(dialog._rollback.isEnabled())
        confirmations = []

        def decline(box):
            confirmations.append(box.standardButton(box.defaultButton()))
            return QMessageBox.StandardButton.No

        with patch.object(QMessageBox, "exec", decline), \
             patch.object(backup, "recover_restore_snapshot") as recover:
            dialog._rollback.click()
            recover.assert_not_called()
        self.assertEqual(confirmations, [QMessageBox.StandardButton.No])
        worker_threads = []

        def recover(path, entry, config):
            worker_threads.append(threading.current_thread())
            self.assertEqual((path, entry.path, config.textures_path),
                             (self.info.path, self.entry.path, "/game"))
            return 2

        with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Yes), \
             patch.object(backup, "recover_restore_snapshot", side_effect=recover):
            dialog._rollback.click()
            self.wait_ready(dialog)
        self.assertIsNot(worker_threads[0], threading.current_thread())
        self.assertIn("2 file(s) changed", dialog._details.toPlainText())
        self.assertIn("Snapshot retained", dialog._details.toPlainText())
        dialog._refresh()
        self.wait_ready(dialog)
        self.assertEqual(dialog._selected_snapshot().path, self.info.path)
        self.assertEqual(dialog._selected_archive().path, self.entry.path)

    def test_failure_retains_diagnostics_and_non_linux_is_read_only(self):
        from PyQt6.QtWidgets import QMessageBox
        dialog = self.make_dialog()
        dialog._list.setCurrentRow(0)
        dialog._archives.setCurrentIndex(1)
        with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Yes), \
             patch.object(backup, "recover_restore_snapshot", side_effect=OSError("external change")):
            dialog._rollback.click()
            self.wait_ready(dialog)
        self.assertIn("external change", dialog._details.toPlainText())
        self.assertIn("Snapshot retained", dialog._details.toPlainText())
        readonly = self.make_dialog(supported=False)
        readonly._list.setCurrentRow(0)
        readonly._archives.setCurrentIndex(1)
        self.assertFalse(readonly._rollback.isEnabled())
        self.assertIn("read-only", readonly.layout().itemAt(0).widget().text())

    def test_failed_refresh_retains_selection_but_disables_rollback(self):
        dialog = self.make_dialog()
        dialog._list.setCurrentRow(0)
        dialog._archives.setCurrentIndex(1)
        with patch.object(backup, "discover_restore_snapshots", side_effect=OSError("unavailable")):
            dialog._refresh()
            self.wait_ready(dialog)
        self.assertIn("unavailable", dialog._status.text())
        self.assertEqual(dialog._selected_snapshot().path, self.info.path)
        self.assertFalse(dialog._rollback.isEnabled())
        dialog._refresh()
        self.wait_ready(dialog)
        self.assertTrue(dialog._rollback.isEnabled())

    def test_busy_rollback_prevents_closing_until_worker_finishes(self):
        from PyQt6.QtWidgets import QMessageBox
        dialog = self.make_dialog()
        dialog._list.setCurrentRow(0)
        dialog._archives.setCurrentIndex(1)
        started, release = threading.Event(), threading.Event()

        def recover(*_):
            started.set()
            if not release.wait(5):
                raise TimeoutError("test worker timed out")
            return 0

        with patch.object(QMessageBox, "exec", return_value=QMessageBox.StandardButton.Yes), \
             patch.object(backup, "recover_restore_snapshot", side_effect=recover):
            dialog.show()
            dialog._rollback.click()
            self.assertTrue(started.wait(2))
            dialog.close()
            self.assertTrue(dialog.isVisible())
            self.assertIn("wait", dialog._status.text().lower())
            release.set()
            self.wait_ready(dialog)

    def test_backup_manager_exposes_recovery_center_action(self):
        from PyQt6.QtWidgets import QPushButton
        with patch.object(backup, "list_backups", return_value=[]), \
             patch.object(backup, "discover_restore_snapshots",
                          return_value=backup.RestoreSnapshotDiscovery()):
            dialog = self.backup_dialog_class(self.config)
            self.addCleanup(dialog.close)
            self.wait_ready(dialog)
            button = next(button for button in dialog.findChildren(QPushButton)
                          if "Recovery Center" in button.text())
            with patch.object(self.dialog_class, "exec", return_value=0) as execute:
                button.click()
                execute.assert_called_once()
            self.wait_ready(dialog)


if __name__ == "__main__":
    unittest.main()

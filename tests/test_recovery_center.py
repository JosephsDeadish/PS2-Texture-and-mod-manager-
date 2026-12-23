"""Read-only restore snapshot diagnostics and Recovery Center behavior."""

import importlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch
from types import SimpleNamespace

from src.core import backup_manager as backup
from tests import test_core as fixtures


class RecoveryDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.backups = self.root / "backups"
        self.backups.mkdir()
        exe = patch("src.core.config_manager.get_exe_dir", return_value=self.root)
        exe.start()
        self.addCleanup(exe.stop)

    def snapshot(self, name, manifest):
        path = self.backups / ("restore-recovery-" + name)
        path.mkdir()
        (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return path

    def test_lists_v3_and_older_and_malformed_without_modifications(self):
        current = self.snapshot("current", {
            "version": 3, "files": [
                {"destination": "/destination/a", "state": "file"},
                {"destination": "/destination/b", "state": "absent"},
            ],
        })
        (current / "00000000.backup").write_bytes(b"original")
        old = self.snapshot("old", {"version": 2, "files": []})
        bad = self.backups / "restore-recovery-bad"
        bad.mkdir()
        (bad / "manifest.json").write_text("{", encoding="utf-8")
        (bad / "orphan.backup").write_bytes(b"preserved")
        before = {p: p.read_bytes() for p in self.backups.rglob("*") if p.is_file()}
        with patch.object(backup, "recover_restore_snapshot", side_effect=AssertionError):
            entries, warning = backup.list_restore_snapshots(object())
        by_path = {Path(item.path): item for item in entries}
        self.assertEqual(set(by_path), {current, old, bad})
        self.assertEqual(by_path[current].affected_paths, ["/destination/a", "/destination/b"])
        self.assertIn("00000000.backup (file)", by_path[current].preserved_files)
        self.assertIn("not been verified", by_path[current].status)
        self.assertIn("unsupported", by_path[old].status)
        self.assertIn("Malformed", by_path[bad].status)
        self.assertIn("orphan.backup (file)", by_path[bad].preserved_files)
        self.assertEqual(before, {p: p.read_bytes() for p in self.backups.rglob("*") if p.is_file()})

    def test_limits_and_does_not_follow_snapshot_or_manifest_links(self):
        many = self.snapshot("many", {"version": 3, "files": [
            {"destination": "x" * 1500} for _ in range(60)
        ]})
        huge = self.backups / "restore-recovery-huge"
        huge.mkdir()
        (huge / "manifest.json").write_bytes(b" " * (backup._SNAPSHOT_MANIFEST_LIMIT + 1))
        link = self.backups / "restore-recovery-link"
        try:
            link.symlink_to(many, target_is_directory=True)
            (many / "linked.backup").symlink_to(many / "manifest.json")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        entries, _ = backup.list_restore_snapshots(object())
        by_path = {Path(item.path): item for item in entries}
        self.assertEqual(len(by_path[many].affected_paths), 50)
        self.assertEqual(len(by_path[many].affected_paths[0]), 1000)
        self.assertIn("truncated", by_path[many].status)
        self.assertIn("linked.backup (not a regular file)", by_path[many].preserved_files)
        self.assertIn("size limit", by_path[huge].status)
        self.assertIn("Not a plain directory", by_path[link].status)
        (huge / "manifest.json").unlink()
        (huge / "manifest.json").symlink_to(many / "manifest.json")
        entries, _ = backup.list_restore_snapshots(object())
        self.assertIn("not a regular file", next(i for i in entries if i.path == str(huge)).status)

    def test_listing_limit_and_platform_warning(self):
        for i in range(4):
            self.snapshot(str(i), {"version": 3, "files": []})
        with patch.object(backup, "_SNAPSHOT_LIMIT", 2), \
             patch.object(backup, "_supports_interrupted_restore_recovery", return_value=False):
            entries, warning = backup.list_restore_snapshots(object())
        self.assertEqual(len(entries), 2)
        self.assertIn("truncated", warning)
        self.assertIn("unsupported", warning)

    def test_missing_backup_directory_is_not_created(self):
        self.backups.rmdir()
        entries, _ = backup.list_restore_snapshots(object())
        self.assertEqual(entries, [])
        self.assertFalse(self.backups.exists())


class RecoveryCenterUiTests(unittest.TestCase):
    def setUp(self):
        modules = patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        qt = fixtures.TestWidgetsLogging()._stub_widget_modules()
        qt.__enter__()
        self.addCleanup(qt.__exit__, None, None, None)
        sys.modules.pop("src.ui.widgets", None)
        self.widgets = importlib.import_module("src.ui.widgets")

    def test_backup_action_opens_read_only_center_only_when_idle(self):
        dialog = self.widgets.BackupManagerDialog.__new__(self.widgets.BackupManagerDialog)
        dialog._config = object()
        dialog._confirming = False
        dialog._busy = ""
        with patch.object(self.widgets, "RestoreRecoveryCenter") as center:
            dialog._on_recovery_center()
            center.assert_called_once_with(dialog._config, dialog)
            center.return_value.exec.assert_called_once()
            dialog._busy = "restore"
            dialog._on_recovery_center()
            self.assertEqual(center.call_count, 1)

    def test_selection_displays_plain_diagnostics_and_open_action(self):
        dialog = self.widgets.RestoreRecoveryCenter.__new__(self.widgets.RestoreRecoveryCenter)
        dialog._copy = MagicMock()
        dialog._open = MagicMock()
        dialog._details = MagicMock()
        dialog._status = MagicMock()
        dialog._status.text.return_value = "1 snapshot"
        dialog._list = MagicMock()
        dialog._list.currentRow.return_value = 0
        dialog._snapshots = [backup.RestoreSnapshotDiagnostic(
            "/backup/restore-recovery-a", "date", status="unverified",
            affected_paths=["<destination>"], preserved_files=["000.backup (file)"],
        )]
        dialog._selection_changed(0)
        text = dialog._details.setPlainText.call_args.args[0]
        self.assertIn("<destination>", text)
        self.assertIn("000.backup", text)
        self.assertIn("No archive, journal, or destination has been verified", text)
        with patch.object(self.widgets, "_open_local_folder") as open_folder:
            dialog._open_snapshot()
            self.assertEqual(open_folder.call_args.args[0], Path("/backup/restore-recovery-a"))


class RecoveryCenterRealQtTests(unittest.TestCase):
    def test_backup_dialog_and_snapshot_center(self):
        try:
            from PyQt6.QtWidgets import QApplication, QPushButton
            from src.ui.widgets import BackupManagerDialog, RestoreRecoveryCenter
        except ImportError as exc:
            self.skipTest(f"Qt runtime unavailable: {exc}")

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory(dir=".") as temporary:
            root = Path(temporary).resolve()
            snapshot = root / "backups" / "restore-recovery-example"
            snapshot.mkdir(parents=True)
            (snapshot / "manifest.json").write_text(json.dumps({
                "version": 3, "files": [{"destination": "/destination/a"}],
            }), encoding="utf-8")
            (snapshot / "00000000.backup").write_bytes(b"old")

            def wait_for(predicate):
                deadline = time.monotonic() + 5
                while not predicate() and time.monotonic() < deadline:
                    app.processEvents()
                    time.sleep(0.005)
                self.assertTrue(predicate(), "background operation did not finish")

            with patch("src.core.config_manager.get_exe_dir", return_value=root), \
                 patch.object(backup, "recover_restore_snapshot", side_effect=AssertionError):
                manager = BackupManagerDialog(SimpleNamespace())
                wait_for(lambda: not manager._busy)
                button = next(button for button in manager.findChildren(QPushButton)
                              if button.text() == "Restore Recovery Center")
                with patch("src.ui.widgets.RestoreRecoveryCenter") as center_class:
                    button.click()
                    center_class.return_value.exec.assert_called_once()
                center = RestoreRecoveryCenter(SimpleNamespace(), manager)
                wait_for(lambda: not center._loading)
                self.assertEqual(center._list.count(), 1)
                self.assertIn("/destination/a", center._details.toPlainText())
                self.assertIn("00000000.backup", center._details.toPlainText())
                center._copy.click()
                self.assertEqual(app.clipboard().text(), center._details.toPlainText())
                with patch("src.ui.widgets._open_local_folder", return_value=True) as opened:
                    center._open.click()
                    self.assertEqual(opened.call_args.args[0], snapshot)
                center.close()
                manager.close()


if __name__ == "__main__":
    unittest.main()

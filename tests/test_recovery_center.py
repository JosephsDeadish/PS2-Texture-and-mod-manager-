"""Restore snapshot diagnostics and guarded Recovery Center behavior."""

import importlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest
import uuid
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
        dialog._refresh_list = MagicMock()
        with patch.object(self.widgets, "RecoveryCenterDialog") as center:
            dialog._on_recovery_center()
            center.assert_called_once_with(dialog._config, dialog)
            center.return_value.exec.assert_called_once()
            dialog._busy = "restore"
            dialog._on_recovery_center()
            self.assertEqual(center.call_count, 1)

    def test_selection_displays_plain_diagnostics_and_open_action(self):
        dialog = self.widgets.RecoveryCenterDialog.__new__(self.widgets.RecoveryCenterDialog)
        dialog._copy = MagicMock()
        dialog._open = MagicMock()
        dialog._details = MagicMock()
        dialog._list = MagicMock()
        dialog._list.currentRow.return_value = 0
        dialog._last_result = ""
        dialog._update_actions = MagicMock()
        dialog._snapshots = [backup.RestoreSnapshotInfo(
            "/backup/restore-recovery-a", "date", diagnostic="not verified",
            paths=["<destination>"], preserved_files=["000.backup (file)"],
        )]
        dialog._selection_changed(0)
        text = dialog._details.setPlainText.call_args.args[0]
        self.assertIn("<destination>", text)
        self.assertIn("000.backup", text)
        self.assertIn("not verified", text)
        with patch.object(self.widgets, "_open_local_folder") as open_folder:
            dialog._open_snapshot()
            self.assertEqual(open_folder.call_args.args[0], Path("/backup/restore-recovery-a"))


class RecoveryCenterRealQtTests(unittest.TestCase):
    def test_backup_dialog_and_snapshot_center(self):
        try:
            from PyQt6.QtWidgets import QApplication, QPushButton
            from src.ui.widgets import BackupManagerDialog, RecoveryCenterDialog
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
                with patch("src.ui.widgets.RecoveryCenterDialog") as center_class:
                    button.click()
                    center_class.return_value.exec.assert_called_once()
                wait_for(lambda: not manager._busy)
                center = RecoveryCenterDialog(SimpleNamespace(), manager)
                wait_for(lambda: not center._busy)
                self.assertEqual(center._list.count(), 1)
                center._list.setCurrentRow(0)
                self.assertIn("/destination/a", center._details.toPlainText())
                self.assertIn("00000000.backup", center._details.toPlainText())
                center._copy.click()
                self.assertEqual(app.clipboard().text(), center._details.toPlainText())
                with patch("src.ui.widgets._open_local_folder", return_value=True) as opened:
                    center._open.click()
                    self.assertEqual(opened.call_args.args[0], snapshot)
                center.close()
                manager.close()

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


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

    def test_deployment_journal_selection_and_guarded_rollback(self):
        from PyQt6.QtWidgets import QMessageBox
        from src.core import config_manager, mod_manager
        from src.core.deployment_transaction import DeploymentTransaction, _ACTIVE_TRANSACTION
        from src.core.mod_manager import ModDatabase, ModManager
        from src.models.mod import ModType

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            db_path = root / "mods.json"
            source = root / "source.dds"
            source.write_bytes(b"new")
            target = root / "textures"
            target.mkdir()
            destination = target / "replacement.dds"
            destination.write_bytes(b"old")
            database_patch = patch.object(config_manager, "MODS_DB_FILE", db_path)
            database_patch.start()
            self.addCleanup(database_patch.stop)
            ensure_patch = patch("src.core.mod_manager._cfg.ensure_dirs")
            ensure_patch.start()
            self.addCleanup(ensure_patch.stop)
            database = ModDatabase()
            manager = ModManager(database)
            transaction = DeploymentTransaction(
                manager, "test_interruption",
                (manager, ModType.TEXTURE_PACK, str(target)),
            )
            token = _ACTIVE_TRANSACTION.set(transaction)
            try:
                mod_manager._atomic_copy_file(source, destination)
            finally:
                _ACTIVE_TRANSACTION.reset(token)

            dialog = self.make_dialog()
            self.assertEqual(dialog._deployment_list.count(), 1)
            dialog._deployment_list.setCurrentRow(0)
            self.assertIn("in_progress", dialog._deployment_details.toPlainText())
            self.assertIn(
                "Recovery copies available: 1",
                dialog._deployment_details.toPlainText(),
            )
            self.assertTrue(dialog._deployment_rollback.isEnabled())
            with patch.object(
                QMessageBox, "exec", return_value=QMessageBox.StandardButton.Yes,
            ):
                dialog._deployment_rollback.click()
                self.wait_ready(dialog)
            self.assertEqual(destination.read_bytes(), b"old")
            self.assertIn("rolled back", dialog._status.text().lower())
            self.assertEqual(dialog._deployment_list.count(), 1)
            self.assertIn("rolled_back", dialog._deployment_list.item(0).text())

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

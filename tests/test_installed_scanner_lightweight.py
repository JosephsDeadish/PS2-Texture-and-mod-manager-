"""Offscreen checks for on-demand unmanaged-content discovery."""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, Qt, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QWidget

from src.core import installed_scanner
from src.models.mod import AppConfig, ModType
from src.ui import widgets


class InstalledScannerLightweightTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.textures = self.root / "textures"
        self.pnach = self.root / "cheats"
        self.pnach.mkdir()

    def _pack(self, serial, names):
        pack = self.textures / serial / "replacements"
        pack.mkdir(parents=True)
        for name in names:
            (pack / name).write_bytes(b"texture data")
        return pack

    def _wait_until(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(predicate(), "timed out waiting for scan")

    def _wait_scan(self, dialog):
        self._wait_until(lambda: not dialog._scanning)

    def test_lightweight_discovery_preserves_exclusions_matches_and_sizes(self):
        pack = self._pack("SLUS-00001", ("owned.png", "new.png", "extra.png"))
        tracked_pack = self._pack("SLUS-00002", ("tracked.png",))
        fully_deployed = self._pack("SLUS-00003", ("owned.png",))
        patch_file = self.pnach / "1234ABCD.pnach"
        patch_file.write_bytes(b"1234567")
        tracked_patch = self.pnach / "ABCDEF12.pnach"
        tracked_patch.write_bytes(b"tracked")
        parent = QWidget()
        parent.db = SimpleNamespace(all=lambda: [
            SimpleNamespace(discovered=True, path=str(tracked_pack), deployed_files={}),
            SimpleNamespace(discovered=False, path="unused", deployed_files={
                str(pack / "owned.png"): {},
                str(fully_deployed / "owned.png"): {},
                str(tracked_patch): {},
            }),
        ])
        self.addCleanup(parent.close)
        config = AppConfig(textures_path=str(self.textures), pnach_path=str(self.pnach))
        catalogue = [{
            "id": "match", "name": "Matching pack", "game": "Example",
            "game_serial": "SLUS-00001", "author": "Author",
            "type": ModType.TEXTURE_PACK,
        }]
        with patch.object(installed_scanner, "scan_all", wraps=installed_scanner.scan_all) as scan, \
             patch("src.core.texture_scanner._dir_size_and_count", side_effect=AssertionError("full walk")), \
             patch("src.core.catalogue_loader.CATALOGUE", catalogue):
            dialog = widgets.InstalledScannerDialog(config, parent)
            self.addCleanup(dialog.close)
            self._wait_scan(dialog)
            self.assertTrue(scan.call_args.kwargs["lightweight"])
            self.assertEqual(len(dialog._items), 2)
            texture_row = next(i for i, item in enumerate(dialog._items)
                               if item.item_type == ModType.TEXTURE_PACK)
            patch_row = next(i for i, item in enumerate(dialog._items)
                             if item.item_type == ModType.PNACH)
            self.assertEqual(dialog._items[texture_row].path, pack)
            self.assertNotEqual(dialog._items[texture_row].unmanaged_file, pack / "owned.png")
            dialog._list_widget.setCurrentRow(texture_row)
            self.assertIn("Size: Not calculated  |  Files: Not calculated",
                          dialog._detail_label.text())
            self.assertIn("Matching pack", dialog._match_list.item(0).text())
            with patch.object(widgets, "CustomCardDialog") as card:
                dialog._on_create_card()
                self.assertEqual(card.call_args.kwargs["prefill"]["size_label"], "")
            dialog._list_widget.setCurrentRow(patch_row)
            self.assertIn("Size: 7 B  |  Files: 1", dialog._detail_label.text())
            with patch.object(widgets, "CustomCardDialog") as card:
                dialog._on_create_card()
                self.assertEqual(card.call_args.kwargs["prefill"]["size_label"], "7 B")

            # A rescan still excludes tracked files, clears the selection and
            # does not leave an old card action enabled for an empty result.
            parent.db.all = lambda: [
                SimpleNamespace(discovered=True, path=str(pack), deployed_files={
                    str(patch_file): {},
                    str(fully_deployed / "owned.png"): {},
                    str(tracked_patch): {},
                }),
                SimpleNamespace(discovered=True, path=str(tracked_pack), deployed_files={}),
            ]
            dialog._run_scan()
            self._wait_scan(dialog)
            self.assertEqual(dialog._items, [])
            self.assertFalse(dialog._create_btn.isEnabled())
            self.assertIn("No unmanaged content", dialog._detail_label.text())

    def test_zero_byte_single_file_is_still_a_known_size(self):
        (self.pnach / "1234ABCD.pnach").write_bytes(b"")
        dialog = widgets.InstalledScannerDialog(AppConfig(pnach_path=str(self.pnach)))
        self.addCleanup(dialog.close)
        self._wait_scan(dialog)
        dialog._list_widget.setCurrentRow(0)
        self.assertIn("Size: 0 B  |  Files: 1", dialog._detail_label.text())
        with patch.object(widgets, "CustomCardDialog") as card:
            dialog._on_create_card()
            self.assertEqual(card.call_args.kwargs["prefill"]["size_label"], "0 B")

    def test_partial_warning_survives_selection_and_clears_after_rescan(self):
        (self.pnach / "1234ABCD.pnach").write_bytes(b"patch")
        missing = self.root / "missing-textures"
        dialog = widgets.InstalledScannerDialog(
            AppConfig(textures_path=str(missing), pnach_path=str(self.pnach))
        )
        self.addCleanup(dialog.close)
        self._wait_scan(dialog)
        self.assertEqual(len(dialog._items), 1)
        self.assertFalse(dialog._scan_warning.isHidden())
        self.assertIn("Scan incomplete", dialog._scan_warning.text())
        self.assertIn("texture packs", dialog._scan_warning.text())
        self.assertIn("does not exist", dialog._scan_warning.text())
        dialog._list_widget.setCurrentRow(0)
        self.assertIn("1234ABCD.pnach", dialog._detail_label.text())
        self.assertFalse(dialog._scan_warning.isHidden())
        self.assertIn("Scan incomplete", dialog._scan_warning.text())
        missing.mkdir()
        dialog._run_scan()
        self._wait_scan(dialog)
        self.assertTrue(dialog._scan_warning.isHidden())
        self.assertEqual(len(dialog._items), 1)

    def test_empty_partial_scan_never_claims_success(self):
        dialog = widgets.InstalledScannerDialog(
            AppConfig(pnach_path=str(self.root / "missing"))
        )
        self.addCleanup(dialog.close)
        self._wait_scan(dialog)
        self.assertIn("Scan incomplete", dialog._scan_warning.text())
        self.assertNotIn("✅", dialog._detail_label.text())
        self.assertIn("accessible locations", dialog._detail_label.text())

    def test_empty_success_has_no_warning(self):
        dialog = widgets.InstalledScannerDialog(AppConfig(pnach_path=str(self.pnach)))
        self.addCleanup(dialog.close)
        self._wait_scan(dialog)
        self.assertTrue(dialog._scan_warning.isHidden())
        self.assertIn("✅ No unmanaged content", dialog._detail_label.text())

    def test_worker_is_responsive_and_uses_detached_snapshot(self):
        entered, release = threading.Event(), threading.Event()
        original_resolve = Path.resolve
        tracked = self.pnach / "1234ABCD.pnach"
        tracked.write_bytes(b"patch")
        mod = SimpleNamespace(discovered=True, path=str(tracked), deployed_files={})
        parent = QWidget()
        parent.db = SimpleNamespace(all=lambda: [mod])
        config = AppConfig(pnach_path=str(self.pnach))
        observed = {}
        main_thread = threading.get_ident()

        def resolve(path, *args, **kwargs):
            if str(path) == str(tracked):
                observed["resolve_thread"] = threading.get_ident()
            return original_resolve(path, *args, **kwargs)

        def scan(paths, managed_paths, **kwargs):
            observed["paths"] = paths
            observed["tracked"] = managed_paths
            observed["worker_thread"] = threading.get_ident()
            entered.set()
            if not release.wait(5):
                raise RuntimeError("worker timed out")
            return []

        with patch.object(installed_scanner, "scan_all", side_effect=scan), \
             patch.object(Path, "resolve", resolve):
            dialog = widgets.InstalledScannerDialog(config, parent)
            try:
                self._wait_until(entered.is_set)
                self.assertFalse(dialog._rescan_btn.isEnabled())
                fired = []
                QTimer.singleShot(0, lambda: fired.append(True))
                self._wait_until(lambda: bool(fired))
                dialog._run_scan()
                self.assertEqual(dialog._scan_id, 1)
                config.pnach_path = "changed"
                mod.path = "changed"
                mod.deployed_files["changed"] = {}
                self.assertEqual(observed["paths"].pnach_path, str(self.pnach))
                self.assertEqual(observed["tracked"], {str(tracked)})
                with self.assertRaises(AttributeError):
                    observed["paths"].pnach_path = "changed"
                with self.assertRaises(AttributeError):
                    observed["tracked"].add("changed")
                self.assertNotEqual(observed["worker_thread"], main_thread)
                self.assertEqual(observed["resolve_thread"], observed["worker_thread"])
            finally:
                release.set()
                self._wait_scan(dialog)
                dialog.close()
                parent.close()

    def test_closed_and_deleted_dialog_ignores_worker_result(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        def scan(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("worker timed out")
            return []

        original = widgets._scan_installed_content

        def run(*args):
            try:
                original(*args)
            finally:
                finished.set()

        with patch.object(installed_scanner, "scan_all", side_effect=scan), \
             patch.object(widgets, "_scan_installed_content", side_effect=run):
            dialog = widgets.InstalledScannerDialog(AppConfig(pnach_path=str(self.pnach)))
            try:
                self._wait_until(entered.is_set)
                dialog.close()
                dialog.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.assertTrue(sip.isdeleted(dialog))
            finally:
                release.set()
                self._wait_until(finished.is_set)
                QTest.qWait(20)

    def test_rescan_rejects_stale_results(self):
        dialog = widgets.InstalledScannerDialog(AppConfig(pnach_path=str(self.pnach)))
        self.addCleanup(dialog.close)
        self._wait_scan(dialog)
        old_id = dialog._scan_id
        (self.pnach / "1234ABCD.pnach").write_bytes(b"patch")
        entered, release = threading.Event(), threading.Event()
        original = installed_scanner.scan_all

        def scan(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("worker timed out")
            return original(*args, **kwargs)

        with patch.object(installed_scanner, "scan_all", side_effect=scan):
            dialog._run_scan()
            try:
                self._wait_until(entered.is_set)
                dialog._scan_finished(old_id, [], installed_scanner.ScanDiagnostics(), "")
                self.assertTrue(dialog._scanning)
                self.assertFalse(dialog._rescan_btn.isEnabled())
            finally:
                release.set()
                self._wait_scan(dialog)
        self.assertEqual(len(dialog._items), 1)
        dialog._scan_finished(old_id, [], installed_scanner.ScanDiagnostics(), "")
        self.assertEqual(len(dialog._items), 1)
        self.assertEqual(dialog._list_widget.count(), 1)

    def test_cancel_stops_scan_and_restores_retry_controls(self):
        entered, cancelled = threading.Event(), threading.Event()

        def scan(*args, **kwargs):
            entered.set()
            cancel_event = kwargs["cancel_event"]
            while not cancel_event.wait(0.01):
                pass
            cancelled.set()
            raise installed_scanner.ScanCancelled()

        with patch.object(installed_scanner, "scan_all", side_effect=scan):
            dialog = widgets.InstalledScannerDialog(AppConfig(pnach_path=str(self.pnach)))
            self.addCleanup(dialog.close)
            self._wait_until(entered.is_set)
            self.assertTrue(dialog._cancel_scan_btn.isEnabled())
            self.assertFalse(dialog._rescan_btn.isEnabled())
            QTest.mouseClick(dialog._cancel_scan_btn, Qt.MouseButton.LeftButton)
            self._wait_scan(dialog)

        self.assertTrue(cancelled.is_set())
        self.assertIn("Scan cancelled", dialog._detail_label.text())
        self.assertFalse(dialog._cancel_scan_btn.isEnabled())
        self.assertTrue(dialog._rescan_btn.isEnabled())
        self.assertEqual(dialog._items, [])

    def test_shutdown_prevents_worker_using_destroyed_relay(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        relay_holder = []
        original_relay = widgets._InstalledScanResult
        original_worker = widgets._scan_installed_content

        def make_relay(*args):
            relay = original_relay(*args)
            relay_holder.append(relay)
            return relay

        def scan(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("worker timed out")
            return []

        def run(*args):
            try:
                original_worker(*args)
            finally:
                finished.set()

        with patch.object(widgets, "_InstalledScanResult", side_effect=make_relay), \
             patch.object(widgets, "_scan_installed_content", side_effect=run), \
             patch.object(installed_scanner, "scan_all", side_effect=scan):
            dialog = widgets.InstalledScannerDialog(AppConfig(pnach_path=str(self.pnach)))
            try:
                self._wait_until(entered.is_set)
                relay = relay_holder[0]
                relay._stop()
                sip.delete(relay)
            finally:
                release.set()
                self._wait_until(finished.is_set)
                dialog.close()

    def test_result_relay_is_destroyed_on_ui_thread(self):
        destroyed = []
        original = widgets._InstalledScanResult

        def make_relay(*args):
            relay = original(*args)
            relay.destroyed.connect(lambda: destroyed.append(threading.get_ident()))
            return relay

        with patch.object(widgets, "_InstalledScanResult", side_effect=make_relay):
            dialog = widgets.InstalledScannerDialog(AppConfig(pnach_path=str(self.pnach)))
            self.addCleanup(dialog.close)
            self._wait_scan(dialog)
            self._wait_until(lambda: bool(destroyed))
        self.assertEqual(destroyed, [threading.get_ident()])

    def test_initialization_and_worker_errors_allow_rescan(self):
        parent = QWidget()
        parent.db = SimpleNamespace(all=lambda: (_ for _ in ()).throw(RuntimeError("database failed")))
        dialog = widgets.InstalledScannerDialog(AppConfig(pnach_path=str(self.pnach)), parent)
        self.addCleanup(parent.close)
        self.addCleanup(dialog.close)
        self.assertIn("database failed", dialog._detail_label.text())
        self.assertTrue(dialog._rescan_btn.isEnabled())
        parent.db.all = lambda: []
        with patch.object(installed_scanner, "scan_all", side_effect=RuntimeError("worker failed")):
            dialog._run_scan()
            self._wait_scan(dialog)
        self.assertIn("worker failed", dialog._detail_label.text())
        self.assertTrue(dialog._rescan_btn.isEnabled())
        with patch.object(widgets.threading.Thread, "start", side_effect=RuntimeError("start failed")):
            dialog._run_scan()
        self.assertIn("start failed", dialog._detail_label.text())
        self.assertTrue(dialog._rescan_btn.isEnabled())
        dialog._run_scan()
        self._wait_scan(dialog)
        self.assertIn("✅ No unmanaged content", dialog._detail_label.text())


if __name__ == "__main__":
    unittest.main()

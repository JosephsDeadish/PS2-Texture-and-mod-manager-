"""Installed-content discovery scheduling using the existing lightweight Qt fixtures."""

import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.core.mod_manager import ModManager
from src.models.mod import AppConfig, ModInfo, ModType
from tests import test_core as _fixtures


_REAL_THREAD = threading.Thread
_REAL_SCAN = ModManager.scan_installed_content


class TestInstalledDiscovery(unittest.TestCase):
    def setUp(self):
        self.module = _fixtures.TestLibraryPanelStatePersistence()._import_library_panel()
        self.panel = panel = self.module.LibraryPanel.__new__(self.module.LibraryPanel)
        panel.config = AppConfig(pnach_path="/patches")
        panel.db = MagicMock()
        panel.db.all.return_value = [
            ModInfo(id="one", name="Patch", path="/source.pnach", mod_type=ModType.PNACH),
        ]
        panel.manager = MagicMock()
        panel.manager.apply_installed_content.return_value = 1
        panel._installed_generation = 0
        panel._installed_active = None
        panel._installed_pending = None
        panel._installed_error = ""
        panel._installed_stop = threading.Event()
        panel._on_mod_toggled = MagicMock()
        panel._update_scan_status = MagicMock()
        panel.emit_status = MagicMock()
        self.relay = patch.object(self.module, "_InstalledScanResult").start()
        self.thread = patch("threading.Thread").start()
        self.scan = patch.object(self.module.ModManager, "scan_installed_content").start()
        self.scan.return_value = object()
        self.addCleanup(patch.stopall)

    def _run_worker(self):
        self.thread.call_args.kwargs["target"]()
        return self.relay.return_value.finished.emit.call_args.args

    def test_request_returns_without_scanning_or_writing_database(self):
        self.panel._sync_installed_content()
        self.scan.assert_not_called()
        self.panel.manager.apply_installed_content.assert_not_called()
        self.panel.db.add_many.assert_not_called()
        self.thread.assert_called_once()
        self.assertTrue(self.thread.call_args.kwargs["daemon"])
        self.relay.return_value.finished.connect.assert_called_once_with(
            self.panel._on_installed_scan_finished,
        )

    def test_worker_uses_detached_inputs_and_only_completion_applies(self):
        panel = self.panel
        panel._sync_installed_content()
        panel.config.pnach_path = "/changed"
        panel.db.all.return_value[0].name = "Edited while scanning"
        worker = self.thread.call_args.kwargs["target"]
        ui_thread = threading.get_ident()
        worker_threads = []
        self.scan.side_effect = lambda *_: worker_threads.append(threading.get_ident()) or "snapshot"
        thread = _REAL_THREAD(target=worker)
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(worker_threads), 1)
        self.assertNotEqual(worker_threads[0], ui_thread)
        config, mods = self.scan.call_args.args
        self.assertEqual(config.pnach_path, "/patches")
        self.assertEqual(mods[0].name, "Patch")
        panel.manager.apply_installed_content.assert_not_called()
        # A settings change rejects the old result rather than applying it.
        panel._on_installed_scan_finished(*self.relay.return_value.finished.emit.call_args.args)
        panel.manager.apply_installed_content.assert_not_called()
        self.assertEqual(self.thread.call_count, 2)

    def test_current_completion_applies_once_and_refreshes_existing_view(self):
        panel = self.panel
        panel._sync_installed_content()
        result = self._run_worker()
        self.scan.assert_called_once()
        panel._on_installed_scan_finished(*result)
        panel.manager.apply_installed_content.assert_called_once_with(self.scan.return_value, panel.config)
        panel._on_mod_toggled.assert_called_once_with()
        panel.emit_status.assert_called_once_with("Detected and added 1 installed item(s)")
        panel._on_installed_scan_finished(*result)
        panel.manager.apply_installed_content.assert_called_once()

    def test_real_scan_registers_in_place_only_on_ui_completion(self):
        panel = self.panel
        ui_thread = threading.get_ident()
        registered = []

        def all_mods():
            self.assertEqual(threading.get_ident(), ui_thread)
            return list(registered)

        def add_many(mods, enable_existing):
            self.assertEqual(threading.get_ident(), ui_thread)
            registered.extend(mods)

        panel.db.all.side_effect = all_mods
        panel.db.add_many.side_effect = add_many
        panel.manager = ModManager(panel.db)
        self.scan.side_effect = _REAL_SCAN
        with tempfile.TemporaryDirectory(dir=".") as directory:
            root = Path(directory).resolve()
            source = root / "1234ABCD.pnach"
            source.write_text("gametitle=Test game\npatch=1,EE,00000000,word,00000000\n")
            before = {p.name: p.read_bytes() for p in root.iterdir()}
            panel.config.pnach_path = str(root)
            panel._sync_installed_content()
            worker = _REAL_THREAD(target=self.thread.call_args.kwargs["target"])
            worker.start()
            worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(registered, [])
            panel.db.add_many.assert_not_called()
            panel._on_installed_scan_finished(
                *self.relay.return_value.finished.emit.call_args.args,
            )
            self.assertEqual(len(registered), 1)
            self.assertEqual(registered[0].path, str(source))
            self.assertTrue(registered[0].discovered)
            self.assertEqual(registered[0].deployed_files, {})
            self.assertEqual(before, {p.name: p.read_bytes() for p in root.iterdir()})
            self.thread.assert_called_once()

    def test_repeated_refreshes_run_only_active_and_latest_generation(self):
        panel = self.panel
        panel._sync_installed_content()
        first = self._run_worker()
        for _ in range(5):
            panel._sync_installed_content()
        self.thread.assert_called_once()
        panel._on_installed_scan_finished(*first)
        panel.manager.apply_installed_content.assert_not_called()
        self.assertEqual(self.thread.call_count, 2)
        latest = self._run_worker()
        self.assertEqual(latest[0], panel._installed_generation)
        panel._on_installed_scan_finished(*latest)
        panel.manager.apply_installed_content.assert_called_once()

    def test_pending_scan_snapshots_database_at_actual_start(self):
        panel = self.panel
        panel._sync_installed_content()
        first = self._run_worker()
        panel._sync_installed_content()
        panel.db.all.return_value[0].name = "Newest record"
        panel._on_installed_scan_finished(*first)
        self._run_worker()
        self.assertEqual(self.scan.call_args.args[1][0].name, "Newest record")

    def test_deployment_change_queues_one_followup_with_current_ownership(self):
        panel = self.panel
        panel._sync_installed_content()
        first = self._run_worker()
        mod = panel.db.all.return_value[0]
        mod.deployed_files["/textures/SLUS-00001/replacements/new.png"] = {"stat": [1]}
        panel._on_installed_scan_finished(*first)
        panel.manager.apply_installed_content.assert_called_once()
        self.assertEqual(self.thread.call_count, 2)
        second = self._run_worker()
        self.assertEqual(
            self.scan.call_args.args[1][0].deployed_files,
            mod.deployed_files,
        )
        panel._on_installed_scan_finished(*second)
        self.assertEqual(panel.manager.apply_installed_content.call_count, 2)
        self.assertEqual(self.thread.call_count, 2)
        self.assertIsNone(panel._installed_active)

    def test_removal_during_scan_queues_followup(self):
        panel = self.panel
        panel._sync_installed_content()
        result = self._run_worker()
        panel.db.all.return_value = []
        panel._on_installed_scan_finished(*result)
        self.assertEqual(self.thread.call_count, 2)
        self._run_worker()
        self.assertEqual(self.scan.call_args.args[1], [])

    def test_configuration_change_without_refresh_starts_new_scan(self):
        panel = self.panel
        panel._sync_installed_content()
        old = self._run_worker()
        panel.config.textures_path = "/new-textures"
        panel._on_installed_scan_finished(*old)
        panel.manager.apply_installed_content.assert_not_called()
        self.assertEqual(self.thread.call_count, 2)
        panel._on_installed_scan_finished(*self._run_worker())
        panel.manager.apply_installed_content.assert_called_once()

    def test_worker_failure_keeps_database_and_allows_retry(self):
        panel = self.panel
        panel._sync_installed_content()
        self.scan.side_effect = OSError("permission denied")
        with self.assertLogs(self.module.logger, level="WARNING"):
            result = self._run_worker()
        panel._on_installed_scan_finished(*result)
        self.assertEqual(panel._installed_error, "permission denied")
        panel.manager.apply_installed_content.assert_not_called()
        panel._on_mod_toggled.assert_not_called()
        panel._sync_installed_content()
        self.assertEqual(panel._installed_error, "")
        self.assertEqual(self.thread.call_count, 2)

    def test_apply_failure_is_reported_without_restarting_scan(self):
        panel = self.panel
        panel._sync_installed_content()
        panel.manager.apply_installed_content.side_effect = OSError("disk full")
        with self.assertLogs(self.module.logger, level="WARNING"):
            panel._on_installed_scan_finished(*self._run_worker())
        self.assertEqual(panel._installed_error, "disk full")
        panel._on_mod_toggled.assert_not_called()
        self.thread.assert_called_once()

    def test_thread_start_failure_is_retryable(self):
        self.thread.return_value.start.side_effect = RuntimeError("no threads")
        with self.assertLogs(self.module.logger, level="WARNING"):
            self.panel._sync_installed_content()
        self.assertIsNone(self.panel._installed_active)
        self.assertEqual(self.panel._installed_error, "no threads")
        self.relay.return_value.deleteLater.assert_called_once()
        self.thread.return_value.start.side_effect = None
        self.panel._sync_installed_content()
        self.assertIsNotNone(self.panel._installed_active)

    def test_progress_and_failure_remain_visible_without_disc_scan(self):
        panel = self.panel
        panel._library_scan_error = ""
        panel._scan_active = None
        panel._scan_pending = None
        panel._scan_status = MagicMock()
        panel._sync_installed_content()
        self.module.LibraryPanel._update_scan_status(panel)
        self.assertIn("Discovering installed content", panel._scan_status.setText.call_args.args[0])
        panel._installed_active = None
        panel._installed_error = "unavailable"
        self.module.LibraryPanel._update_scan_status(panel)
        message = panel._scan_status.setText.call_args.args[0]
        self.assertIn("unavailable", message)
        self.assertIn("retry", message)
        panel._scan_status.setVisible.assert_called_with(True)

    def test_shutdown_discards_pending_and_already_queued_completion(self):
        panel = self.panel
        panel._sync_installed_content()
        result = self._run_worker()
        panel._sync_installed_content()
        panel._stop_installed_discovery()
        panel._on_installed_scan_finished(*result)
        panel._sync_installed_content()
        panel.manager.apply_installed_content.assert_not_called()
        self.assertIsNone(panel._installed_pending)
        self.thread.assert_called_once()

    def test_constructor_connects_app_quit_and_destruction_cancellation(self):
        application = MagicMock()
        widgets = types.ModuleType("PyQt6.QtWidgets")
        widgets.QApplication = application
        panel = self.panel
        panel.destroyed = MagicMock()
        with patch.dict(sys.modules, {"PyQt6.QtWidgets": widgets}), patch.object(
            self.module.BasePanel, "__init__", lambda *_: None,
        ), patch.object(self.module.LibraryPanel, "_build"):
            self.module.LibraryPanel.__init__(panel, panel.db, panel.config)
        application.instance.return_value.aboutToQuit.connect.assert_called_once_with(
            panel._stop_installed_discovery,
        )
        destroyed = panel.destroyed.connect.call_args.args[0]
        destroyed(object())
        self.assertTrue(panel._installed_stop.is_set())

    def test_worker_after_panel_destruction_does_not_emit_or_retain_panel(self):
        self.panel._sync_installed_content()
        worker = self.thread.call_args.kwargs["target"]
        self.assertNotIn(self.panel, [
            cell.cell_contents for cell in worker.__closure__
            if not isinstance(cell.cell_contents, list)
        ])
        self.assertTrue(any(
            cell.cell_contents is self.relay.return_value for cell in worker.__closure__
        ))
        self.panel._installed_stop.set()
        worker()
        self.scan.assert_not_called()
        self.relay.return_value.finished.emit.assert_not_called()
        self.relay.return_value.deleteLater.assert_called_once()

    def test_qt_teardown_during_emission_is_harmless(self):
        self.panel._sync_installed_content()
        self.relay.return_value.finished.emit.side_effect = RuntimeError("wrapped object deleted")
        self.thread.call_args.kwargs["target"]()
        self.panel.manager.apply_installed_content.assert_not_called()


if __name__ == "__main__":
    unittest.main()

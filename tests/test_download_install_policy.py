import io
import os
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from src.core.resumable_downloads import DownloadQueue
from src.models.mod import AppConfig


def _zip_bytes(name, content):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr(name, content)
    return payload.getvalue()


def _wait(app, predicate, timeout=8, diagnostic=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    details = f": {diagnostic()!r}" if diagnostic else ""
    raise AssertionError(f"Timed out waiting for download installation{details}")


class _ArchiveHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.requests += 1
        body = self.server.payloads.get(self.path)
        if body is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", '"fixture-v1"')
        self.end_headers()
        self.wfile.write(body)


class DownloadInstallPolicyTests(unittest.TestCase):
    def test_preference_is_explicit_persistent_and_defaults_to_download_only(self):
        config = AppConfig()
        self.assertEqual(config.download_install_mode, "download_only")
        self.assertEqual(
            AppConfig.from_dict(config.to_dict()).download_install_mode,
            "download_only",
        )
        self.assertEqual(
            AppConfig.from_dict({"download_install_mode": "automatic"}).download_install_mode,
            "automatic",
        )
        self.assertEqual(
            AppConfig.from_dict({"download_install_mode": "unknown"}).download_install_mode,
            "download_only",
        )

    def test_qt_settings_control_saves_all_install_modes(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication, QScrollArea, QPushButton
        from src.ui.settings_panel import SettingsPanel

        app = QApplication.instance() or QApplication([])
        config = AppConfig()
        with patch("src.ui.settings_panel.save_config"):
            panel = SettingsPanel(config)
            panel.resize(900, 800)
            panel.show()
            app.processEvents()
            self.assertEqual(panel._download_install_mode.currentData(), "download_only")
            for mode in ("review", "automatic", "download_only"):
                panel._download_install_mode.setCurrentIndex(
                    panel._download_install_mode.findData(mode)
                )
                screenshot = os.environ.get("DOWNLOAD_SETTINGS_SCREENSHOT")
                if screenshot and mode == "automatic":
                    scroll = panel.findChild(QScrollArea)
                    scroll.ensureWidgetVisible(panel._download_install_mode)
                    QTest.qWait(100)
                    self.assertTrue(panel.grab().save(screenshot))
                button = next(
                    button for button in panel.findChildren(QPushButton)
                    if button.text() == "💾 Save Settings"
                )
                deadline = time.monotonic() + 8
                while not button.isEnabled() and time.monotonic() < deadline:
                    QTest.qWait(20)
                self.assertTrue(button.isEnabled(), panel._feedback_lbl.text())
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                app.processEvents()
                self.assertEqual(config.download_install_mode, mode)
            panel.close()
            panel.deleteLater()
            app.processEvents()

    def test_automatic_policy_refuses_unassigned_archive_and_unsafe_storage(self):
        from src.ui.downloads_panel import _automatic_install_problem

        class Queue:
            def groups(self):
                return []

        with tempfile.TemporaryDirectory(dir=".") as temporary:
            root = Path(temporary).resolve()
            entry = {
                "destination": str(root / "Pack.part01.rar"),
                "install_metadata": {
                    "mod_type": "cover_art",
                    "game_id": "SLUS-20062",
                },
            }
            self.assertIn(
                "Group all archive parts",
                _automatic_install_problem(entry, Queue(), str(root)),
            )
            entry["destination"] = str(root / "mod.txt")
            self.assertIn(
                "supported",
                _automatic_install_problem(entry, Queue(), str(root)),
            )
            entry["destination"] = str(root / "mod.zip")
            entry["install_metadata"]["game_id"] = "XXXX-12345"
            self.assertIn(
                "reliable",
                _automatic_install_problem(entry, Queue(), str(root)),
            )
            target = root / "target"
            target.mkdir()
            link = root / "linked-storage"
            try:
                link.symlink_to(target, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("directory symlinks unavailable")
            entry["install_metadata"]["game_id"] = "SLUS-20062"
            self.assertIn(
                "link or reparse",
                _automatic_install_problem(entry, Queue(), str(link)),
            )

    def test_qt_group_action_and_automatic_multipart_install(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication, QMenu, QPushButton, QInputDialog
        from src.core.mod_manager import ModManager
        from src.ui.downloads_panel import DownloadsPanel

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory(dir=".") as temporary:
            root = Path(temporary).resolve()
            storage = root / "storage"
            storage.mkdir()
            self.server = ThreadingHTTPServer(("127.0.0.1", 0), _ArchiveHandler)
            self.server.requests = 0
            self.server.payloads = {
                "/part1": _zip_bytes("cover-one.png", b"one"),
                "/part2": _zip_bytes("cover-two.png", b"two"),
            }
            threading.Thread(target=self.server.serve_forever, daemon=True).start()
            self.addCleanup(self.server.server_close)
            self.addCleanup(self.server.shutdown)

            class Database:
                def __init__(self):
                    self.mods = []

                def all(self):
                    return list(self.mods)

                def add(self, mod):
                    self.mods.append(mod)

            db = Database()
            config = AppConfig(
                mods_storage_path=str(storage),
                download_install_mode="automatic",
            )
            queue_path = root / "download_queue.json"
            with patch("src.core.config_manager.get_exe_dir", return_value=root), \
                    patch("src.ui.downloads_panel.save_config"), \
                    patch("src.core.download_history.record_event"), \
                    patch.object(ModManager, "_fetch_thumbnail", return_value=""), \
                    patch.object(QInputDialog, "getText", return_value=("fixture archive", True)):
                panel = DownloadsPanel(config, db=db)
                panel.resize(1100, 900)
                panel.show()
                _wait(app, lambda: panel._download_queue is not None)
                queue = panel._download_queue
                metadata = {
                    "name": "Fixture archive",
                    "game_id": "SLUS-20062",
                    "mod_type": "cover_art",
                    "version": "1.0",
                    "catalogue_id": "fixture-source/cover_art/fixture-pack",
                    "source_url": "https://example.test/fixture-pack",
                }
                url = f"http://127.0.0.1:{self.server.server_port}"
                first = queue.add(
                    url + "/part1", str(root / "Pack_Part1.zip"),
                    install_mode="automatic", metadata=metadata,
                )
                second = queue.add(
                    url + "/part2", str(root / "Pack_Part2.zip"),
                    install_mode="automatic", metadata=metadata,
                )
                queue.configure(max_concurrent=2, retry_limit=0)
                queue.start(first)
                queue.start(second)
                _wait(app, lambda: all(
                    item["status"] == "completed" for item in queue.entries()
                ), diagnostic=queue.entries)
                panel._refresh_queue()
                table = panel._queue_list
                for row in range(2):
                    index = table.model().index(row, 0)
                    QTest.mouseClick(
                        table.viewport(), Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.ControlModifier if row else Qt.KeyboardModifier.NoModifier,
                        table.visualRect(index).center(),
                    )
                buttons = {
                    button.text(): button
                    for button in panel.findChildren(QPushButton)
                }
                QTest.mouseClick(buttons["More"], Qt.MouseButton.LeftButton)
                menu = next(menu for menu in panel.findChildren(QMenu) if menu.isVisible())
                action = next(
                    action for action in menu.actions()
                    if action.text() == "Group selected as multipart…"
                )
                QTest.mouseClick(
                    menu, Qt.MouseButton.LeftButton,
                    pos=menu.actionGeometry(action).center(),
                )
                _wait(app, lambda: len(queue.groups()) == 1)
                group_id = queue.groups()[0]["id"]
                _wait(app, lambda: all(
                    item["install_state"] == "installed" or bool(item["install_error"])
                    for item in queue.groups()[0]["entries"]
                ), diagnostic=queue.groups)
                self.assertEqual(
                    [item["install_state"] for item in queue.groups()[0]["entries"]],
                    ["installed", "installed"],
                    queue.groups(),
                )
                self.assertEqual(len(db.mods), 1)
                mod = db.mods[0]
                self.assertFalse(mod.enabled)
                self.assertEqual(mod.download_queue_id, group_id)
                self.assertEqual(
                    mod.catalogue_id, "fixture-source/cover_art/fixture-pack",
                )
                self.assertEqual(mod.version, "1.0")
                self.assertEqual(mod.source_url, "https://example.test/fixture-pack")
                self.assertTrue((Path(mod.path) / "cover-one.png").exists())
                self.assertTrue((Path(mod.path) / "cover-two.png").exists())
                self.assertEqual(self.server.requests, 2)
                panel._refresh_queue()
                panel._refresh_queue()
                self.assertEqual(len(db.mods), 1)
                self.assertEqual(self.server.requests, 2)
                self.assertIn("Installed in the mod library", panel._queue_location.text())
                screenshot = os.environ.get("DOWNLOAD_INSTALL_SCREENSHOT")
                if screenshot:
                    self.assertTrue(panel.grab().save(screenshot))
                panel.close()
                panel.deleteLater()
                app.processEvents()


if __name__ == "__main__":
    unittest.main()

import os
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class DownloadHistoryQtTests(unittest.TestCase):
    def test_review_button_recovers_after_dialog_failure(self):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication
        from src.core.download_history import HistoryEntry
        from src.models.mod import AppConfig
        from src.ui.downloads_panel import DownloadsPanel

        app = QApplication.instance() or QApplication([])
        entry = HistoryEntry(
            id="history-1", timestamp="2026-10-17T10:00:00",
            mod_name="Test Pack", mod_type="texture_pack",
            serial="SLUS-12345", source_url="https://example.com/pack",
            status="failed",
        )
        with tempfile.TemporaryDirectory() as root, \
                patch("src.core.config_manager.get_exe_dir", return_value=root), \
                patch("src.ui.downloads_panel.save_config"), \
                patch("src.core.download_history.list_history", return_value=[entry]), \
                patch("src.ui.browse_panel.DownloadInstallDialog",
                      side_effect=RuntimeError("test dialog failure")) as dialog:
            panel = DownloadsPanel(AppConfig(), db=object())
            try:
                panel.show()
                panel._refresh_history()
                panel._list_widget.setCurrentRow(0)
                deadline = time.monotonic() + 5
                with self.assertLogs("src.ui.downloads_panel", level="ERROR") as logs:
                    while panel._download_queue is None and time.monotonic() < deadline:
                        app.processEvents()
                        QTest.qWait(10)
                self.assertIsNotNone(panel._download_queue)
                self.assertTrue(any(
                    "Could not read installed downloads" in message
                    for message in logs.output
                ))
                self.assertTrue(panel._review_download_btn.isEnabled())
                with self.assertLogs("src.ui.downloads_panel", level="WARNING"):
                    QTest.mouseClick(panel._review_download_btn, Qt.MouseButton.LeftButton)
                self.assertEqual(dialog.call_count, 1)
                self.assertTrue(panel._review_download_btn.isEnabled())
                self.assertFalse(panel._history_download_open)
                panel._list_widget.setCurrentRow(-1)
                app.processEvents()
                self.assertFalse(panel._review_download_btn.isEnabled())
            finally:
                panel.close()
                panel.deleteLater()
                app.processEvents()


if __name__ == "__main__":
    unittest.main()

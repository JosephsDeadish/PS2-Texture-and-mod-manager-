"""Real Qt PS1 browsing and export interactions."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox

from src.core.memory_card import discover_memcards
from src.models.mod import AppConfig
from tests.test_memcard_psu_ui import _load_real_memcard_panel
from tests.test_memory_card_ps1 import reference_card


class PS1WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.module = _load_real_memcard_panel(cls)

    def test_browse_search_export_and_block_ps2_actions(self):
        with tempfile.TemporaryDirectory() as work, \
                patch.object(self.module, "save_config"), \
                patch("src.core.pcsx2_layout.find_pcsx2_config_dirs", return_value=[]):
            root = Path(work)
            card = root / "example.mcr"
            original = reference_card()
            card.write_bytes(original)
            config = AppConfig(memcards_path=str(root))
            self.assertIn(str(card), discover_memcards(config).cards)
            panel = self.module.MemoryCardPanel(config)
            try:
                panel._current_card = str(card)
                panel._load_saves()
                self.assertIn("PS1 raw card", panel._info_lbl.text())
                self.assertFalse(panel._card_valid)
                panel._saves_list.setCurrentRow(0)
                self.assertTrue(panel._export_mcs_btn.isEnabled())
                for button in (panel._export_btn, panel._export_psu_btn, panel._copy_btn,
                               panel._import_btn, panel._delete_save_btn, panel._restore_card_btn):
                    self.assertFalse(button.isEnabled(), button.text())
                self.assertGreaterEqual(
                    panel._memcard_workspace_layout.selector.findText("Export saves"), 0
                )
                target = root / "save.mcs"
                with patch.object(QFileDialog, "getSaveFileName", return_value=(str(target), "")):
                    panel._export_mcs_btn.click()
                self.assertTrue(target.is_file())
                with patch.object(QFileDialog, "getSaveFileName", return_value=(str(target), "")), \
                        patch.object(QMessageBox, "warning") as warning:
                    panel._export_mcs_btn.click()
                warning.assert_called_once()
                self.assertEqual(card.read_bytes(), original)
                panel._search_edit.setText("missing")
                panel._on_save_filter_changed()
                self.assertEqual(panel._saves_list.count(), 0)
            finally:
                panel.close()
                panel.deleteLater()


if __name__ == "__main__":
    unittest.main()

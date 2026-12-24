import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from src.core.installed_scanner import UnmanagedItem
from src.models.mod import AppConfig, ModType
from src.ui.cheats_panel import CheatsPanel


class _EmptyDB:
    def all(self):
        return []

    def by_type(self, _mod_type):
        return []


class TestCheatsPanel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_external_pnach_is_inspectable_and_layout_compacts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "SLUS-20062_F0A235B4.pnach"
            path.write_text(
                "// preserved note\n"
                "customdirective=visible\n"
                "patch=1,EE,00123456,word,00000001\n",
                encoding="utf-8",
            )
            item = UnmanagedItem(
                item_type=ModType.PNACH,
                name=path.name,
                path=path,
                serial="SLUS-20062",
                crc="F0A235B4",
                diagnostic="1 unrecognized line preserved for review.",
            )
            with patch("src.ui.cheats_panel.QTimer.singleShot"):
                panel = CheatsPanel(_EmptyDB(), AppConfig())
            panel.set_game(SimpleNamespace(
                serial="SLUS-20062",
                title="Test Game",
                display_name="Test Game",
                crcs=["F0A235B4"],
            ))
            panel.show()
            panel._on_scan_results([item], "")
            self.assertEqual(panel._table.rowCount(), 1)
            self.assertEqual(panel._table.item(0, 3).text(), "Compatible CRC")
            panel._table.selectRow(0)
            self.app.processEvents()
            details = panel._details.toPlainText()
            self.assertIn("External file · not manager-controlled", details)
            self.assertIn("customdirective=visible", details)
            self.assertIn(item.diagnostic, details)
            panel._on_scan_results([item], "")
            self.assertTrue(panel._table.selectionModel().selectedRows())

            panel.resize(840, 540)
            self.app.processEvents()
            self.assertTrue(panel._table.isColumnHidden(2))
            self.assertTrue(panel._table.isColumnHidden(5))
            panel.close()
            self.app.processEvents()

    def test_scanned_serials_populate_game_selector_without_cross_game_crc_matches(self):
        from src.core.installed_scanner import scan_pnach

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for name in (
                "SLUS-20062_F0A235B4.pnach",
                "SLUS-99999_F0A235B4.pnach",
                "F0A235B4.pnach",
                "unidentified.pnach",
            ):
                (root / name).write_text(
                    "patch=1,EE,00123456,word,00000001\n", encoding="utf-8"
                )
            with patch("src.ui.cheats_panel.QTimer.singleShot"):
                panel = CheatsPanel(_EmptyDB(), AppConfig())
            try:
                panel._on_scan_results(scan_pnach(str(root)), "")
                self.assertGreater(panel._game_combo.findData("SLUS-20062"), 0)
                self.assertGreater(panel._game_combo.findData("SLUS-99999"), 0)
                self.assertEqual(panel._table.rowCount(), 4)
                panel.set_game(SimpleNamespace(
                    serial="SLUS-20062", title="Example",
                    display_name="Example", crcs=["F0A235B4"],
                ))
                names = {
                    panel._table.item(row, 1).text()
                    for row in range(panel._table.rowCount())
                }
                self.assertEqual(names, {
                    "SLUS-20062_F0A235B4.pnach", "F0A235B4.pnach",
                })
                self.assertIn("2 external", panel._count_label.text())
            finally:
                panel.close()
                panel.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()

import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from src.models.mod import AppConfig, ModInfo, ModType
from src.ui.cheats_panel import CheatsPanel, _PnachScanThread


class TestCheatRevisionSelection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        save_config = patch("src.ui.cheats_panel.save_config")
        save_config.start()
        self.addCleanup(save_config.stop)

    def test_scan_reports_inaccessible_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = str(Path(temporary) / "missing")
            worker = _PnachScanThread(missing, "", threading.Event())
            results = []
            worker.results_ready.connect(lambda items, error: results.append((items, error)))
            worker.run()
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0][0], [])
            self.assertIn("missing", results[0][1])

    def test_revision_mismatch_blocks_activation_and_unknown_scan_count(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "11111111.pnach"
            source.write_text("patch=1,EE,00123456,word,00000001\n", encoding="utf-8")
            mod = ModInfo(
                id="cheat", name="Health", mod_type=ModType.CHEAT,
                path=str(root), files=[source.name], game_id="SLUS-20062",
                enabled=False,
            )
            db = SimpleNamespace(all=lambda: [mod])
            with patch("src.ui.cheats_panel.QTimer.singleShot"):
                panel = CheatsPanel(db, AppConfig())
            try:
                panel.set_game(SimpleNamespace(
                    serial="SLUS-20062", title="Example title",
                    crcs=["11111111", "22222222"],
                ))
                self.assertIn("Example title", panel._game_combo.currentText())
                self.assertIn("unknown external", panel._count_label.text())
                panel.manager.set_enabled_many = Mock(return_value=(1, []))
                panel._revision_combo.setCurrentIndex(
                    panel._revision_combo.findData("22222222")
                )
                self.assertEqual(panel._compatibility(["11111111"]), "CRC mismatch")
                with patch("src.ui.cheats_panel.QMessageBox.warning") as warning:
                    panel._set_states({mod.id: True})
                warning.assert_called_once()
                panel.manager.set_enabled_many.assert_not_called()
                panel._revision_combo.setCurrentIndex(
                    panel._revision_combo.findData("11111111")
                )
                panel._set_states({mod.id: True})
                panel.manager.set_enabled_many.assert_called_once_with(
                    {mod.id: True}, panel.config,
                )
                panel.config.cheats_path = str(root)
                panel._on_scan_results([], "")
                self.assertIn("0 external", panel._count_label.text())
            finally:
                panel.close()
                panel.deleteLater()
                self.app.processEvents()

    def test_external_source_edit_while_editor_open_is_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "11111111.pnach"
            original = b"patch=1,EE,00123456,word,00000001\n"
            source.write_bytes(original)
            mod = ModInfo(
                id="cheat", name="Health", mod_type=ModType.CHEAT,
                path=str(root), files=[source.name], game_id="SLUS-20062",
                enabled=False,
            )
            db = SimpleNamespace(all=lambda: [mod], update=Mock())
            with patch("src.ui.cheats_panel.QTimer.singleShot"):
                panel = CheatsPanel(db, AppConfig())
            try:
                externally_changed = b"patch=1,EE,00123456,word,00000002\n"
                source.write_bytes(externally_changed)
                values = {
                    "name": "Edited", "category": "", "description": "",
                    "game_id": "SLUS-20062", "raw_text": original.decode(),
                }
                with patch("src.ui.cheats_panel.QMessageBox.critical") as error:
                    panel._save_managed_cheat(
                        mod, source, values, expected_source=original,
                    )
                error.assert_called_once()
                self.assertIn("changed while the editor was open", error.call_args.args[2])
                self.assertEqual(source.read_bytes(), externally_changed)
                self.assertEqual(mod.name, "Health")
                db.update.assert_not_called()
            finally:
                panel.close()
                panel.deleteLater()
                self.app.processEvents()

    def test_inspector_shows_comparison_against_same_revision(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            mods = []
            for name, value in (("Health", "01"), ("Alternative", "02")):
                folder = root / name
                folder.mkdir()
                source = folder / "11111111.pnach"
                source.write_text(
                    f"patch=1,EE,00123456,byte,{value}\n", encoding="utf-8",
                )
                mods.append(ModInfo(
                    id=name, name=name, mod_type=ModType.CHEAT,
                    path=str(folder), files=[source.name], game_id="SLUS-20062",
                ))
            with patch("src.ui.cheats_panel.QTimer.singleShot"):
                panel = CheatsPanel(SimpleNamespace(all=lambda: mods), AppConfig())
            try:
                lines = panel._comparison_details(mods[0], root / "Health" / "11111111.pnach")
                text = "\n".join(lines)
                self.assertIn("Alternative", text)
                self.assertIn("confirmed write conflict", text)
                self.assertIn("runtime effects are not analyzed", text)
            finally:
                panel.close()
                panel.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()

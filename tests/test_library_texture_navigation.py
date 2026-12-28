"""All Mods uses the shared metadata-aware texture browser."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PyQt6.QtTest import QSignalSpy
from PyQt6.QtWidgets import QApplication, QPushButton

from src.models.mod import ModInfo, ModType
from src.ui.library_panel import LibraryPanel, _ModRow


class LibraryTextureNavigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_texture_row_emits_existing_record_id(self):
        mod = ModInfo("pack", "Pack", ModType.TEXTURE_PACK, "/pack")
        row = _ModRow(mod, MagicMock(), show_game_action=True)
        self.addCleanup(row.close)
        spy = QSignalSpy(row.browse_textures_requested)
        button = next(button for button in row.findChildren(QPushButton)
                      if button.text() == "Textures")
        button.click()
        self.assertEqual(list(spy), [["pack"]])
        self.assertIn("Pack", button.accessibleName())

    def test_other_mod_types_do_not_offer_texture_management(self):
        row = _ModRow(
            ModInfo("save", "Save", ModType.SAVE_FILE, "/save"),
            MagicMock(), show_game_action=True,
        )
        self.addCleanup(row.close)
        self.assertFalse(any(button.text() == "Textures"
                             for button in row.findChildren(QPushButton)))

    def test_library_navigation_reuses_shared_provider_map(self):
        mod = ModInfo("pack", "Pack", ModType.TEXTURE_PACK, "/pack")
        db = MagicMock()
        db.get.return_value = mod
        panel = SimpleNamespace(db=db, config=object(), manager=object())
        with patch(
            "src.ui.texture_browser.texture_provider_map", return_value={"target": []},
        ) as build, patch("src.ui.texture_browser.TexturePackBrowserDialog") as browser:
            LibraryPanel._browse_mod_textures(panel, "pack")
        build.assert_called_once_with(db, panel.manager, "pack")
        browser.assert_called_once_with(
            mod, panel.config, {"target": []}, panel, manager=panel.manager,
        )
        browser.return_value.exec.assert_called_once()

    def test_game_texture_action_opens_one_browser_for_all_associated_packs(self):
        from src.core.game_library import GameEntry

        packs = [
            ModInfo("pack-b", "Beta", ModType.TEXTURE_PACK, "/beta", game_id="SLUS-20062"),
            ModInfo("pack-a", "Alpha", ModType.TEXTURE_PACK, "/alpha", game_id="SLUS-20062"),
            ModInfo("other", "Other", ModType.TEXTURE_PACK, "/other", game_id="SLES-50000"),
        ]
        db = MagicMock()
        db.by_type.return_value = packs
        panel = SimpleNamespace(
            db=db, config=object(), manager=object(),
            emit_status=MagicMock(),
        )
        game = GameEntry(
            path="/games/dark-cloud.iso", filename="dark-cloud.iso",
            serial="SLUS-20062", title="Dark Cloud",
        )
        with patch(
            "src.ui.texture_browser.texture_provider_map_for_mods",
            return_value={"shared.png": []},
        ) as build, patch(
            "src.ui.texture_browser.TexturePackBrowserDialog",
        ) as browser:
            LibraryPanel._browse_game_textures(panel, game)

        build.assert_called_once_with(db, panel.manager, {"pack-a", "pack-b"})
        args, kwargs = browser.call_args
        self.assertEqual(args[0].id, "pack-a")
        self.assertEqual(args[2], {"shared.png": []})
        self.assertEqual([mod.id for mod in kwargs["source_mods"]], ["pack-a", "pack-b"])
        browser.return_value.exec.assert_called_once()

    def test_mod_workspace_navigation_uses_the_same_provider_map(self):
        from src.ui.mod_panel import ModPanel

        mod = ModInfo("pack", "Pack", ModType.TEXTURE_PACK, "/pack")
        db = MagicMock()
        db.get.return_value = mod
        panel = SimpleNamespace(db=db, config=object(), manager=object())
        with patch(
            "src.ui.texture_browser.texture_provider_map", return_value={"target": []},
        ) as build, patch("src.ui.texture_browser.TexturePackBrowserDialog") as browser:
            ModPanel._browse_textures(panel, "pack")
        build.assert_called_once_with(db, panel.manager, "pack")
        browser.assert_called_once_with(
            mod, panel.config, {"target": []}, panel, manager=panel.manager,
        )

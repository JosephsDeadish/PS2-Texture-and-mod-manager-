"""Offscreen checks for setup navigation and background scan feedback."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import (
    QApplication, QFileDialog, QInputDialog, QLabel, QLineEdit, QPushButton, QScrollArea,
    QSpinBox,
)
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest

from src.core.app_info import APP_NAME
from src.models.mod import AppConfig


class SetupProgressUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.names = (
            "src.ui.setup_wizard", "src.ui.library_panel",
            "src.ui.base_panel", "src.ui.widgets",
        )
        cls.original_modules = {name: sys.modules.pop(name, None) for name in cls.names}
        from src.ui.setup_wizard import SetupWizard
        from src.ui.library_panel import LibraryPanel
        cls.SetupWizard = SetupWizard
        cls.LibraryPanel = LibraryPanel

    @classmethod
    def tearDownClass(cls):
        for name, module in cls.original_modules.items():
            sys.modules.pop(name, None)
            if module is not None:
                sys.modules[name] = module

    def test_splash_has_distinct_starting_title_and_splash_window_type(self):
        from PyQt6.QtCore import Qt
        from src.ui.splash import create_splash, destroy_splash

        old_name = self.app.applicationName()
        self.addCleanup(self.app.setApplicationName, old_name)
        self.app.setApplicationName(APP_NAME)
        splash = create_splash()
        self.addCleanup(destroy_splash, splash)
        self.assertTrue(splash.isVisible())
        self.assertTrue(splash.windowTitle().strip())
        self.assertNotEqual(splash.windowTitle(), APP_NAME)
        self.assertIn("starting", splash.windowTitle().lower())
        self.assertEqual(splash.windowType(), Qt.WindowType.SplashScreen)
        splash.set_message("Building interface…", 0.65)
        self.assertNotEqual(splash.windowTitle(), APP_NAME)

    def test_small_wizard_pages_scroll_and_navigation_stays_visible(self):
        wizard = self.SetupWizard(AppConfig())
        self.addCleanup(wizard.close)
        wizard.resize(320, 240)
        wizard.show()
        wizard._go_next()
        wizard._go_next()
        self.app.processEvents()
        self.assertLessEqual(wizard.width(), 320)
        self.assertLessEqual(wizard.height(), 240)
        for index in range(wizard._stack.count()):
            self.assertIsInstance(wizard._stack.widget(index), QScrollArea)
        scroll = wizard._stack.currentWidget()
        self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
        scroll.ensureWidgetVisible(wizard._cheats_chooser)
        self.app.processEvents()
        self.assertGreater(scroll.verticalScrollBar().value(), 0)
        self.assertTrue(wizard._next_btn.isVisible())
        self.assertTrue(wizard._back_btn.isVisible())
        wizard._go_next()
        self.assertEqual(wizard._page_index, 3)

    def test_wizard_initial_size_fits_small_available_screen(self):
        screen = SimpleNamespace(availableGeometry=lambda: SimpleNamespace(
            width=lambda: 320, height=lambda: 240,
        ))
        with patch.object(self.SetupWizard, "screen", return_value=screen):
            wizard = self.SetupWizard(AppConfig())
        self.addCleanup(wizard.close)
        self.assertLessEqual(wizard.width(), 320)
        self.assertLessEqual(wizard.height(), 240)
        self.assertLessEqual(wizard.minimumWidth(), 320)
        self.assertLessEqual(wizard.minimumHeight(), 240)
        wizard.show()
        self.app.processEvents()
        self.assertTrue(wizard._back_btn.isVisible())
        self.assertTrue(wizard._skip_btn.isVisible())
        self.assertTrue(wizard._next_btn.isVisible())

    def test_auto_detect_allows_selecting_or_cancelling_multiple_configurations(self):
        wizard = self.SetupWizard(AppConfig())
        self.addCleanup(wizard.close)
        candidates = ["/first/PCSX2", "/second/PCSX2"]
        with patch("src.core.pcsx2_layout.auto_detect_pcsx2", return_value=candidates[0]), \
             patch("src.core.pcsx2_layout.find_pcsx2_config_dirs", return_value=candidates), \
             patch.object(QInputDialog, "getItem", return_value=(candidates[1], True)) as select:
            wizard._auto_detect()
            self.assertEqual(wizard._pcsx2_chooser.get_path(), candidates[1])
            self.assertEqual(select.call_args.args[3], candidates)

            select.return_value = ("", False)
            wizard._auto_detect()
            self.assertEqual(wizard._pcsx2_chooser.get_path(), candidates[1])

    def test_executable_picker_passes_selected_path_to_detection(self):
        wizard = self.SetupWizard(AppConfig())
        self.addCleanup(wizard.close)
        executable = "/portable/PCSX2/pcsx2-qt"
        with patch.object(QFileDialog, "getOpenFileName", return_value=(executable, "")), \
             patch.object(wizard, "_auto_detect") as detect:
            wizard._browse_pcsx2_executable()

        self.assertEqual(wizard._pcsx2_chooser.get_path(), executable)
        detect.assert_called_once_with()

    def test_selecting_custom_folder_does_not_switch_to_standard_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            custom = root / "custom"
            standard = root / "standard"
            custom.mkdir()
            standard.mkdir()
            (standard / "PCSX2.ini").write_text(
                "[Folders]\nMemoryCards = other-cards\n", encoding="utf-8",
            )
            wizard = self.SetupWizard(AppConfig())
            self.addCleanup(wizard.close)
            wizard.show()
            wizard._go_next()
            self.app.processEvents()
            with patch("src.core.pcsx2_layout._candidate_paths", return_value=[standard]), \
                 patch("src.core.pcsx2_layout._pcsx2_executable_candidates", return_value=[]), \
                 patch.object(QFileDialog, "getExistingDirectory", return_value=str(custom)):
                QTest.mouseClick(wizard._pcsx2_chooser.browse_button, Qt.MouseButton.LeftButton)
                button = next(button for button in wizard.findChildren(QPushButton)
                              if "Auto-detect PCSX2" in button.text())
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            self.assertEqual(wizard._pcsx2_chooser.get_path(), str(custom))
            self.assertEqual(wizard._memcards_chooser.get_path(), str(custom / "memcards"))
            self.assertIn(str(custom / "memcards"), wizard._pcsx2_preview.text())
            self.assertEqual(list(custom.iterdir()), [])

    def test_unreadable_pcsx2_config_uses_persisted_locations_with_offline_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "custom-pcsx2"
            root.mkdir()
            ini = root / "PCSX2.ini"
            ini.write_text(
                "[Folders]\nTextures = ../external/Texture Library\n"
                "MemoryCards = ../detached/Cards\n"
                "[GameList]\nPaths = ../detached/Games\n",
                encoding="utf-8",
            )
            game_settings = root / "gamesettings"
            game_settings.mkdir()
            (game_settings / "SLUS-20062_1234ABCD.ini").write_text(
                "[EmuCore]\nEnableFastBoot = false\n",
                encoding="utf-8",
            )
            wizard = self.SetupWizard(AppConfig(pcsx2_path=str(root)))
            self.addCleanup(wizard.close)
            wizard.show()
            wizard._go_next()
            self.app.processEvents()
            with patch("src.core.pcsx2_layout._candidate_paths", return_value=[]), \
                 patch("src.core.pcsx2_layout._pcsx2_executable_candidates", return_value=[]):
                self._click_auto_detect(wizard)
                self.assertEqual(
                    wizard._tex_chooser.get_path(),
                    str(root.parent / "external/Texture Library"),
                )
                wizard._tex_chooser.set_path("/manual/texture-library")
                ini.unlink()
                self._click_auto_detect(wizard)

            restored_config = AppConfig.from_dict(wizard.config.to_dict())
            self.assertEqual(
                restored_config.pcsx2_discovery_cache,
                wizard.config.pcsx2_discovery_cache,
            )
            cached_settings = next(iter(restored_config.pcsx2_discovery_cache.values()))[
                "game_settings"
            ]
            self.assertEqual(
                cached_settings[0]["settings"],
                {"EmuCore": {}},
            )
            self.assertEqual(wizard._tex_chooser.get_path(), "/manual/texture-library")
            self.assertEqual(
                wizard._memcards_chooser.get_path(),
                str(root.parent / "detached/Cards"),
            )
            self.assertIn("saved PCSX2 locations", wizard._pcsx2_status.text())
            self.assertIn("could not be read", wizard._pcsx2_preview.text())
            self.assertIn("currently unavailable", wizard._pcsx2_preview.text())
            self.assertIn("SLUS-20062 — 1234ABCD", wizard._pcsx2_preview.text())
            self.assertFalse((root.parent / "detached").exists())
            self.assertTrue((game_settings / "SLUS-20062_1234ABCD.ini").is_file())

    def test_unavailable_pcsx2_without_saved_discovery_is_not_misreported_as_cached(self):
        wizard = self.SetupWizard(AppConfig(pcsx2_path="/missing/pcsx2"))
        self.addCleanup(wizard.close)
        wizard.show()
        wizard._go_next()
        self.app.processEvents()
        self._click_auto_detect(wizard)
        self.assertIn("has no saved discovery", wizard._pcsx2_status.text())
        self.assertNotIn("saved PCSX2 locations", wizard._pcsx2_status.text())

    def test_game_directory_only_cache_is_restored_for_unavailable_root(self):
        root = "/missing/pcsx2"
        cache_key = os.path.normcase(os.path.normpath(os.path.abspath(root)))
        wizard = self.SetupWizard(AppConfig(
            pcsx2_path=root,
            pcsx2_discovery_cache={cache_key: {
                "paths": {},
                "game_paths": [{"path": "/detached/games", "recursive": True}],
            }},
        ))
        self.addCleanup(wizard.close)
        wizard._auto_fill_from_path(root)
        self.assertTrue(wizard._pcsx2_using_cached_discovery)
        self.assertEqual(wizard._pcsx2_game_paths, [{
            "path": "/detached/games",
            "recursive": True,
            "available": False,
        }])
        self.assertIn("/detached/games", wizard._pcsx2_preview.text())
        self.assertIn("currently unavailable", wizard._pcsx2_preview.text())

    def test_malformed_discovery_cache_does_not_count_as_saved_locations(self):
        root = "/missing/pcsx2"
        cache_key = os.path.normcase(os.path.normpath(os.path.abspath(root)))
        wizard = self.SetupWizard(AppConfig(
            pcsx2_path=root,
            pcsx2_discovery_cache={cache_key: {
                "paths": {"unknown": "/not-a-pcsx2-path", "textures_path": 4},
                "game_paths": "invalid",
            }},
        ))
        self.addCleanup(wizard.close)
        wizard._auto_fill_from_path(root)
        self.assertFalse(wizard._pcsx2_using_cached_discovery)

    def test_legacy_auto_detect_fallback_keeps_offline_warning(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            root = home / ".config" / "PCSX2"
            root.mkdir(parents=True)
            cache_key = os.path.normcase(os.path.normpath(os.path.abspath(root)))
            wizard = self.SetupWizard(AppConfig(pcsx2_discovery_cache={
                cache_key: {"paths": {"textures_path": "/external/textures"}}
            }))
            self.addCleanup(wizard.close)
            wizard.show()
            wizard._go_next()
            self.app.processEvents()
            with patch("pathlib.Path.home", return_value=home), \
                 patch("src.core.pcsx2_layout.auto_detect_pcsx2",
                       side_effect=RuntimeError("use legacy fallback")):
                self._click_auto_detect(wizard)
            self.assertIn("saved PCSX2 locations", wizard._pcsx2_status.text())
            self.assertNotIn("✅ Found", wizard._pcsx2_status.text())

    @staticmethod
    def _click_auto_detect(wizard):
        button = next(
            button for button in wizard.findChildren(QPushButton)
            if "Auto-detect PCSX2" in button.text()
        )
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)

    def test_pcsx2_path_preview_tracks_manual_corrections(self):
        wizard = self.SetupWizard(AppConfig())
        self.addCleanup(wizard.close)
        detected = {
            "textures_path": "/external/PS2/textures",
            "pnach_path": "/external/PS2/patches",
            "cover_art_path": "/cloud/PCSX2/covers",
            "memcards_path": "/external/PS2/memcards",
            "cheats_path": "/cloud/PCSX2/cheats",
            "partial_textures_path": "/external/PS2/textures",
        }
        with patch("src.ui.setup_wizard.detect_pcsx2_paths", return_value=detected):
            wizard._auto_fill_from_path("/config/PCSX2")

        self.assertIn("/external/PS2/textures", wizard._pcsx2_preview.text())
        self.assertIn("/cloud/PCSX2/cheats", wizard._pcsx2_preview.text())
        wizard._tex_chooser.set_path("/manual/texture-library")
        self.assertIn("/manual/texture-library", wizard._pcsx2_preview.text())

    def test_wizard_previews_discovered_read_only_per_game_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "PCSX2"
            settings = root / "gamesettings"
            settings.mkdir(parents=True)
            (settings / "SLUS-20062_1234ABCD.ini").write_text(
                "[EmuCore]\nEnableFastBoot = false\n",
                encoding="utf-8",
            )
            (root / "inis").mkdir()
            (root / "inis" / "PCSX2.ini").write_text("", encoding="utf-8")
            wizard = self.SetupWizard(AppConfig())
            self.addCleanup(wizard.close)
            with patch("src.core.pcsx2_layout._candidate_paths", return_value=[]), \
                 patch("src.core.pcsx2_layout._pcsx2_executable_candidates", return_value=[]):
                wizard._auto_fill_from_path(str(root))
            self.assertIn("Per-game PCSX2 settings (read-only)", wizard._pcsx2_preview.text())
            self.assertIn("SLUS-20062 — 1234ABCD (EmuCore)", wizard._pcsx2_preview.text())

    def test_game_detail_interprets_matching_pcsx2_settings_read_only(self):
        from src.core.game_library import GameEntry
        from src.ui.library_panel import _GameDetailPane

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "PCSX2"
            settings = root / "gamesettings"
            settings.mkdir(parents=True)
            ini = settings / "SLUS-20062_1234ABCD.ini"
            ini.write_text(
                "[EmuCore]\nEnableFastBoot = false\n",
                encoding="utf-8",
            )
            config_ini = root / "inis" / "PCSX2.ini"
            config_ini.parent.mkdir()
            config_ini.write_text(
                "[EmuCore]\nEnableFastBoot = true\n",
                encoding="utf-8",
            )
            before = {path: path.read_bytes() for path in (ini, config_ini)}

            game = GameEntry(
                path="/games/dark-cloud.iso",
                filename="dark-cloud.iso",
                serial="SLUS-20062",
                title="Dark Cloud",
                detected_crcs=["1234ABCD"],
            )
            pane = _GameDetailPane(
                SimpleNamespace(all=lambda: []),
                AppConfig(pcsx2_path=str(root)),
            )
            self.addCleanup(pane.close)
            with patch("src.core.pcsx2_layout._candidate_paths", return_value=[]), \
                 patch("src.core.pcsx2_layout._pcsx2_executable_candidates", return_value=[]):
                pane.show_game(game)

            text = "\n".join(label.text() for label in pane._scroll.findChildren(QLabel))
            self.assertIn("PCSX2 per-game settings (read-only)", text)
            self.assertIn("CRC matches the local PCSX2 game-list identity", text)
            self.assertIn("enablefastboot = false (shared: true)", text)
            self.assertIn("per-game override", text)
            self.assertIn("fully resolved runtime behavior are not inferred", text)
            self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_game_detail_opens_existing_texture_browser_and_patch_workspace(self):
        from src.core.game_library import GameEntry
        from src.models.mod import ModInfo, ModType
        from src.ui.library_panel import _GameDetailPane

        texture = ModInfo(
            "texture-id", "Texture pack", ModType.TEXTURE_PACK, "/texture",
            game_id="SLUS-20062",
        )
        alternate_texture = ModInfo(
            "alternate-id", "Another texture pack", ModType.TEXTURE_PACK,
            "/alternate", game_id="SLUS-20062",
        )
        patch_mod = ModInfo(
            "patch-id", "Patch", ModType.PNACH, "/patch.pnach",
            game_id="SLUS-20062",
        )
        pane = _GameDetailPane(
            SimpleNamespace(all=lambda: [texture, alternate_texture, patch_mod]), AppConfig(),
        )
        self.addCleanup(pane.close)
        game = GameEntry(
            path="/games/dark-cloud.iso", filename="dark-cloud.iso",
            serial="SLUS-20062", title="Dark Cloud",
            crcs=["1234ABCD"], detected_crcs=["1234ABCD"],
        )
        pane.show_game(game)
        opened_textures, opened_patches = [], []
        pane.browse_game_textures_requested.connect(opened_textures.append)
        pane.manage_game_patches.connect(opened_patches.append)
        buttons = pane._scroll.findChildren(QPushButton)
        texture_button = next(
            button for button in buttons if "Textures & Conflicts" in button.text()
        )
        patch_button = next(
            button for button in buttons if "Cheats" in button.text()
        )
        self.assertTrue(texture_button.isEnabled())
        self.assertTrue(patch_button.isEnabled())

        QTest.mouseClick(texture_button, Qt.MouseButton.LeftButton)
        QTest.mouseClick(patch_button, Qt.MouseButton.LeftButton)
        self.assertEqual(opened_textures, [game])
        self.assertEqual(opened_patches, [game])
        summary = pane._scroll.findChild(QLabel, "game_mod_summary")
        self.assertIn("2 texture pack(s)", summary.text())
        self.assertIn("release compatibility is unverified", pane._scroll.findChild(
            QLabel, "game_association_notice",
        ).text())

        workspace_actions = []
        pane.workspace_requested.connect(
            lambda action, selected: workspace_actions.append((action, selected))
        )
        all_mods_button = next(
            button for button in buttons if button.text() == "📦 All Mods"
        )
        QTest.mouseClick(all_mods_button, Qt.MouseButton.LeftButton)
        self.assertEqual(workspace_actions, [("all_mods", game)])
        memory_button = next(
            button for button in buttons if "Memory Cards" in button.text()
        )
        QTest.mouseClick(memory_button, Qt.MouseButton.LeftButton)
        self.assertEqual(
            workspace_actions[-1],
            ("memory_cards", game),
        )

        pane.show_game(GameEntry(
            path="/games/other.iso", filename="other.iso",
            serial="SLES-50000", title="Other game",
        ))
        other_texture_button = next(
            button for button in pane._scroll.findChildren(QPushButton)
            if "Textures & Conflicts" in button.text()
        )
        self.assertFalse(other_texture_button.isEnabled())

    def test_all_mods_game_action_requests_existing_game_management(self):
        from src.models.mod import ModInfo, ModType
        from src.ui.library_panel import _AllModsPane

        mod = ModInfo(
            id="fixture", name="Fixture patch", path="/fixture.pnach",
            mod_type=ModType.PNACH, game_id="SLUS-20062",
        )
        pane = _AllModsPane(SimpleNamespace(all=lambda: [mod]), AppConfig())
        self.addCleanup(pane.close)
        requests = []
        pane.manage_game_requested.connect(requests.append)
        button = next(
            button for button in pane._rows[0].findChildren(QPushButton)
            if button.accessibleName() == "Manage SLUS-20062 in By Game"
        )
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        self.assertEqual(requests, ["SLUS-20062"])

        game = SimpleNamespace(serial="SLUS-20062")
        panel = SimpleNamespace(
            _switch_to_by_game=MagicMock(),
            _game_filter=MagicMock(),
            _game_search=MagicMock(),
            _game_search_timer=MagicMock(),
            _apply_game_filters=MagicMock(),
            _shown_cards=[SimpleNamespace(game=game)],
            _on_game_clicked=MagicMock(),
            _scroll=MagicMock(),
        )
        self.LibraryPanel._manage_game_from_all_mods(panel, "slus20062")
        panel._switch_to_by_game.assert_called_once_with()
        panel._game_search.setText.assert_called_once_with("SLUS-20062")
        panel._apply_game_filters.assert_called_once_with()
        panel._on_game_clicked.assert_called_once_with(game)
        panel._scroll.ensureWidgetVisible.assert_called_once()

    def test_all_mods_game_filter_can_be_opened_from_game_management(self):
        from src.models.mod import ModInfo, ModType
        from src.ui.library_panel import _AllModsPane

        mods = [
            ModInfo("a", "Pack A", ModType.TEXTURE_PACK, "/a", game_id="SLUS-20062"),
            ModInfo("b", "Pack B", ModType.PNACH, "/b", game_id="SLES-50000"),
        ]
        pane = _AllModsPane(SimpleNamespace(all=lambda: mods), AppConfig())
        self.addCleanup(pane.close)
        self.assertTrue(pane.filter_by_game("slus20062"))
        self.assertEqual(pane._game_combo.currentData(), "SLUS-20062")
        self.assertEqual(
            [row.mod.id for row in pane._rows if not row.isHidden()],
            ["a"],
        )

    def test_all_mods_game_profile_filters_and_type_appropriate_priority_controls(self):
        from src.models.mod import ModInfo, ModType
        from src.ui.library_panel import _AllModsPane

        mods = [
            ModInfo("texture", "Texture", ModType.TEXTURE_PACK, "/texture",
                    game_id="SLUS-20062"),
            ModInfo("patch", "Patch", ModType.PNACH, "/patch",
                    game_id="SLUS-20062"),
            ModInfo("cover", "Cover", ModType.COVER_ART, "/cover",
                    game_id="SLUS-20062"),
            ModInfo("save", "Save", ModType.SAVE_FILE, "/save",
                    game_id="SLUS-20062"),
            ModInfo("other", "Other game", ModType.CHEAT, "/other",
                    game_id="SLES-50000"),
            ModInfo("unknown", "Unassigned", ModType.CHEAT, "/unknown"),
        ]
        with tempfile.TemporaryDirectory() as temporary, patch(
            "src.core.config_manager.PROFILES_FILE", Path(temporary) / "profiles.json",
        ):
            Path(temporary, "profiles.json").write_text(
                '{"active_profile":"Visual","profiles":{"Visual":'
                '{"enabled_mods":["texture","cover"],"load_order":{},"priorities":{}}}}',
                encoding="utf-8",
            )
            pane = _AllModsPane(SimpleNamespace(all=lambda: mods), AppConfig())
            self.addCleanup(pane.close)

            pane._game_combo.setCurrentIndex(
                pane._game_combo.findData("SLUS-20062"),
            )
            pane._profile_combo.setCurrentIndex(
                pane._profile_combo.findData("active"),
            )
            shown = {
                row.mod.id for row in pane._rows if not row.isHidden()
            }
            self.assertEqual(shown, {"texture", "cover"})
            rows = {row.mod.id: row for row in pane._rows}
            self.assertIsInstance(rows["texture"].findChild(QSpinBox), QSpinBox)
            self.assertIsInstance(rows["patch"].findChild(QSpinBox), QSpinBox)
            self.assertIsInstance(rows["cover"].findChild(QSpinBox), QSpinBox)
            self.assertIsNone(rows["save"].findChild(QSpinBox))
            self.assertIsInstance(rows["other"].findChild(QSpinBox), QSpinBox)
            self.assertIn(
                "Linked game",
                rows["texture"].findChild(QLabel, "mod_compatibility").text(),
            )
            self.assertIn(
                "Compatibility unknown",
                rows["unknown"].findChild(QLabel, "mod_compatibility").text(),
            )

    def test_library_uses_shared_discovery_for_pcsx2_game_cache_path(self):
        from src.ui.library_panel import _pcsx2_game_cache_path

        self.assertEqual(_pcsx2_game_cache_path(AppConfig()), "")
        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "PCSX2"
            inis = data_root / "inis"
            inis.mkdir(parents=True)
            (inis / "PCSX2.ini").write_text("[Folders]\n", encoding="utf-8")
            with patch("src.core.pcsx2_layout._candidate_paths", return_value=[]), \
                 patch("src.core.pcsx2_layout._pcsx2_executable_candidates", return_value=[]):
                cache_path = _pcsx2_game_cache_path(AppConfig(pcsx2_path=str(inis)))
            self.assertEqual(cache_path, str(data_root / "cache" / "gamelist.cache"))

    def test_configuration_refresh_keeps_manual_overrides_and_shows_offline_game_paths(self):
        wizard = self.SetupWizard(AppConfig())
        self.addCleanup(wizard.close)
        first = {
            "textures_path": "/external/texture-a",
            "pnach_path": "/external/patches-a",
            "cover_art_path": "/cloud/covers",
            "memcards_path": "/external/cards",
            "cheats_path": "/cloud/cheats",
            "partial_textures_path": "/external/texture-a",
        }
        second = {**first, "textures_path": "/external/texture-b",
                  "cover_art_path": "/cloud/covers-v2",
                  "partial_textures_path": "/external/texture-b"}
        discovery = {
            "config_path": "/config/inis/PCSX2.ini",
            "game_paths": [{
                "path": "/detached-drive/PS2 Games",
                "recursive": True,
                "available": False,
            }],
        }
        with patch("src.core.pcsx2_layout.discover_pcsx2", return_value=discovery), \
             patch("src.ui.setup_wizard.detect_pcsx2_paths", side_effect=[first, second]):
            wizard._auto_fill_from_path("/config")
            wizard._tex_chooser.set_path("/manual/my-textures")
            wizard._auto_fill_from_path("/config")

        self.assertEqual(wizard._tex_chooser.get_path(), "/manual/my-textures")
        self.assertEqual(wizard._covers_chooser.get_path(), "/cloud/covers-v2")
        self.assertEqual(wizard._game_lib_chooser.get_path(), "/detached-drive/PS2 Games")
        self.assertIn("/detached-drive/PS2 Games", wizard._pcsx2_preview.text())
        self.assertIn("currently unavailable", wizard._pcsx2_preview.text())
        self.assertEqual(wizard._pcsx2_config_path, "/config/inis/PCSX2.ini")

    def test_editing_config_root_does_not_replace_manual_resource_paths(self):
        wizard = self.SetupWizard(AppConfig())
        self.addCleanup(wizard.close)
        wizard._tex_chooser.set_path("/manual/texture-library")
        wizard._pcsx2_chooser.set_path("/another/config/root")
        self.assertEqual(wizard._tex_chooser.get_path(), "/manual/texture-library")

    def test_wizard_scan_replaces_preview_and_ignores_stale_completion(self):
        wizard = self.SetupWizard(AppConfig())
        self.addCleanup(wizard.close)
        with patch("threading.Thread") as thread:
            wizard._game_lib_chooser.set_path("/first")
            first = wizard._game_lib_scan_active
            wizard._show_game_lib_scan_result(
                [SimpleNamespace(serial="SLUS-00001", display_name="Old game")], "",
            )
            wizard._game_lib_chooser.set_path("/second")
            self.assertEqual(wizard._game_lib_list_layout.count(), 1)
            self.assertIn("Waiting", wizard._game_lib_count_lbl.text())
            wizard._on_game_lib_scan_finished(*first, [], "")
            self.assertEqual(thread.call_count, 2)
            self.assertIn("Scanning", wizard._game_lib_count_lbl.text())
            second = wizard._game_lib_scan_active
            wizard._on_game_lib_scan_finished(
                *second, [SimpleNamespace(serial="", display_name="New game")], "",
            )
            self.assertIn("1 disc", wizard._game_lib_count_lbl.text())
            self.assertIn("New game", wizard._game_lib_list_layout.itemAt(0).widget().text())
            self.assertTrue(wizard._game_lib_scan_btn.isEnabled())

    def test_settings_explains_existing_content_and_memory_card_protection(self):
        from src.ui.settings_panel import SettingsPanel

        panel = SettingsPanel(AppConfig())
        self.addCleanup(panel.close)
        note = panel.findChild(QLabel, "deployment_guidance")
        self.assertIsNotNone(note)
        self.assertTrue(note.wordWrap())
        self.assertIn("imported mods", note.text())
        self.assertIn("Existing content detected in PCSX2 stays in place", note.text())
        self.assertIn("not copied or automatically removed", note.text())
        self.assertIn("do not change live memory cards", note.text())

    def test_path_chooser_has_associated_and_named_accessible_controls(self):
        from src.ui.widgets import PathChooser

        chooser = PathChooser("PCSX2 Config Dir:", "Select PCSX2 folder")
        self.addCleanup(chooser.close)
        edit = chooser.findChild(QLineEdit)
        label = chooser.findChild(QLabel)
        self.assertIs(label.buddy(), edit)
        self.assertEqual(edit.accessibleName(), "PCSX2 Config Dir")
        self.assertEqual(edit.accessibleDescription(), "Select PCSX2 folder")
        self.assertEqual(chooser.browse_button.accessibleName(), "Browse for PCSX2 Config Dir")
        self.assertEqual(chooser.browse_button.toolTip(), "Browse for PCSX2 Config Dir")

    def test_path_chooser_reports_browsed_paths_separately(self):
        from src.ui.widgets import PathChooser

        chooser = PathChooser("PCSX2 Config Dir:")
        self.addCleanup(chooser.close)
        browsed = []
        chooser.path_browsed.connect(browsed.append)
        with patch("src.ui.widgets.QFileDialog.getExistingDirectory", return_value="/pcsx2"):
            chooser._browse()
        self.assertEqual(browsed, ["/pcsx2"])

    def test_library_progress_tracks_both_scans_and_errors(self):
        db = MagicMock()
        db.all.return_value = []
        with patch("threading.Thread"), patch("src.ui.library_panel.save_config"):
            panel = self.LibraryPanel(db, AppConfig(game_library_path="/games"))
            self.addCleanup(panel.close)
            panel.show()
            self.app.processEvents()
            self.assertTrue(panel._scan_progress.isVisible())
            self.assertEqual((panel._scan_progress.minimum(), panel._scan_progress.maximum()), (0, 0))
            self.assertIn("Scanning disc images", panel._scan_status.text())
            self.assertIn("Discovering installed content", panel._scan_status.text())
            panel._sync_installed_content()
            self.assertIn("queued", panel._scan_status.text())

            panel._scan_active = None
            panel._scan_pending = None
            panel._library_scan_error = "permission denied"
            panel._update_scan_status()
            self.assertIn("permission denied", panel._scan_status.text())
            self.assertTrue(panel._scan_progress.isVisible())
            panel._installed_active = None
            panel._installed_pending = None
            panel._installed_error = "unavailable"
            panel._update_scan_status()
            self.assertFalse(panel._scan_progress.isVisible())
            self.assertIn("unavailable", panel._scan_status.text())
            self.assertIn("retry", panel._scan_status.text())

            panel._library_scan_error = ""
            panel._installed_error = ""
            panel._scan_active = (1, "/old")
            panel._scan_requested_path = None
            panel._update_scan_status()
            self.assertFalse(panel._scan_progress.isVisible())
            self.assertFalse(panel._scan_status.isVisible())

"""Compatibility-preserving modern PCSX2 folder defaults."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.core.pcsx2_layout import (
    PCSX2_HIERARCHY, create_pcsx2_directories, discover_pcsx2,
    find_pcsx2_config_dirs, interpret_pcsx2_game_settings,
    interpret_pcsx2_memory_card_assignments,
    match_pcsx2_game_settings,
)


class Pcsx2LayoutDefaultsTests(unittest.TestCase):
    def test_game_settings_match_only_with_explicit_identity_confidence(self):
        game = SimpleNamespace(
            serial="SLUS-20062",
            detected_crcs=["1234abcd"],
            crcs=["AABBCCDD"],
        )
        entries = [
            {"serial": "SLUS-20062", "crc": "AABBCCDD", "settings": {"GS": {}}},
            {"serial": "slus_20062", "crc": "1234ABCD", "settings": {"GS": {}}},
            {"serial": "SLUS-20062", "crc": "87654321", "settings": {"GS": {}}},
            {"serial": "", "crc": "1234ABCD", "settings": {"GS": {}}},
            {"serial": "SLES-50000", "crc": "1234ABCD", "settings": {"GS": {}}},
            {"serial": "SLUS-20062", "crc": "bad-crc", "settings": {"GS": {}}},
        ]

        matches = match_pcsx2_game_settings(game, entries)

        self.assertEqual(len(matches), 2)
        self.assertEqual(
            [entry["match_confidence"] for entry in matches],
            ["detected_crc", "detected_crc"],
        )
        self.assertEqual(entries[1]["serial"], "slus_20062")

        game.detected_crcs = []
        matches = match_pcsx2_game_settings(game, entries)
        self.assertEqual(
            [entry["match_confidence"] for entry in matches],
            ["known_crc", "serial_only", "serial_only"],
        )

    def test_game_settings_interpret_overrides_without_claiming_runtime_defaults(self):
        game = SimpleNamespace(
            serial="SLUS-20062",
            detected_crcs=["1234ABCD"],
            crcs=[],
        )
        discovery = {
            "settings": {"EmuCORE": {
                "enablefastboot": "true",
                "renderer": "1",
            }},
            "game_settings": [{
                "serial": "SLUS-20062",
                "crc": "1234ABCD",
                "settings": {"EmuCore": {
                    "enablefastboot": "false",
                    "renderer": "1",
                    "vsync": "true",
                }},
            }],
        }

        result = interpret_pcsx2_game_settings(game, discovery)

        interpreted = result[0]["interpretation"]["EmuCore"]
        self.assertEqual(interpreted["enablefastboot"], {
            "value": "false",
            "shared_value": "true",
            "relation": "overrides_shared",
        })
        self.assertEqual(interpreted["renderer"]["relation"], "matches_shared")
        self.assertEqual(interpreted["vsync"]["relation"], "game_specific")
        self.assertNotIn("effective", result[0])

    def test_interprets_shared_and_detected_crc_per_game_card_assignments_read_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "PCSX2"
            ini = root / "inis" / "PCSX2.ini"
            ini.parent.mkdir(parents=True)
            ini.write_text(
                "[Folders]\nMemoryCards = ../custom-cards\n"
                "[MemoryCards]\n"
                "Slot1_Filename = shared.ps2\n"
                "Slot2_Filename = \n",
                encoding="utf-8",
            )
            game_settings = root / "gamesettings"
            game_settings.mkdir()
            game_ini = game_settings / "SLUS-20062_AABBCCDD.ini"
            game_ini.write_text(
                "[MemoryCards]\n"
                "Slot1_Filename = per-game.ps2\n"
                "Slot2_Filename = /external/second-slot.ps2\n",
                encoding="utf-8",
            )
            game = SimpleNamespace(
                serial="SLUS-20062", detected_crcs=["AABBCCDD"], crcs=[],
            )
            discovery = discover_pcsx2(str(root))

            assignments = interpret_pcsx2_memory_card_assignments(game, discovery)

            self.assertEqual(
                [(item["scope"], item["slot"], item["filename"]) for item in assignments],
                [
                    ("shared", 1, "shared.ps2"),
                    ("per_game", 1, "per-game.ps2"),
                    ("per_game", 2, "/external/second-slot.ps2"),
                ],
            )
            self.assertEqual(
                assignments[0]["path"],
                str(Path(discovery["paths"]["memcards_path"]) / "shared.ps2"),
            )
            self.assertEqual(
                assignments[1]["path"],
                str(Path(discovery["paths"]["memcards_path"]) / "per-game.ps2"),
            )
            self.assertEqual(assignments[1]["match_confidence"], "detected_crc")
            self.assertEqual(assignments[2]["path"], "/external/second-slot.ps2")
            self.assertEqual(ini.read_text(encoding="utf-8").splitlines()[0], "[Folders]")
            self.assertEqual(game_ini.read_text(encoding="utf-8").splitlines()[0], "[MemoryCards]")

    def test_ambiguous_or_missing_game_config_is_not_reported_as_confirmed(self):
        game = SimpleNamespace(
            serial="SLUS-20062", detected_crcs=[],
            crcs=["AABBCCDD", "11223344"],
        )
        discovery = {
            "paths": {"memcards_path": "/cards"},
            "settings": {"MemoryCards": {"Slot1_Filename": "shared.ps2"}},
            "game_settings": [
                {
                    "serial": "SLUS-20062", "crc": crc,
                    "path": f"/gamesettings/{crc}.ini",
                    "settings": {"MemoryCards": {"Slot1_Filename": f"{crc}.ps2"}},
                }
                for crc in ("AABBCCDD", "11223344")
            ],
        }

        assignments = interpret_pcsx2_memory_card_assignments(game, discovery)
        game_specific = [item for item in assignments if item["scope"] == "per_game"]
        self.assertEqual(len(game_specific), 2)
        self.assertTrue(all(item["ambiguous"] for item in game_specific))
        self.assertTrue(all(item["match_confidence"] == "known_crc" for item in game_specific))

        no_match = interpret_pcsx2_memory_card_assignments(
            SimpleNamespace(serial="", detected_crcs=[], crcs=[]),
            {**discovery, "game_settings": discovery["game_settings"]},
        )
        self.assertEqual(
            [item["scope"] for item in no_match],
            ["shared"],
        )

    def test_interprets_enabled_empty_and_multitap_assignments(self):
        discovery = {
            "paths": {"memcards_path": "/pcsx2/memcards"},
            "settings": {
                "MemoryCards": {
                    "Slot1_Enable": "false",
                    "Multitap1_Slot2_Filename": "../shared/extra.ps2",
                    "Multitap1_Slot2_Enable": "true",
                },
                "Pad": {"MultitapPort1": "true"},
            },
            "game_settings": [],
        }
        assignments = interpret_pcsx2_memory_card_assignments(
            SimpleNamespace(serial="", detected_crcs=[], crcs=[]), discovery,
        )
        self.assertEqual(
            [item["slot"] for item in assignments], [1, 4, "multitap1"]
        )
        self.assertFalse(assignments[0]["enabled"])
        self.assertEqual(assignments[0]["path"], "")
        self.assertEqual(assignments[1]["slot_label"], "Port 1 multitap Slot 2")
        self.assertTrue(assignments[1]["enabled"])
        self.assertTrue(assignments[1]["multitap_enabled"])
        self.assertEqual(assignments[1]["path"], "/pcsx2/shared/extra.ps2")
        self.assertTrue(assignments[2]["is_multitap_control"])
        self.assertTrue(assignments[2]["multitap_enabled"])

    def test_game_cache_compatibility_api_uses_shared_inis_root_resolution(self):
        from src.core.game_library import pcsx2_game_cache_path

        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "PCSX2"
            inis = data_root / "inis"
            inis.mkdir(parents=True)
            (inis / "PCSX2.ini").write_text("[Folders]\n", encoding="utf-8")
            with patch("src.core.pcsx2_layout._candidate_paths", return_value=[]), \
                 patch("src.core.pcsx2_layout._pcsx2_executable_candidates", return_value=[]):
                result = pcsx2_game_cache_path(str(inis))
            self.assertEqual(result, str(data_root / "cache" / "gamelist.cache"))

    def test_discovers_multiple_existing_config_roots_without_creating_missing_ones(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "first"
            second = root / "second"
            missing = root / "missing"
            first.mkdir()
            second.mkdir()
            with patch("src.core.pcsx2_layout._candidate_paths",
                       return_value=[first, first, missing, second]):
                self.assertEqual(find_pcsx2_config_dirs(), [str(first), str(second)])
            self.assertFalse(missing.exists())
            self.assertEqual(list(first.iterdir()), [])
            self.assertEqual(list(second.iterdir()), [])

    def test_reads_custom_folder_paths_from_pcsx2_ini_without_creating_them(self):
        from src.core.pcsx2_layout import detect_pcsx2_subfolders

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data_root = root / "config"
            ini = data_root / "inis" / "PCSX2.ini"
            ini.parent.mkdir(parents=True)
            patches = root / "external" / "pcsx2-patches"
            ini.write_text(
                "[Folders]\n"
                "Textures = ../external/Texture Library\n"
                f"Patches = {patches}\n"
                "Cheats = ../external/cheats\n"
                "MemoryCards = ../external/Memory Cards\n"
                "Covers = ../OneDrive/Documents/PCSX2/covers\n",
                encoding="utf-8",
            )

            paths = detect_pcsx2_subfolders(str(data_root))

            self.assertEqual(paths["textures_path"], str(root / "external/Texture Library"))
            self.assertEqual(paths["partial_textures_path"], paths["textures_path"])
            self.assertEqual(paths["pnach_path"], str(patches))
            self.assertEqual(paths["cheats_path"], str(root / "external/cheats"))
            self.assertEqual(paths["memcards_path"], str(root / "external/Memory Cards"))
            self.assertEqual(
                paths["cover_art_path"],
                str(root / "OneDrive/Documents/PCSX2/covers"),
            )
            self.assertFalse((root / "external").exists())

    def test_reads_pcsx2_ini_when_config_root_is_the_inis_directory(self):
        from src.core.pcsx2_layout import detect_pcsx2_subfolders

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            inis = root / "inis"
            inis.mkdir()
            (inis / "PCSX2.ini").write_text(
                "[Folders]\nMemoryCards = cards\n",
                encoding="utf-8",
            )

            paths = detect_pcsx2_subfolders(str(inis))

            self.assertEqual(paths["memcards_path"], str(root / "cards"))
            self.assertEqual(paths["textures_path"], str(root / "textures"))
            self.assertFalse((root / "textures").exists())

    def test_explicit_config_folder_remains_selected_without_an_ini(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected = root / "custom"
            selected.mkdir()
            standard = root / "standard"
            standard.mkdir()
            (standard / "PCSX2.ini").write_text(
                "[Folders]\nMemoryCards = other-cards\n", encoding="utf-8",
            )
            with patch("src.core.pcsx2_layout._candidate_paths", return_value=[standard]), \
                 patch("src.core.pcsx2_layout._pcsx2_executable_candidates", return_value=[]):
                result = discover_pcsx2(str(selected))
                offline = discover_pcsx2(str(root / "offline"))

            self.assertEqual(result["root"], str(selected))
            self.assertEqual(result["paths"]["memcards_path"], str(selected / "memcards"))
            self.assertEqual(result["config_roots"], [str(selected), str(standard)])
            self.assertEqual(offline["root"], str(root / "offline"))
            self.assertEqual(offline["paths"]["memcards_path"], str(root / "offline/memcards"))
            self.assertFalse((root / "offline").exists())
            self.assertEqual(list(selected.iterdir()), [])

    def test_selected_nonportable_executable_uses_standard_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            executable = root / "install" / "pcsx2-qt"
            executable.parent.mkdir()
            executable.write_bytes(b"fixture")
            standard = root / "config"
            standard.mkdir()
            with patch("src.core.pcsx2_layout._candidate_paths", return_value=[standard]), \
                 patch("src.core.pcsx2_layout._pcsx2_executable_candidates", return_value=[]):
                result = discover_pcsx2(str(executable))
                folder_result = discover_pcsx2(str(executable.parent))
            self.assertEqual(result["root"], str(standard))
            self.assertEqual(result["executables"][0], str(executable))
            self.assertEqual(folder_result["root"], str(standard))

    def test_portable_executable_discovers_configured_external_resource_paths_read_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            install = root / "portable-pcsx2"
            executable = install / "pcsx2-qt"
            executable.parent.mkdir()
            executable.write_bytes(b"fixture")
            (install / "portable.ini").write_text("", encoding="utf-8")
            ini = install / "inis" / "PCSX2.ini"
            ini.parent.mkdir()
            ini.write_text(
                "[Folders]\n"
                "Textures = ../external/Texture Library\n"
                "MemoryCards = ../external/Cards\n"
                "Patches = ../cloud/PCSX2/patches\n"
                "Covers = ../cloud/PCSX2/covers\n"
                "Savestates = ../external/states\n"
                "Snapshots = ../external/snaps\n"
                "GameSettings = ../external/game-settings\n"
                "[GameList]\n"
                f"Paths = {root / 'external' / 'games'}\n"
                f"RecursivePaths = {root / 'missing' / 'library'}\n",
                encoding="utf-8",
            )
            before = ini.read_bytes()

            with patch("src.core.pcsx2_layout._candidate_paths", return_value=[]):
                result = discover_pcsx2(str(executable))

            self.assertEqual(result["root"], str(install))
            self.assertEqual(result["config_path"], str(ini))
            self.assertTrue(result["config_available"])
            paths = result["paths"]
            self.assertEqual(paths["textures_path"], str(root / "external/Texture Library"))
            self.assertEqual(paths["memcards_path"], str(root / "external/Cards"))
            self.assertEqual(paths["pnach_path"], str(root / "cloud/PCSX2/patches"))
            self.assertEqual(paths["cover_art_path"], str(root / "cloud/PCSX2/covers"))
            self.assertEqual(paths["savestates_path"], str(root / "external/states"))
            self.assertEqual(paths["snapshots_path"], str(root / "external/snaps"))
            self.assertEqual(paths["gamesettings_path"], str(root / "external/game-settings"))
            self.assertEqual(result["game_paths"], [
                {
                    "path": str(root / "external/games"),
                    "recursive": False,
                    "available": False,
                },
                {
                    "path": str(root / "missing/library"),
                    "recursive": True,
                    "available": False,
                },
            ])
            self.assertTrue(result["executables"][0].endswith("pcsx2-qt"))
            self.assertEqual(ini.read_bytes(), before)
            self.assertFalse((root / "external").exists())

    def test_malformed_pcsx2_ini_falls_back_to_read_only_folder_inference(self):
        from src.core.pcsx2_layout import detect_pcsx2_subfolders

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "inis").mkdir()
            (root / "inis" / "PCSX2.ini").write_text(
                "this is not a valid INI section\n",
                encoding="utf-8",
            )
            (root / "Textures").mkdir()

            paths = detect_pcsx2_subfolders(str(root))

            self.assertEqual(paths["textures_path"], str(root / "Textures"))
            self.assertEqual(paths["pnach_path"], str(root / "cheats"))
            self.assertEqual(paths["cheats_path"], paths["pnach_path"])
            self.assertEqual(list((root / "inis").iterdir()), [root / "inis" / "PCSX2.ini"])

    def test_discovers_serial_crc_and_crc_only_game_settings_read_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "PCSX2"
            settings_dir = root / "game-settings"
            settings_dir.mkdir(parents=True)
            ini = root / "inis" / "PCSX2.ini"
            ini.parent.mkdir()
            ini.write_text(
                "[Folders]\nGameSettings = game-settings\n",
                encoding="utf-8",
            )
            serial_ini = settings_dir / "SLUS-20062_1234ABCD.ini"
            crc_only_ini = settings_dir / "ABCDEF01.ini"
            ignored_ini = settings_dir / "not-a-game.ini"
            serial_ini.write_text(
                "[EmuCore]\nEnableFastBoot = false\n[GS]\nRenderer = 12\n",
                encoding="utf-8",
            )
            crc_only_ini.write_text(
                "[EmuCore]\nEnableFastBoot = true\n",
                encoding="utf-8",
            )
            ignored_ini.write_text("[Game]\nValue = ignored\n", encoding="utf-8")
            before = {
                path: path.read_bytes()
                for path in (ini, serial_ini, crc_only_ini, ignored_ini)
            }

            with patch("src.core.pcsx2_layout._candidate_paths", return_value=[]), \
                 patch("src.core.pcsx2_layout._pcsx2_executable_candidates", return_value=[]):
                result = discover_pcsx2(str(root))

            self.assertEqual(result["paths"]["gamesettings_path"], str(settings_dir))
            self.assertEqual(
                [(entry["serial"], entry["crc"]) for entry in result["game_settings"]],
                [("", "ABCDEF01"), ("SLUS-20062", "1234ABCD")],
            )
            self.assertEqual(
                result["game_settings"][1]["settings"]["EmuCore"]["enablefastboot"],
                "false",
            )
            self.assertEqual(
                result["game_settings"][1]["settings"]["GS"]["renderer"], "12",
            )
            self.assertFalse(result["game_settings_truncated"])
            self.assertEqual(
                {path: path.read_bytes() for path in before},
                before,
            )

    def test_scaffolds_modern_defaults_without_replacing_legacy_data_or_ini(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy = root / "savestates"
            legacy.mkdir()
            state = legacy / "existing.p2s"
            state.write_bytes(b"existing state")
            ini = root / "inis" / "PCSX2.ini"
            ini.parent.mkdir()
            contents = "[Folders]\nSavestates=/custom/states\n"
            ini.write_text(contents, encoding="utf-8")

            create_pcsx2_directories(str(root))

            for name in ("sstates", "snaps", "gamesettings"):
                self.assertIn(name, PCSX2_HIERARCHY)
                self.assertTrue((root / name).is_dir())
            self.assertEqual(state.read_bytes(), b"existing state")
            self.assertEqual(ini.read_text(encoding="utf-8"), contents)
            self.assertEqual(create_pcsx2_directories(str(root)), [])

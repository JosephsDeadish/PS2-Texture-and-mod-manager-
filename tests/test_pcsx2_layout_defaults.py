"""Compatibility-preserving modern PCSX2 folder defaults."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.pcsx2_layout import (
    PCSX2_HIERARCHY, create_pcsx2_directories, find_pcsx2_config_dirs,
)


class Pcsx2LayoutDefaultsTests(unittest.TestCase):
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

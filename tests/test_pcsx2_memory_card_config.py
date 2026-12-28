"""Safe PCSX2 card-assignment edits preserve the rest of each INI."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.core.pcsx2_layout import discover_pcsx2
from src.core.pcsx2_memory_card_config import (
    PCSX2CardConfigError,
    apply_pcsx2_card_config_edit,
    preview_pcsx2_card_config_edit,
)


class PCSX2CardConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "PCSX2"
        self.ini = self.root / "inis" / "PCSX2.ini"
        self.ini.parent.mkdir(parents=True)
        self.original = (
            b"; preserve this comment\r\n"
            b"[Folders]\r\nMemoryCards = ../cards\r\n"
            b"[MemoryCards]\r\nSlot1_Filename = shared.ps2\r\nSlot1_Enable = true\r\n"
            b"[Pad]\r\nMultitapPort1 = false\r\n"
            b"[Unrelated]\r\nKeep = exact\r\n"
        )
        self.ini.write_bytes(self.original)
        self.discovery = discover_pcsx2(str(self.root))

    def test_shared_edit_backups_exact_original_and_preserves_unrelated_ini(self):
        preview = preview_pcsx2_card_config_edit(self.discovery, {
            "MemoryCards": {
                "Slot1_Filename": "custom/card.ps2",
                "Slot2_Enable": True,
                "Multitap1_Slot1_Filename": "multitap.ps2",
            },
            "Pad": {"MultitapPort2": True},
        })
        self.assertIn(("MemoryCards", "Slot2_Enable", "true"), preview.changes)
        with self.assertRaises(PCSX2CardConfigError):
            apply_pcsx2_card_config_edit(preview)
        backup = Path(apply_pcsx2_card_config_edit(preview, confirm=True))
        self.assertEqual(backup.read_bytes(), self.original)
        updated = self.ini.read_bytes()
        self.assertIn(b"; preserve this comment\r\n", updated)
        self.assertIn(b"[Folders]\r\nMemoryCards = ../cards\r\n", updated)
        self.assertIn(b"Slot1_Filename = custom/card.ps2\r\n", updated)
        self.assertIn(b"Multitap1_Slot1_Filename = multitap.ps2\r\n", updated)
        self.assertIn(b"MultitapPort2 = true\r\n", updated)
        self.assertIn(b"[Unrelated]\r\nKeep = exact\r\n", updated)
        self.assertEqual(self.discovery["settings"]["MemoryCards"]["slot1_filename"], "shared.ps2")

    def test_per_game_requires_one_detected_crc_match_and_edits_only_that_file(self):
        game_dir = self.root / "gamesettings"
        game_dir.mkdir()
        game_ini = game_dir / "SLUS-20062_AABBCCDD.ini"
        game_ini.write_text("[MemoryCards]\nSlot1_Filename = release.ps2\n", encoding="utf-8")
        game = SimpleNamespace(serial="SLUS-20062", detected_crcs=["AABBCCDD"], crcs=[])
        discovery = discover_pcsx2(str(self.root))
        preview = preview_pcsx2_card_config_edit(
            discovery, {"MemoryCards": {"Slot2_Filename": "second.ps2"}},
            scope="per_game", game=game,
        )
        self.assertEqual(preview.confidence, "detected_crc")
        self.assertEqual(preview.config_path, str(game_ini))
        backup = apply_pcsx2_card_config_edit(preview, confirm=True)
        self.assertEqual(Path(backup).read_text(encoding="utf-8"),
                         "[MemoryCards]\nSlot1_Filename = release.ps2\n")
        self.assertIn("Slot1_Filename = release.ps2", game_ini.read_text())
        self.assertNotIn("Slot2_Filename", self.ini.read_text())

    def test_ambiguous_matches_and_weak_identity_are_refused(self):
        game_dir = self.root / "gamesettings"
        game_dir.mkdir()
        for crc in ("AABBCCDD", "11223344"):
            (game_dir / f"SLUS-20062_{crc}.ini").write_text("[MemoryCards]\n")
        game = SimpleNamespace(
            serial="SLUS-20062", detected_crcs=[], crcs=["AABBCCDD", "11223344"],
        )
        with self.assertRaisesRegex(PCSX2CardConfigError, "detected game CRC"):
            preview_pcsx2_card_config_edit(
                discover_pcsx2(str(self.root)),
                {"MemoryCards": {"Slot1_Filename": "one.ps2"}},
                scope="per_game", game=game,
            )
        with self.assertRaisesRegex(PCSX2CardConfigError, "detected game CRC"):
            preview_pcsx2_card_config_edit(
                self.discovery, {"MemoryCards": {"Slot1_Filename": "one.ps2"}},
                scope="per_game",
                game=SimpleNamespace(serial="SLUS-20062", detected_crcs=[], crcs=[]),
            )

    def test_stale_preview_duplicate_setting_and_unsupported_key_fail_closed(self):
        changes = {"MemoryCards": {"Slot1_Filename": "new.ps2"}}
        preview = preview_pcsx2_card_config_edit(self.discovery, changes)
        self.ini.write_bytes(self.original + b"; external change\n")
        with self.assertRaisesRegex(PCSX2CardConfigError, "changed after preview"):
            apply_pcsx2_card_config_edit(preview, confirm=True)
        self.assertFalse(list(self.ini.parent.glob("*.ps2mm-backup-*")))
        duplicate = self.root / "duplicate"
        duplicate.mkdir()
        path = duplicate / "PCSX2.ini"
        path.write_text("[MemoryCards]\nSlot1_Enable=true\nSlot1_Enable=false\n")
        with self.assertRaisesRegex(PCSX2CardConfigError, "duplicate"):
            preview_pcsx2_card_config_edit(
                {**self.discovery, "config_path": str(path)},
                {"MemoryCards": {"Slot1_Enable": True}},
            )
        with self.assertRaisesRegex(PCSX2CardConfigError, "Unsupported"):
            preview_pcsx2_card_config_edit(
                self.discovery, {"MemoryCards": {"DeleteCard": True}},
            )

    def test_linked_configuration_refused(self):
        link = self.root / "linked.ini"
        link.symlink_to(self.ini)
        with self.assertRaises(PCSX2CardConfigError):
            preview_pcsx2_card_config_edit(
                {**self.discovery, "config_path": str(link)},
                {"MemoryCards": {"Slot1_Enable": False}},
            )

    def test_backup_names_are_collision_safe_and_each_is_a_verified_recovery_point(self):
        with patch(
            "src.core.pcsx2_memory_card_config.time.strftime",
            return_value="20261228-000000",
        ):
            first = preview_pcsx2_card_config_edit(
                self.discovery, {"MemoryCards": {"Slot2_Filename": "first.ps2"}},
            )
            first_backup = Path(apply_pcsx2_card_config_edit(first, confirm=True))
            state_after_first = self.ini.read_bytes()
            second = preview_pcsx2_card_config_edit(
                discover_pcsx2(str(self.root)),
                {"MemoryCards": {"Slot1_Enable": False}},
            )
            second_backup = Path(apply_pcsx2_card_config_edit(second, confirm=True))
        self.assertNotEqual(first_backup, second_backup)
        self.assertEqual(first_backup.read_bytes(), self.original)
        self.assertEqual(second_backup.read_bytes(), state_after_first)


if __name__ == "__main__":
    unittest.main()

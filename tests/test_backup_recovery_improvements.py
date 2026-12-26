"""Focused tests for safer memory-card backup and restore workflows."""

import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch


class TestBackupRecoveryImprovements(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_backup_listing_does_not_verify_full_archive_payloads(self):
        from src.core.backup_manager import list_backups

        backup_dir = Path(self.tmpdir) / "backups"
        backup_dir.mkdir()
        archive_path = backup_dir / "backup_large.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("textures/pack.bin", b"archive contents")

        with patch("src.core.config_manager.get_exe_dir", return_value=self.tmpdir), \
             patch(
                 "zipfile.ZipFile.testzip",
                 side_effect=AssertionError("automatic listing must not scan payloads"),
             ):
            entries = list_backups(object())

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].file_count, 1)
        self.assertFalse(entries[0].inspection_error)

    def test_import_rejects_replacement_that_would_be_truncated_at_card_end(self):
        from src.core.memory_card import (
            MC_CARD_SIZE,
            MemoryCardError,
            create_memcard,
            import_raw_save,
        )

        card = Path(self.tmpdir) / "card.ps2"
        create_memcard(str(card), size_mb=1)
        save_name = b"END-OF-CARD-SAVE"
        with card.open("r+b") as output:
            output.seek(MC_CARD_SIZE - 256)
            output.write(save_name)
        original_card = card.read_bytes()

        source = Path(self.tmpdir) / "save.bin"
        source.write_bytes(save_name + b"\x00" * 1024)

        with self.assertRaisesRegex(MemoryCardError, "Not enough space"):
            import_raw_save(str(source), str(card), save_name.decode("ascii"))

        self.assertEqual(card.read_bytes(), original_card)


if __name__ == "__main__":
    unittest.main()

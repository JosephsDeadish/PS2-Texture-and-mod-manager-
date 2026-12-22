"""Regression tests for installed PNACH duplicate-CRC merging."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.conflict_resolver import auto_fix_conflict, resolve_pnach_conflicts


class TestPnachConflictMerge(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.cheats = root / "cheats"
        self.widescreen = root / "cheats_ws"
        self.cheats.mkdir()
        self.widescreen.mkdir()
        self.keep = self.cheats / "ABCDEF12.pnach"
        self.source = self.widescreen / "ABCDEF12.pnach"

    def conflict(self):
        conflicts = resolve_pnach_conflicts(str(self.cheats), str(self.widescreen))
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].conflict_type, "pnach_duplicate_crc")
        return conflicts[0]

    def test_merge_preserves_all_source_bytes_and_repeated_lines_in_order(self):
        keep = b"// heading\r\npatch=1,EE,00100000,word,11111111"
        source = (
            b"// heading\r\npatch=1,EE,00200000,extended,22222222\r\n"
            b"patch=1,EE,00200000,extended,22222222\r\n"
            b"unrecognized=\xff\r\n"
        )
        self.keep.write_bytes(keep)
        self.source.write_bytes(source)

        ok, message = auto_fix_conflict(self.conflict())

        self.assertTrue(ok, message)
        self.assertEqual(self.keep.read_bytes(), keep + b"\n" + source)
        self.assertFalse(self.source.exists())

    def test_write_failure_leaves_both_files_unchanged(self):
        keep = b"patch=1,EE,00100000,word,11111111\n"
        source = b"patch=1,EE,00200000,word,22222222\n"
        self.keep.write_bytes(keep)
        self.source.write_bytes(source)
        conflict = self.conflict()

        with patch("src.core.conflict_resolver.os.replace", side_effect=OSError("disk full")):
            ok, _ = auto_fix_conflict(conflict)

        self.assertFalse(ok)
        self.assertEqual(self.keep.read_bytes(), keep)
        self.assertEqual(self.source.read_bytes(), source)
        self.assertEqual(list(self.cheats.iterdir()), [self.keep])

    def test_delete_failure_rolls_back_so_retry_does_not_duplicate_source(self):
        keep = b"patch=1,EE,00100000,word,11111111\n"
        source = b"patch=1,EE,00200000,word,22222222\n"
        self.keep.write_bytes(keep)
        self.source.write_bytes(source)
        conflict = self.conflict()

        with patch.object(Path, "unlink", side_effect=OSError("permission denied")):
            ok, message = auto_fix_conflict(conflict)

        self.assertFalse(ok)
        self.assertIn("rolled back", message)
        self.assertEqual(self.keep.read_bytes(), keep)
        self.assertEqual(self.source.read_bytes(), source)
        ok, message = auto_fix_conflict(conflict)
        self.assertTrue(ok, message)
        self.assertEqual(self.keep.read_bytes(), keep + source)


if __name__ == "__main__":
    unittest.main()

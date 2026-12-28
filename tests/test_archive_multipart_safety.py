"""Regression tests for preserving installed files on multipart import failure."""

import tempfile
import unittest
import zipfile
from pathlib import Path

from unittest.mock import patch

from src.core.archive import (
    ArchiveError, check_multipart_completeness, extract_archive,
    find_multipart_parts, is_multipart_archive,
)


class MultipartArchiveSafetyTests(unittest.TestCase):
    def test_multipart_rar_detects_missing_volume_before_backend(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "Pack.part01.rar"
            second = root / "Pack.part02.rar"
            second.write_bytes(b"part two")
            self.assertTrue(is_multipart_archive(str(first)))
            self.assertFalse(check_multipart_completeness(str(second))[0])
            with patch("src.core.archive._extract_rar") as extract_rar:
                with self.assertRaisesRegex(ArchiveError, "incomplete"):
                    extract_archive(str(second), str(root / "out"))
                extract_rar.assert_not_called()

            first.write_bytes(b"part one")
            complete, parts, missing = check_multipart_completeness(str(first))
            self.assertTrue(complete)
            self.assertEqual(missing, 0)
            self.assertEqual(parts, [str(first), str(second)])
            with patch("src.core.archive._extract_rar", return_value=["textures/a.png"]) as extract_rar:
                self.assertEqual(
                    extract_archive(str(first), str(root / "out")),
                    ["textures/a.png"],
                )
                extract_rar.assert_called_once_with(first, root / "out")

    def test_later_corrupt_part_does_not_publish_earlier_part(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "Pack_Part1.zip"
            with zipfile.ZipFile(first, "w") as archive:
                archive.writestr("existing.png", b"replacement")
                archive.writestr("new.png", b"new texture")
            (root / "Pack_Part2.zip").write_bytes(b"not a zip archive")

            destination = root / "installed"
            destination.mkdir()
            (destination / "existing.png").write_bytes(b"installed texture")

            with self.assertRaises(ArchiveError):
                extract_archive(str(first), str(destination))

            self.assertEqual(
                (destination / "existing.png").read_bytes(),
                b"installed texture",
            )
            self.assertFalse((destination / "new.png").exists())


if __name__ == "__main__":
    unittest.main()

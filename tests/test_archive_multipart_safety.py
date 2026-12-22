"""Regression tests for preserving installed files on multipart import failure."""

import tempfile
import unittest
import zipfile
from pathlib import Path

from src.core.archive import ArchiveError, extract_archive


class MultipartArchiveSafetyTests(unittest.TestCase):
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

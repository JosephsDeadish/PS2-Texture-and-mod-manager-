"""Integration coverage for real RAR archives."""

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.archive import ArchiveError, _extract_rar


FIXTURES = Path(__file__).parent / "fixtures" / "rar"


def _rar_extractor_available():
    if importlib.util.find_spec("rarfile") is None:
        return False
    import rarfile

    try:
        return bool(rarfile.tool_setup().check())
    except Exception:
        return False


class RealRarFixtureTests(unittest.TestCase):
    def test_real_rar5_extracts_expected_file(self):
        if importlib.util.find_spec("rarfile") is None:
            self.skipTest("rarfile is not installed")
        import rarfile

        if not _rar_extractor_available():
            self.skipTest("No supported RAR extraction utility is installed")

        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "output"
            extracted = _extract_rar(FIXTURES / "testfile.rar5.rar", destination)

            self.assertEqual(extracted, ["testfile.txt"])
            self.assertEqual((destination / "testfile.txt").read_bytes(), b"Testing 123\n")
            self.assertEqual(
                [path.relative_to(destination).as_posix()
                 for path in destination.rglob("*") if path.is_file()],
                ["testfile.txt"],
            )

    def test_real_rar3_symlink_is_rejected_before_extraction(self):
        if importlib.util.find_spec("rarfile") is None:
            self.skipTest("rarfile is not installed")
        import rarfile

        archive = FIXTURES / "rar3-symlink-unix.rar"
        with rarfile.RarFile(archive) as rar:
            members = rar.infolist()
        self.assertTrue(any(member.is_symlink() for member in members))

        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "output"
            destination.mkdir()
            with patch.object(rarfile.RarFile, "extractall") as extractall:
                with self.assertRaisesRegex(ArchiveError, "link or special file"):
                    _extract_rar(archive, destination)
            extractall.assert_not_called()
            self.assertEqual(list(destination.iterdir()), [])


if __name__ == "__main__":
    unittest.main()

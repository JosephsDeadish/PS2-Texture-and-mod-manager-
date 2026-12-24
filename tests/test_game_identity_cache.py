import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.game_library import (
    _load_pcsx2_game_cache, pcsx2_game_cache_path, scan_library,
)


def _record(path, serial, title, modified, crc=0, kind=0):
    strings = (str(path), serial, title, title, title)
    return b"".join(
        struct.pack("<I", len(value.encode("utf-8"))) + value.encode("utf-8")
        for value in strings
    ) + struct.pack("<BBQQIB", kind, 0, 0, modified, crc, 0)


class GameIdentityCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.games = self.root / "games"
        self.games.mkdir()
        self.image = self.games / "Dark Cloud 2.chd"
        self.image.write_bytes(b"synthetic CHD placeholder")
        self.mtime = int(self.image.stat().st_mtime)
        self.cache = self.root / "gamelist.cache"

    def _write_cache(self, records, version=34):
        self.cache.write_bytes(struct.pack("<II", 0x45434C47, version) + b"".join(records))

    def test_exact_current_cached_identity_associates_serial_and_title(self):
        self._write_cache([_record(self.image, "SCUS-97213", "Dark Cloud 2", self.mtime)])
        entries = scan_library(str(self.games), pcsx2_cache_path=str(self.cache))
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].serial, "SCUS-97213")
        self.assertEqual(entries[0].title, "Dark Cloud 2")
        self.assertEqual(entries[0].identity_source, "PCSX2 game cache")

    def test_current_pcsx2_title_wins_over_registry_title(self):
        self._write_cache([_record(self.image, "SCUS-97213", "PCSX2 Title", self.mtime)])
        with patch(
            "src.core.game_library.serial_to_display",
            return_value="SCUS-97213 — Registry Title",
        ):
            entry = scan_library(str(self.games), pcsx2_cache_path=str(self.cache))[0]
        self.assertEqual(entry.title, "PCSX2 Title")

    def test_empty_pcsx2_title_falls_back_to_registry(self):
        self._write_cache([_record(self.image, "SCUS-97213", "", self.mtime)])
        with patch(
            "src.core.game_library.serial_to_display",
            return_value="SCUS-97213 — Registry Title",
        ):
            entry = scan_library(str(self.games), pcsx2_cache_path=str(self.cache))[0]
        self.assertEqual(entry.title, "Registry Title")

    def test_cache_path_helper_handles_empty_and_configured_roots(self):
        self.assertEqual(pcsx2_game_cache_path(""), "")
        self.assertEqual(
            pcsx2_game_cache_path("/pcsx2"),
            str(Path("/pcsx2") / "cache" / "gamelist.cache"),
        )

    def test_stale_wrong_path_or_ambiguous_cache_never_matches_by_title(self):
        alternatives = (
            [_record(self.image, "SCUS-97213", "Dark Cloud 2", self.mtime - 1)],
            [_record(self.root / "elsewhere" / self.image.name, "SCUS-97213", "Dark Cloud 2", self.mtime)],
            [_record(self.image, "SCUS-97213", "Dark Cloud 2", self.mtime),
             _record(self.image, "SCES-50003", "Dark Cloud 2", self.mtime)],
        )
        for records in alternatives:
            with self.subTest(records=records):
                self._write_cache(records)
                entry = scan_library(str(self.games), pcsx2_cache_path=str(self.cache))[0]
                self.assertEqual(entry.serial, "")
                self.assertIn("Unidentified", entry.identity_source)

    def test_corrupt_or_unsupported_cache_is_not_modified(self):
        for payload in (
            struct.pack("<II", 0x45434C47, 33),
            struct.pack("<II", 0x45434C47, 34) + b"\xff\xff\xff\xff",
        ):
            with self.subTest(payload=payload):
                self.cache.write_bytes(payload)
                with self.assertLogs("src.core.game_library", level="WARNING"):
                    self.assertEqual(_load_pcsx2_game_cache(str(self.cache)), {})
                self.assertEqual(self.cache.read_bytes(), payload)

    def test_old_cache_record_does_not_obscure_current_record(self):
        self._write_cache([
            _record(self.image, "SCUS-00000", "Old image", self.mtime - 1),
            _record(self.image, "SCUS-97213", "Dark Cloud 2", self.mtime),
        ])
        entry = scan_library(str(self.games), pcsx2_cache_path=str(self.cache))[0]
        self.assertEqual(entry.serial, "SCUS-97213")
        self.assertEqual(entry.identity_source, "PCSX2 game cache")

    def test_non_ps2_cache_record_is_not_used(self):
        self._write_cache([_record(self.image, "SCUS-97213", "Other", self.mtime, kind=1)])
        self.assertEqual(scan_library(str(self.games), pcsx2_cache_path=str(self.cache))[0].serial, "")

    def test_recursive_scan_preserves_unidentified_images(self):
        nested = self.games / "nested"
        nested.mkdir()
        second = nested / "mystery.iso"
        second.write_bytes(b"placeholder")
        self._write_cache([_record(self.image, "SCUS-97213", "Dark Cloud 2", self.mtime)])
        entries = scan_library(str(self.games), recursive=True, pcsx2_cache_path=str(self.cache))
        self.assertEqual({e.filename for e in entries}, {self.image.name, second.name})
        self.assertEqual(next(e for e in entries if e.filename == second.name).serial, "")

    def test_stale_cache_falls_back_to_serial_in_filename(self):
        renamed = self.image.with_name("SLES-50003.chd")
        self.image.rename(renamed)
        self._write_cache([_record(renamed, "SCUS-97213", "Dark Cloud 2", self.mtime - 1)])
        entry = scan_library(str(self.games), pcsx2_cache_path=str(self.cache))[0]
        self.assertEqual(entry.serial, "SLES-50003")
        self.assertEqual(entry.identity_source, "Filename or directory")


if __name__ == "__main__":
    unittest.main()

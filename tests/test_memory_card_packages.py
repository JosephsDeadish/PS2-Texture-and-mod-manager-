"""Content detection and shared package conversion tests."""

import tempfile
import unittest
from pathlib import Path

from src.core.memory_card import MemoryCardError
from src.core.memory_card_packages import (
    convert_save_package,
    detect_save_package,
    inspect_save_package,
)
from src.core.memory_card_psu import inspect_psu_save
from tests.test_memory_card_max_cbs import _cbs, _max
from tests.test_memory_card_psu import _package
from tests.test_memory_card_xps import _xps


class SharedPackageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.files = [("DATA.BIN", b"package payload")]

    def test_detects_by_contents_not_suffix(self):
        for builder, expected in (
            (_max, "max"), (_cbs, "cbs"), (_xps, "xps"),
            (lambda files: _package([(b"DATA.BIN", b"package payload")]), "psu"),
        ):
            path = self.root / "no-format-extension.dat"
            path.write_bytes(builder(self.files))
            found, inspection = inspect_save_package(path)
            self.assertEqual(found, expected)
            self.assertEqual(inspection.directory_id, "BESLES-TEST")

    def test_converts_xps_to_psu_and_folder_without_replacing(self):
        source = self.root / "renamed.bin"
        source.write_bytes(_xps(self.files))
        inspection = inspect_save_package(source)[1]
        self.assertEqual(detect_save_package(source), "xps")

        psu_dir = self.root / "psu"
        converted = Path(convert_save_package(
            source, "psu", psu_dir,
            expected_source_identity=inspection.source_identity,
        ))
        self.assertEqual(converted, psu_dir / "BESLES-TEST.psu")
        self.assertEqual(inspect_psu_save(converted).total_size_bytes, len(b"package payload"))
        with self.assertRaises(MemoryCardError):
            convert_save_package(source, "psu", psu_dir)
        self.assertEqual(inspect_psu_save(converted).total_size_bytes, 15)

        output = self.root / "folders"
        extracted = Path(convert_save_package(source, "directory", output))
        self.assertEqual((extracted / "DATA.BIN").read_bytes(), b"package payload")

    def test_cbs_and_extracted_directory_conversion_round_trip(self):
        source = self.root / "source.anything"
        source.write_bytes(_xps(self.files))
        cbs_path = Path(convert_save_package(source, "cbs", self.root / "cbs"))
        self.assertEqual(detect_save_package(cbs_path), "cbs")
        self.assertEqual(
            inspect_save_package(cbs_path)[1].directory_id, "BESLES-TEST",
        )

        extracted = Path(convert_save_package(source, "directory", self.root / "folders"))
        self.assertEqual(detect_save_package(extracted), "directory")
        xps_path = Path(convert_save_package(
            extracted, "sps", self.root / "sps", extension="sps",
        ))
        self.assertEqual(detect_save_package(xps_path), "xps")
        self.assertEqual(
            (Path(convert_save_package(
                cbs_path, "directory", self.root / "cbs-extracted",
            )) / "DATA.BIN").read_bytes(),
            b"package payload",
        )

    def test_extracted_conversion_rejects_source_changed_after_preview(self):
        source = self.root / "source.xps"
        source.write_bytes(_xps(self.files))
        extracted = Path(convert_save_package(source, "directory", self.root / "folders"))
        inspection = inspect_save_package(extracted)[1]
        payload = extracted / "DATA.BIN"
        payload.touch()
        with self.assertRaisesRegex(MemoryCardError, "changed after conversion preview"):
            convert_save_package(
                extracted, "sps", self.root / "sps",
                expected_source_identity=inspection.source_identity,
            )
        self.assertFalse((self.root / "sps" / "BESLES-TEST.sps").exists())

    def test_detection_rejects_non_regular_or_oversized_source(self):
        folder = self.root / "folder"
        folder.mkdir()
        with self.assertRaises(MemoryCardError):
            detect_save_package(folder)


if __name__ == "__main__":
    unittest.main()

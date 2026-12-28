import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mymc_py.builder import build_card
from mymc_py.ps2mc_dir import pack_dirent

from src.core.memory_card import (
    MemoryCardError, export_extracted_save_to_psu, export_psu_save,
    extract_psu_save, get_psu_source_identity, import_psu_save,
    inspect_psu_save, preview_psu_import,
)
from src.core.memory_card_backend import inspect_memory_card


# Manual interoperability check: https://github.com/McCaulay/pypsu (MIT), commit
# 97c473cc25ea57b6084c8e5e125e085b71931b48: its writer produced a PSU
# extracted here; our re-export was read by its reader. DATA.BIN contained
# bytes(range(256)) * 5 + b"xyz" and EMPTY was zero length. Both matched.
# The sample used ASCII names, standard modes, and valid timestamps.
# Its reader accepts only its exact mode constants and does not validate cards.
# A second manual check used pypsu to create a fixed-timestamp PSU with these
# payloads and attributes 3, 7, and 5 for root, DATA.BIN, and EMPTY. The
# 4608-byte fixture SHA-256 was
# 5e4c307a4051120256e73756f8c6a5beac51b16f683d13a0a10493e9c891913a.
# After import to an application-formatted card, this backend verified the
# payloads and ECC; pypsu read the card's re-export and matched each of those
# entries' timestamps, attributes, and payloads. This does not independently
# validate the card filesystem.
# PSU layout also checked against https://github.com/thestr4ng3r/mymcplus
# format_ems.py, GPL-3.0-or-later,
# commit 9147671e78e8757b2f6e4f2900df5d92c2ae1b2a; no code was incorporated.
def _entry(name, size, mode, attributes=0):
    timestamp = [1, 2, 3, 4, 5, 2020]
    return pack_dirent((mode, 0, size, timestamp, 0, 0, timestamp, attributes, name))


def _package(files):
    result = bytearray(_entry(b"BESLES-TEST", len(files) + 2, 0x8427, 3))
    result += _entry(b".", 0, 0x8427) + _entry(b"..", 0, 0x8427)
    for name, data in files:
        result += _entry(name, len(data), 0x8497, 7)
        result += data + bytes(-len(data) % 1024)
    return bytes(result)


class PsuAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.package = self.root / "source.psu"
        self.package.write_bytes(_package([(b"DATA.BIN", b"abc" * 500), (b"empty", b"")]))

    def test_standalone_conversion_preserves_metadata_and_content(self):
        info = inspect_psu_save(str(self.package))
        self.assertEqual((info.directory_id, info.file_count, info.total_size_bytes),
                         ("BESLES-TEST", 2, 1500))
        self.assertEqual(info.source_identity, get_psu_source_identity(str(self.package)))
        extracted = Path(extract_psu_save(str(self.package), str(self.root / "extract"),
                                          expected_source_identity=info.source_identity))
        self.assertEqual((extracted / "DATA.BIN").read_bytes(), b"abc" * 500)
        manifest = json.loads((extracted / ".ps2mm-save-metadata.json").read_text())
        self.assertEqual((manifest["attributes"], manifest["files"][0]["attributes"]), (3, 7))
        self.assertEqual(manifest["files"][0]["created_at"], "2020-05-03T18:02:01+00:00")
        out = Path(export_extracted_save_to_psu(str(extracted), str(self.root / "output")))
        converted = Path(extract_psu_save(str(out), str(self.root / "second")))
        self.assertEqual((converted / "DATA.BIN").read_bytes(), b"abc" * 500)
        self.assertEqual((converted / "empty").read_bytes(), b"")
        self.assertEqual(json.loads((converted / ".ps2mm-save-metadata.json").read_text()), manifest)
        with self.assertRaises(MemoryCardError):
            export_extracted_save_to_psu(str(extracted), str(out.parent))
        self.assertEqual(inspect_psu_save(str(out)).total_size_bytes, 1500)
        with self.assertRaises(MemoryCardError):
            extract_psu_save(str(self.package), str(extracted.parent))

    def test_rejects_malformed_and_unsafe_packages_without_output(self):
        bad_packages = [
            self.package.read_bytes()[:-1],
            self.package.read_bytes() + b"x",
            _package([(b"../escape", b"x")]),
            _package([(b"same", b"x"), (b"SAME", b"y")]),
            _package([(b".ps2mm-save-metadata.json", b"x")]),
        ]
        nested = bytearray(_package([(b"folder", b"")]))
        nested[1536:2048] = _entry(b"folder", 0, 0x8427)
        bad_packages.append(nested)
        oversized = bytearray(self.package.read_bytes())
        oversized[1540:1544] = (0xFFFFFFFF).to_bytes(4, "little")
        bad_packages.append(oversized)
        for data in bad_packages:
            with self.subTest(length=len(data)):
                self.package.write_bytes(data)
                with self.assertRaises(MemoryCardError):
                    extract_psu_save(str(self.package), str(self.root / "bad"))
                self.assertFalse((self.root / "bad" / "BESLES-TEST").exists())

    def test_content_inspection_ignores_filename_extension(self):
        renamed = self.root / "not-a-psu.txt"
        self.package.rename(renamed)
        self.assertEqual(inspect_psu_save(str(renamed)).directory_id, "BESLES-TEST")
        renamed.write_bytes(b"not a PSU")
        with self.assertRaises(MemoryCardError):
            inspect_psu_save(str(renamed))

    def test_missing_timestamp_is_reported(self):
        data = bytearray(self.package.read_bytes())
        data[8:16] = bytes(8)
        self.package.write_bytes(data)
        self.assertIn("Timestamps are unavailable", inspect_psu_save(str(self.package)).metadata_warnings[0])

    def test_inspection_and_preview_warn_of_unpreserved_dirent_fields(self):
        data = bytearray(self.package.read_bytes())
        data[16:20] = (123).to_bytes(4, "little")
        data[512 + 32:512 + 36] = (99).to_bytes(4, "little")
        self.package.write_bytes(data)
        inspection = inspect_psu_save(str(self.package))
        self.assertTrue(any("reserved" in warning and "dot-entry" in warning
                            for warning in inspection.metadata_warnings))
        card = self.root / "card.ps2"
        card.touch()
        with patch("src.core.memory_card_backend.inspect_memory_card",
                   return_value=SimpleNamespace(saves=(), free_bytes=8 * 1024 * 1024)):
            preview = preview_psu_import(str(self.package), str(card))
        self.assertTrue(any("reserved" in warning and "dot-entry" in warning
                            for warning in preview.metadata_warnings))

    def test_export_rejects_missing_or_fractional_timestamps(self):
        extracted = Path(extract_psu_save(str(self.package), str(self.root / "extract")))
        metadata = extracted / ".ps2mm-save-metadata.json"
        original = json.loads(metadata.read_text())
        for location in ("root", "file"):
            for field in ("created_at", "modified_at"):
                for bad_value in (None, "2020-05-04T03:02:01.123456+00:00", "omitted"):
                    if bad_value == "omitted" and field != "created_at":
                        continue
                    with self.subTest(location=location, field=field, value=bad_value):
                        manifest = json.loads(json.dumps(original))
                        entry = manifest if location == "root" else manifest["files"][0]
                        if bad_value == "omitted":
                            entry.pop(field)
                        else:
                            entry[field] = bad_value
                        metadata.write_text(json.dumps(manifest))
                        destination = self.root / "out"
                        with self.assertRaisesRegex(MemoryCardError, "missing or sub-second"):
                            export_extracted_save_to_psu(str(extracted), str(destination))
                        self.assertFalse((destination / "BESLES-TEST.psu").exists())

    def test_rejects_changed_source_and_nested_export(self):
        identity = get_psu_source_identity(str(self.package))
        self.package.write_bytes(_package([(b"DATA.BIN", b"different")]))
        with self.assertRaisesRegex(MemoryCardError, "changed"):
            extract_psu_save(str(self.package), str(self.root / "extract"),
                             expected_source_identity=identity)
        extracted = Path(extract_psu_save(str(self.package), str(self.root / "extract")))
        metadata = extracted / ".ps2mm-save-metadata.json"
        manifest = json.loads(metadata.read_text())
        (extracted / "nested").mkdir()
        manifest["directories"].append({"path": "nested", "mode": 0x8427,
                                        "attributes": 0, "modified_at": None})
        metadata.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(MemoryCardError, "nested"):
            export_extracted_save_to_psu(str(extracted), str(self.root / "output"))

    def test_source_digest_detects_change_even_if_stat_identity_matches(self):
        with patch("src.core.memory_card._path_identity", return_value=(1, 2, 3)):
            identity = get_psu_source_identity(str(self.package))
            data = bytearray(self.package.read_bytes())
            data[2048] ^= 1
            self.package.write_bytes(data)
            with self.assertRaisesRegex(MemoryCardError, "changed"):
                extract_psu_save(str(self.package), str(self.root / "extract"),
                                 expected_source_identity=identity)

    def test_card_roundtrip_and_conflict(self):
        saves = self.root / "saves"
        (saves / "BESLES-TEST").mkdir(parents=True)
        (saves / "BESLES-TEST" / "DATA.BIN").write_bytes(b"card payload")
        card = self.root / "source.ps2"
        build_card(str(saves), str(card), size_mb=8)
        package = export_psu_save(str(card), "BESLES-TEST", str(self.root / "out"))
        empty_saves = self.root / "empty"
        (empty_saves / "OTHER-SAVE").mkdir(parents=True)
        (empty_saves / "OTHER-SAVE" / "data").write_bytes(b"other")
        target = self.root / "target.ps2"
        build_card(str(empty_saves), str(target), size_mb=8)
        preview = preview_psu_import(package, str(target))
        self.assertFalse(preview.replaces_existing)
        inspection = inspect_memory_card(str(target))
        with patch("src.core.memory_card_backend.inspect_memory_card",
                   return_value=replace(inspection, free_bytes=0)):
            before = hashlib.sha256(target.read_bytes()).digest()
            with self.assertRaisesRegex(MemoryCardError, "enough free space"):
                import_psu_save(package, str(target), expected_source_identity=preview.source_identity)
            self.assertEqual(hashlib.sha256(target.read_bytes()).digest(), before)
        original_package = Path(package).read_bytes()
        Path(package).write_bytes(original_package + b"x")
        before = hashlib.sha256(target.read_bytes()).digest()
        with self.assertRaisesRegex(MemoryCardError, "changed"):
            import_psu_save(package, str(target), expected_source_identity=preview.source_identity)
        self.assertEqual(hashlib.sha256(target.read_bytes()).digest(), before)
        Path(package).write_bytes(original_package)
        preview = preview_psu_import(package, str(target))
        backup = import_psu_save(package, str(target), expected_source_identity=preview.source_identity)
        self.assertTrue(Path(backup).is_file())
        self.assertTrue(preview_psu_import(package, str(target)).replaces_existing)
        before = hashlib.sha256(target.read_bytes()).digest()
        with self.assertRaises(MemoryCardError):
            import_psu_save(package, str(target))
        self.assertEqual(hashlib.sha256(target.read_bytes()).digest(), before)
        exported = Path(export_psu_save(str(target), "BESLES-TEST", str(self.root / "target-out")))
        extracted = Path(extract_psu_save(str(exported), str(self.root / "read-back")))
        self.assertEqual((extracted / "DATA.BIN").read_bytes(), b"card payload")


if __name__ == "__main__":
    unittest.main()

import hashlib
import json
import struct
import tempfile
import unittest
from pathlib import Path

from mymc_py.builder import build_card

from src.core.memory_card import (
    MemoryCardError, export_extracted_save_to_xps, extract_xps_save,
    get_xps_source_identity, import_xps_save,
    inspect_xps_save, preview_xps_import,
)
from src.core.memory_card_backend import inspect_memory_card


_HEADER_SIZE = 250
_ROOT_MODE = 0x8427
_FILE_MODE = 0x8497
_DATE = struct.pack("<BBBBBBH", 0, 1, 2, 3, 4, 5, 2020)


def _xps_entry(name, payload=b"", *, mode=_FILE_MODE, count=None, created=_DATE):
    header = bytearray(_HEADER_SIZE)
    encoded_name = name.encode("latin-1")
    header[:2] = struct.pack("<H", _HEADER_SIZE)
    header[2:2 + len(encoded_name)] = encoded_name
    header[66:82] = struct.pack(
        "<IIII", len(payload) if count is None else count, 0, 0, mode,
    )
    header[82:90] = created
    header[90:98] = _DATE
    return bytes(header) + payload


def _xps(files, *, checksum=False, body_suffix=b"", root_created=_DATE):
    body = _xps_entry(
        "BESLES-TEST", mode=_ROOT_MODE, count=len(files) + 2,
        created=root_created,
    )
    for name, payload, *created in files:
        body += _xps_entry(name, payload, created=created[0] if created else _DATE)
    body += body_suffix
    header = struct.pack("<I", 13) + b"SharkPortSave\x00\x00\x00\x00"
    for text in (b"title", b"date", b"comment"):
        header += struct.pack("<I", len(text)) + text
    result = header + struct.pack("<I", len(body)) + body
    if checksum:
        value = 0
        for byte in body:
            value = (value + (byte << (value % 24))) & 0xFFFFFFFF
        result += struct.pack("<I", value)
    return result


class XpsAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.package = self.root / "sample.sps"
        self.package.write_bytes(_xps([
            ("DATA.BIN", bytes(range(256)) * 3),
            ("EMPTY", b""),
        ], checksum=True))

    def test_inspection_extraction_and_source_fingerprint(self):
        inspection = inspect_xps_save(self.package)
        self.assertEqual(
            (inspection.directory_id, inspection.file_count, inspection.total_size_bytes),
            ("BESLES-TEST", 2, 768),
        )
        self.assertEqual(inspection.source_identity, get_xps_source_identity(self.package))
        self.assertIn("attributes default to zero", inspection.metadata_warnings[0])

        extracted = Path(extract_xps_save(
            self.package, self.root / "extracted",
            expected_source_identity=inspection.source_identity,
        ))
        self.assertEqual((extracted / "DATA.BIN").read_bytes(), bytes(range(256)) * 3)
        self.assertEqual((extracted / "EMPTY").read_bytes(), b"")
        manifest = json.loads((extracted / ".ps2mm-save-metadata.json").read_text())
        self.assertEqual(manifest["files"][0]["attributes"], 0)
        self.assertEqual(manifest["files"][0]["created_at"], "2020-05-03T18:02:01+00:00")

    def test_missing_creation_timestamp_is_reported_and_not_fabricated(self):
        self.package.write_bytes(_xps([("DATA.BIN", b"x", bytes(8))]))
        inspection = inspect_xps_save(self.package)
        self.assertTrue(any("Creation timestamps are unavailable" in item
                            for item in inspection.metadata_warnings))
        extracted = Path(extract_xps_save(self.package, self.root / "no-created"))
        manifest = json.loads((extracted / ".ps2mm-save-metadata.json").read_text())
        self.assertIsNone(manifest["files"][0]["created_at"])

    def test_import_uses_existing_preview_backup_and_card_validation(self):
        empty_saves = self.root / "empty-saves"
        (empty_saves / "OTHER").mkdir(parents=True)
        (empty_saves / "OTHER" / "data.bin").write_bytes(b"other")
        card = self.root / "target.ps2"
        build_card(str(empty_saves), str(card), size_mb=8)

        preview = preview_xps_import(self.package, card)
        self.assertFalse(preview.replaces_existing)
        backup = import_xps_save(
            self.package, card, expected_source_identity=preview.source_identity,
        )
        self.assertTrue(Path(backup).is_file())
        card_info = inspect_memory_card(str(card))
        imported = next(save for save in card_info.saves if save.dir_name == "BESLES-TEST")
        self.assertEqual([item.name for item in imported.files], ["DATA.BIN", "EMPTY"])
        self.assertEqual(
            imported.files[0].modified_at.isoformat(), "2020-05-03T18:02:01+00:00",
        )

    def test_rejects_bad_checksum_trailing_data_and_invalid_entry_without_output(self):
        original = self.package.read_bytes()
        bad_checksum = original[:-1] + bytes((original[-1] ^ 1,))
        invalid_entry = _xps([("DATA.BIN", b"x",)])
        entry_offset = invalid_entry.index(b"DATA.BIN")
        invalid_entry = bytearray(invalid_entry)
        invalid_entry[entry_offset + 64:entry_offset + 68] = (0xFFFFFFFF).to_bytes(4, "little")
        bad = [
            bad_checksum,
            _xps([("DATA.BIN", b"x")], body_suffix=b"junk"),
            _xps([("../escape", b"x")]),
            bytes(invalid_entry),
            original + b"unexpected",
        ]
        for index, content in enumerate(bad):
            with self.subTest(index=index):
                self.package.write_bytes(content)
                with self.assertRaises(MemoryCardError):
                    extract_xps_save(self.package, self.root / f"bad-{index}")
                self.assertFalse((self.root / f"bad-{index}" / "BESLES-TEST").exists())

    def test_source_change_after_preview_is_rejected(self):
        empty_saves = self.root / "source-saves"
        (empty_saves / "OTHER").mkdir(parents=True)
        (empty_saves / "OTHER" / "data.bin").write_bytes(b"other")
        card = self.root / "source-card.ps2"
        build_card(str(empty_saves), str(card), size_mb=8)
        preview = preview_xps_import(self.package, card)
        before = hashlib.sha256(self.package.read_bytes()).digest()
        self.package.write_bytes(_xps([("DATA.BIN", b"changed")]))
        with self.assertRaisesRegex(MemoryCardError, "changed"):
            import_xps_save(
                self.package, card,
                expected_source_identity=preview.source_identity,
            )
        self.assertNotEqual(hashlib.sha256(self.package.read_bytes()).digest(), before)

    def test_xps_and_sps_exports_round_trip_without_overwriting(self):
        source = Path(extract_xps_save(self.package, self.root / "source"))
        for extension in ("xps", "sps"):
            with self.subTest(extension=extension):
                out_dir = self.root / f"out-{extension}"
                out_dir.mkdir()
                exported = Path(export_extracted_save_to_xps(
                    source, out_dir, extension=extension,
                ))
                self.assertEqual(exported.suffix, f".{extension}")
                info = inspect_xps_save(exported)
                self.assertEqual((info.directory_id, info.file_count), ("BESLES-TEST", 2))
                self.assertTrue(any("attributes" in warning for warning in info.metadata_warnings))
                round_trip = Path(extract_xps_save(exported, self.root / f"round-{extension}"))
                self.assertEqual(
                    (round_trip / "DATA.BIN").read_bytes(),
                    (source / "DATA.BIN").read_bytes(),
                )
                self.assertEqual(
                    (round_trip / "EMPTY").read_bytes(),
                    (source / "EMPTY").read_bytes(),
                )
                with self.assertRaises(MemoryCardError):
                    export_extracted_save_to_xps(source, out_dir, extension=extension)

    def test_xps_export_rejects_nested_save_and_unknown_extension(self):
        source = Path(extract_xps_save(self.package, self.root / "source"))
        nested = source / "folder"
        nested.mkdir()
        (nested / "data.bin").write_bytes(b"nested")
        with self.assertRaises(MemoryCardError):
            export_extracted_save_to_xps(source, self.root / "nested")
        with self.assertRaisesRegex(MemoryCardError, "extension"):
            export_extracted_save_to_xps(source, self.root / "invalid", extension="max")


if __name__ == "__main__":
    unittest.main()

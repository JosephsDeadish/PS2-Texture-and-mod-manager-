"""Synthetic format fixtures; no third-party save data is redistributed."""

import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from src.core.memory_card import MemoryCardError
from src.core import memory_card_max_cbs as adapter


_DATE = struct.pack("<BBBBBBH", 0, 1, 2, 3, 4, 5, 2020)


def _literal_lzari(data, *, match=None):
    """Build a synthetic stream of literals and an optional final match."""
    low, high, pending = 0, 131072, 0
    bits = []
    freq = [0] + [1] * 314
    chars = list(range(-1, 314))

    def emit(value):
        nonlocal pending
        bits.append(value)
        bits.extend([1 - value] * pending)
        pending = 0

    def encode_range(lower, upper, total):
        nonlocal low, high, pending
        span = high - low
        high = low + span * upper // total
        low += span * lower // total
        while True:
            if high <= 65536:
                emit(0)
            elif low >= 65536:
                emit(1)
                low -= 65536
                high -= 65536
            elif low >= 32768 and high <= 98304:
                pending += 1
                low -= 32768
                high -= 32768
            else:
                break
            low *= 2
            high *= 2

    values = list(data)
    if match is not None:
        values.append(match[0] + 253)
    for value in values:
        index = chars.index(value, 1)
        total = sum(freq)
        below = sum(freq[index + 1:])
        encode_range(below, below + freq[index], total)
        if total >= 32767:
            freq = [0] + [(n + 1) // 2 for n in freq[1:]]
        first = index
        while first > 1 and freq[first - 1] == freq[index]:
            first -= 1
        chars[first], chars[index] = chars[index], chars[first]
        freq[first] += 1
        if value >= 256:
            distance = match[1]
            weights = [10000 // (201 + i) for i in range(4096)]
            below = sum(weights[distance + 1:])
            encode_range(below, below + weights[distance], sum(weights))
    if not values:
        return b""
    pending += 1
    emit(int(low >= 32768))
    bits.extend([0] * (-len(bits) % 8))
    return bytes(sum(bits[i + j] << (7 - j) for j in range(8))
                 for i in range(0, len(bits), 8))


def _max(files):
    body = bytearray()
    for name, data in files:
        body += struct.pack("<I32s", len(data), name.encode("latin-1")) + data
        body += bytes((-(len(body) + 8)) % 16)
    compressed = _literal_lzari(body)
    header = struct.pack("<12sI32s32sIII", b"Ps2PowerSave", 0, b"BESLES-TEST",
                         b"title", len(compressed) + 4, len(files), len(body))
    package = bytearray(header + compressed)
    struct.pack_into("<I", package, 12, zlib.crc32(package))
    return bytes(package)


def _cbs(files):
    body = bytearray()
    for name, data in files:
        body += struct.pack("<8s8sIHHII32s", _DATE, _DATE, len(data), 0x8497,
                            0, 0, 0, name.encode("latin-1")) + data
    encrypted = adapter._crypt(zlib.compress(body))
    header = bytearray(124)
    struct.pack_into("<4sIIII32s8s8s", header, 0, b"CFU\0", 0, 124, len(body),
                     len(encrypted) + 124, b"BESLES-TEST", _DATE, _DATE)
    struct.pack_into("<I", header, 76, 0x8427)
    return bytes(header) + encrypted


class MaxCbsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "source.bin"
        self.files = [("DATA.BIN", b"abc" * 50), ("EMPTY", b"")]

    def test_synthetic_packages_inspect_and_extract(self):
        for builder, inspect, extract in (
            (_max, adapter.inspect_max_save, adapter.extract_max_save),
            (_cbs, adapter.inspect_cbs_save, adapter.extract_cbs_save),
        ):
            with self.subTest(format=builder.__name__):
                self.path.write_bytes(builder(self.files))
                info = inspect(self.path)
                self.assertEqual((info.directory_id, info.file_count, info.total_size_bytes),
                                 ("BESLES-TEST", 2, 150))
                self.assertEqual(info.source_identity,
                                 adapter.get_package_source_identity(self.path))
                self.assertTrue(info.metadata_warnings)
                root = Path(extract(self.path, self.root / builder.__name__,
                                    expected_source_identity=info.source_identity))
                self.assertEqual((root / "DATA.BIN").read_bytes(), self.files[0][1])
                self.assertEqual((root / "EMPTY").read_bytes(), b"")
                metadata = json.loads((root / ".ps2mm-save-metadata.json").read_text())
                if builder is _max:
                    self.assertIsNone(metadata["modified_at"])
                else:
                    self.assertEqual(metadata["modified_at"], "2020-05-03T18:02:01+00:00")

    def test_rejects_bad_names_and_stale_identity(self):
        for builder, inspect, extract in (
            (_max, adapter.inspect_max_save, adapter.extract_max_save),
            (_cbs, adapter.inspect_cbs_save, adapter.extract_cbs_save),
        ):
            for name in ("../escape", ".ps2mm-save-metadata.json"):
                with self.subTest(format=builder.__name__, name=name):
                    self.path.write_bytes(builder([(name, b"x")]))
                    with self.assertRaises(MemoryCardError):
                        inspect(self.path)
            self.path.write_bytes(builder(self.files))
            identity = inspect(self.path).source_identity
            self.path.write_bytes(builder([("DATA.BIN", b"changed")]))
            with self.assertRaisesRegex(MemoryCardError, "changed"):
                extract(self.path, self.root / "stale", expected_source_identity=identity)

    def test_rejects_corruption_and_resource_limits(self):
        for builder, inspect in ((_max, adapter.inspect_max_save),
                                 (_cbs, adapter.inspect_cbs_save)):
            good = builder(self.files)
            for bad in (b"not a package", good[:-1], good + b"extra"):
                self.path.write_bytes(bad)
                with self.subTest(format=builder.__name__, length=len(bad)):
                    with self.assertRaises(MemoryCardError):
                        inspect(self.path)
        bad = bytearray(_cbs(self.files))
        struct.pack_into("<I", bad, 12, 0xffffffff)
        self.path.write_bytes(bad)
        with self.assertRaises(MemoryCardError):
            adapter.inspect_cbs_save(self.path)
        bad = bytearray(_max(self.files))
        struct.pack_into("<I", bad, 88, 0xffffffff)
        struct.pack_into("<I", bad, 12, 0)
        struct.pack_into("<I", bad, 12, zlib.crc32(bad))
        self.path.write_bytes(bad)
        with self.assertRaises(MemoryCardError):
            adapter.inspect_max_save(self.path)

    def test_lzari_backreferences_and_bounds(self):
        stream = _literal_lzari(b"AB", match=(12, 1))
        self.assertEqual(adapter._decode_lzari(stream, 14), b"AB" * 7)
        with self.assertRaisesRegex(ValueError, "exceeds"):
            adapter._decode_lzari(stream, 13)
        with self.assertRaises(ValueError):
            adapter._decode_lzari(stream + b"\0" * 20, 14)

    def test_duplicates_symlinks_and_length_mismatch(self):
        for builder, inspect in ((_max, adapter.inspect_max_save),
                                 (_cbs, adapter.inspect_cbs_save)):
            self.path.write_bytes(builder([("same", b"x"), ("SAME", b"y")]))
            with self.assertRaises(MemoryCardError):
                inspect(self.path)
            self.path.write_bytes(builder(self.files))
            link = self.root / (builder.__name__ + "-link")
            link.symlink_to(self.path)
            with self.assertRaises(MemoryCardError):
                inspect(link)
            bad = bytearray(self.path.read_bytes())
            if builder is _max:
                struct.pack_into("<I", bad, 80, 99999)
                struct.pack_into("<I", bad, 12, 0)
                struct.pack_into("<I", bad, 12, zlib.crc32(bad))
            else:
                struct.pack_into("<I", bad, 16, 99999)
            self.path.write_bytes(bad)
            with self.assertRaises(MemoryCardError):
                inspect(self.path)

    def test_psu_conversion_and_no_overwrite(self):
        from src.core.memory_card_psu import inspect_psu_save

        for builder, convert in ((_max, adapter.convert_max_to_psu),
                                 (_cbs, adapter.convert_cbs_to_psu)):
            self.path.write_bytes(builder(self.files))
            dest = self.root / builder.__name__
            converted = Path(convert(self.path, dest))
            self.assertEqual(inspect_psu_save(converted).total_size_bytes, 150)
            before = converted.read_bytes()
            with self.assertRaises(MemoryCardError):
                convert(self.path, dest)
            self.assertEqual(converted.read_bytes(), before)

    def test_preview_and_import_use_card_workflow(self):
        from mymc_py.builder import build_card
        from src.core.memory_card_backend import inspect_memory_card

        for builder, preview, do_import in (
            (_max, adapter.preview_max_import, adapter.import_max_save),
            (_cbs, adapter.preview_cbs_import, adapter.import_cbs_save),
        ):
            with self.subTest(format=builder.__name__):
                source = self.root / (builder.__name__ + "-source")
                (source / "OTHER").mkdir(parents=True)
                (source / "OTHER" / "data.bin").write_bytes(b"other")
                card = self.root / (builder.__name__ + ".ps2")
                build_card(str(source), str(card), size_mb=8)
                self.path.write_bytes(builder(self.files))
                info = preview(self.path, card)
                self.assertEqual(info.file_count, 2)
                self.assertTrue(info.metadata_warnings)
                backup = do_import(self.path, card, expected_source_identity=info.source_identity)
                self.assertTrue(Path(backup).is_file())
                saved = next(s for s in inspect_memory_card(str(card)).saves
                             if s.dir_name == "BESLES-TEST")
                self.assertEqual([f.name for f in saved.files], ["DATA.BIN", "EMPTY"])
                if builder is _cbs:
                    exported = adapter.export_cbs_save(
                        card, "BESLES-TEST", self.root / "card-export",
                        allow_metadata_loss=True,
                    )
                    self.assertEqual(adapter.inspect_cbs_save(exported).total_size_bytes, 150)

    def test_cbs_export_roundtrip_and_conversion(self):
        from src.core.memory_card_psu import get_psu_source_identity

        self.path.write_bytes(_cbs(self.files))
        extracted = Path(adapter.extract_cbs_save(self.path, self.root / "source"))
        output = Path(adapter.export_extracted_save_to_cbs(extracted, self.root / "output"))
        rebuilt = Path(adapter.extract_cbs_save(output, self.root / "rebuilt"))
        self.assertEqual((rebuilt / "DATA.BIN").read_bytes(), self.files[0][1])
        self.assertEqual(
            json.loads((rebuilt / ".ps2mm-save-metadata.json").read_text()),
            json.loads((extracted / ".ps2mm-save-metadata.json").read_text()),
        )
        with self.assertRaises(MemoryCardError):
            adapter.export_extracted_save_to_cbs(extracted, output.parent)
        psu = adapter.convert_cbs_to_psu(self.path, self.root / "psu")
        identity = get_psu_source_identity(psu)
        converted = adapter.convert_psu_to_cbs(psu, self.root / "converted",
                                               expected_source_identity=identity)
        self.assertEqual(adapter.inspect_cbs_save(converted).file_count, 2)
        with self.assertRaisesRegex(MemoryCardError, "changed"):
            adapter.convert_psu_to_cbs(psu, self.root / "stale-conversion",
                                       expected_source_identity=("stale",))

    def test_cbs_export_rejects_loss_and_changed_source(self):
        from src.core.memory_card import _read_extracted_save

        self.path.write_bytes(_cbs(self.files))
        root = Path(adapter.extract_cbs_save(self.path, self.root / "source"))
        metadata_path = root / ".ps2mm-save-metadata.json"
        original = json.loads(metadata_path.read_text())
        changed = json.loads(json.dumps(original))
        changed["files"][0]["attributes"] = 7
        changed["files"][0]["modified_at"] = "2020-05-03T18:02:01.123456+00:00"
        metadata_path.write_text(json.dumps(changed))
        with self.assertRaisesRegex(MemoryCardError, "attributes"):
            adapter.export_extracted_save_to_cbs(root, self.root / "loss")
        changed["files"][0]["attributes"] = 0
        metadata_path.write_text(json.dumps(changed))
        with self.assertRaisesRegex(MemoryCardError, "fractional"):
            adapter.export_extracted_save_to_cbs(root, self.root / "loss")
        changed["files"][0]["attributes"] = 7
        metadata_path.write_text(json.dumps(changed))
        result = adapter.export_extracted_save_to_cbs(
            root, self.root / "loss", allow_metadata_loss=True,
        )
        rebuilt = Path(adapter.extract_cbs_save(result, self.root / "loss-extracted"))
        record = json.loads((rebuilt / ".ps2mm-save-metadata.json").read_text())["files"][0]
        self.assertEqual((record["attributes"], record["modified_at"]),
                         (0, "2020-05-03T18:02:01+00:00"))
        metadata_path.write_text(json.dumps(original))

        def mutate_after_read(path):
            plan = _read_extracted_save(path)
            (root / "DATA.BIN").write_bytes(b"changed")
            return plan

        with patch("src.core.memory_card._read_extracted_save", mutate_after_read):
            with self.assertRaisesRegex(MemoryCardError, "changed"):
                adapter.export_extracted_save_to_cbs(root, self.root / "changed")
        self.assertFalse((self.root / "changed" / "BESLES-TEST.cbs").exists())


if __name__ == "__main__":
    unittest.main()

from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest

from src.core.memory_card_folder import (
    FolderMemoryCardError,
    _check_collision,
    _safe_component,
    export_folder_save_directory,
    inspect_folder_memory_card,
)


_SUPERBLOCK_SIZE = 8192
_CLUSTERS = 8 * 1024
_ALLOC_OFFSET = _CLUSTERS // 0x100 + 9


def _superblock(*, marker=True, clusters=_CLUSTERS):
    raw = bytearray(b"\xff" * _SUPERBLOCK_SIZE)
    if marker:
        raw[0x16] = 0x6F
    offset = clusters // 0x100 + 9
    end = clusters - 0x10 - offset
    blocks = clusters // 8
    struct.pack_into("<HHH", raw, 0x28, 512, 2, 16)
    struct.pack_into(
        "<6I", raw, 0x30, clusters, offset, end, 2, blocks - 1, blocks - 2,
    )
    return bytes(raw)


def _entry(name, *, mode, length=0, attributes=0, created=(2020, 1, 2, 3, 4, 5),
           modified=(2021, 6, 7, 8, 9, 10)):
    raw = bytearray(512)
    struct.pack_into("<II", raw, 0, mode, length)

    def packed(value):
        year, month, day, hour, minute, second = value
        return struct.pack("<6BH", 0, second, minute, hour, day, month, year)

    raw[8:16] = packed(created)
    raw[24:32] = packed(modified)
    struct.pack_into("<I", raw, 32, attributes)
    encoded = name.encode("latin-1")
    if len(encoded) > 31:
        raise ValueError("fixture name too long")
    raw[0x40:0x40 + len(encoded)] = encoded
    return bytes(raw)


class FolderMemoryCardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parent,
            prefix=".folder-card-test-",
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.card = self.root / "folder-card"
        self.card.mkdir()
        (self.card / "_pcsx2_superblock").write_bytes(_superblock())

    def _add_save(self):
        save = self.card / "HOSTSAVE"
        save.mkdir()
        (save / "_pcsx2_meta_directory").write_bytes(
            _entry("BESLES-TEST00001", mode=0x8427, length=2, attributes=0x11)
        )
        (save / "RAWNAME.BIN").write_bytes(b"folder-card save data")
        metadata = save / "_pcsx2_meta"
        metadata.mkdir()
        (metadata / "RAWNAME.BIN").write_bytes(
            _entry(
                "DATA.BIN", mode=0x8497, length=len(b"folder-card save data"),
                attributes=0x1234,
            )
        )
        nested = save / "HOSTDIR"
        nested.mkdir()
        (nested / "_pcsx2_meta_directory").write_bytes(
            _entry("NESTED", mode=0x8427, length=2, attributes=0x55)
        )
        (nested / "INNER.DAT").write_bytes(b"nested payload")
        return save

    def test_validates_superblock_and_enumerates_logical_save_metadata_read_only(self):
        save_dir = self._add_save()
        before = hashlib.sha256(
            (self.card / "_pcsx2_superblock").read_bytes()
            + (save_dir / "RAWNAME.BIN").read_bytes()
        ).digest()

        inspection = inspect_folder_memory_card(self.card)

        self.assertTrue(inspection.filesystem_valid)
        self.assertEqual(inspection.clusters_per_card, _CLUSTERS)
        self.assertEqual(inspection.physical_capacity_bytes, 8 * 1024 * 1024)
        self.assertEqual(inspection.stored_file_bytes, len(b"folder-card save data") + len(b"nested payload"))
        item, = inspection.saves
        self.assertEqual(item.name, "BESLES-TEST00001")
        self.assertEqual(item.mode, 0x8427)
        self.assertEqual(item.attributes, 0x11)
        files = {entry.relative_path: entry for entry in item.files}
        self.assertEqual(files["DATA.BIN"].source_relative_path, "HOSTSAVE/RAWNAME.BIN")
        self.assertEqual(files["DATA.BIN"].mode, 0x8497)
        self.assertEqual(files["DATA.BIN"].attributes, 0x1234)
        self.assertEqual(files["NESTED/INNER.DAT"].size_bytes, len(b"nested payload"))
        self.assertEqual(
            hashlib.sha256(
                (self.card / "_pcsx2_superblock").read_bytes()
                + (save_dir / "RAWNAME.BIN").read_bytes()
            ).digest(),
            before,
        )

    def test_rejects_marker_only_and_inconsistent_superblocks(self):
        path = self.card / "_pcsx2_superblock"
        path.write_bytes(_superblock(marker=False))
        with self.assertRaisesRegex(FolderMemoryCardError, "formatted"):
            inspect_folder_memory_card(self.card)

        path.write_bytes(_superblock())
        raw = bytearray(path.read_bytes())
        struct.pack_into("<I", raw, 0x34, _ALLOC_OFFSET + 1)
        path.write_bytes(raw)
        with self.assertRaisesRegex(FolderMemoryCardError, "inconsistent allocation"):
            inspect_folder_memory_card(self.card)

    def test_rejects_symlink_and_case_ambiguous_save_directories(self):
        outside = self.root / "outside"
        outside.mkdir()
        try:
            (self.card / "LINKSAVE").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable")
        with self.assertRaisesRegex(FolderMemoryCardError, "linked"):
            inspect_folder_memory_card(self.card)
        (self.card / "LINKSAVE").unlink()
        (self.card / "SAVE").mkdir()
        try:
            (self.card / "save").mkdir()
        except FileExistsError:
            names = set()
            _check_collision(names, "SAVE")
            with self.assertRaisesRegex(FolderMemoryCardError, "ambiguous"):
                _check_collision(names, "save")
            return
        with self.assertRaisesRegex(FolderMemoryCardError, "ambiguous"):
            inspect_folder_memory_card(self.card)

    def test_rejects_malformed_metadata_and_unsafe_names(self):
        save = self._add_save()
        (save / "_pcsx2_meta" / "RAWNAME.BIN").write_bytes(b"short")
        with self.assertRaisesRegex(FolderMemoryCardError, "512-byte metadata"):
            inspect_folder_memory_card(self.card)

        (save / "_pcsx2_meta" / "RAWNAME.BIN").write_bytes(
            _entry("DATA.BIN", mode=0x8497, length=21)
        )
        if os.name == "nt":
            with self.assertRaisesRegex(FolderMemoryCardError, "unsafe"):
                _safe_component("bad\\name")
            return
        (save / "bad\\name").write_bytes(b"x")
        with self.assertRaisesRegex(FolderMemoryCardError, "unsafe"):
            inspect_folder_memory_card(self.card)

    @unittest.skipIf(
        sys.platform == "darwin",
        "Folder-card export requires a verified folder-card backup backend.",
    )
    def test_exports_to_shared_extracted_save_format_without_overwrite_or_card_writes(self):
        save_dir = self._add_save()
        before = hashlib.sha256(
            (self.card / "_pcsx2_superblock").read_bytes()
            + (save_dir / "RAWNAME.BIN").read_bytes()
            + (save_dir / "HOSTDIR" / "INNER.DAT").read_bytes()
        ).digest()
        output_root = self.root / "exports"

        output = Path(export_folder_save_directory(
            self.card, "BESLES-TEST00001", output_root,
        ))

        from src.core.memory_card import _read_extracted_save
        plan = _read_extracted_save(output)
        self.assertEqual(plan.directory_id, "BESLES-TEST00001")
        self.assertEqual(plan.total_size_bytes, len(b"folder-card save data") + len(b"nested payload"))
        self.assertEqual((output / "DATA.BIN").read_bytes(), b"folder-card save data")
        self.assertEqual((output / "NESTED" / "INNER.DAT").read_bytes(), b"nested payload")
        self.assertEqual(
            {item.relative_path: item.mode for item in plan.files},
            {"DATA.BIN": 0x8497, "NESTED/INNER.DAT": 0x8497},
        )
        self.assertEqual(
            hashlib.sha256(
                (self.card / "_pcsx2_superblock").read_bytes()
                + (save_dir / "RAWNAME.BIN").read_bytes()
                + (save_dir / "HOSTDIR" / "INNER.DAT").read_bytes()
            ).digest(),
            before,
        )

        sentinel = output_root / "BESLES-TEST00001" / "preserve.txt"
        sentinel.write_text("do not replace")
        with self.assertRaisesRegex(FolderMemoryCardError, "already exists"):
            export_folder_save_directory(
                self.card, "BESLES-TEST00001", output_root,
            )
        self.assertEqual(sentinel.read_text(), "do not replace")

    @unittest.skipIf(
        sys.platform == "darwin",
        "Folder-card export requires a verified folder-card backup backend.",
    )
    def test_export_preserves_file_timestamp_on_supported_handle(self):
        self._add_save()
        modified = datetime(2021, 6, 7, 8, 9, 10, tzinfo=timezone.utc)
        timestamp = modified.timestamp()

        output = Path(export_folder_save_directory(
            self.card, "BESLES-TEST00001", self.root / "timestamp-export",
        ))

        exported = output / "DATA.BIN"
        self.assertLessEqual(
            abs(exported.stat().st_mtime_ns - timestamp * 1_000_000_000),
            1_000_000_000,
        )
        from src.core.memory_card import _read_extracted_save
        plan = _read_extracted_save(output)
        self.assertEqual(plan.files[0].modified_at, modified)

    def test_export_refuses_destination_inside_source_card(self):
        self._add_save()
        with self.assertRaisesRegex(FolderMemoryCardError, "inside the source"):
            export_folder_save_directory(
                self.card, "BESLES-TEST00001", self.card,
            )

    @unittest.skipIf(
        sys.platform == "darwin",
        "Folder-card export requires a verified folder-card backup backend.",
    )
    def test_index_metadata_is_not_guessed_and_over_capacity_trees_are_rejected(self):
        save = self.card / "BESLES-INDEX00001"
        save.mkdir()
        (save / "DATA.BIN").write_bytes(b"indexed")
        (save / "_pcsx2_index").write_text("DATA.BIN:\n  order: 4\n")
        (self.card / "_pcsx2_index").write_text("$ROOT:\n  timeCreated: 1\n")

        inspection = inspect_folder_memory_card(self.card)

        self.assertIn("index timestamps are not interpreted", inspection.diagnostics[0])
        indexed_file, = inspection.saves[0].files
        self.assertIsNone(indexed_file.modified_at)
        exported = Path(export_folder_save_directory(
            self.card, "BESLES-INDEX00001", self.root / "indexed-export",
        ))
        from src.core.memory_card import _read_extracted_save
        plan = _read_extracted_save(exported)
        self.assertIsNone(plan.files[0].modified_at)

        (self.card / "_pcsx2_index").unlink()
        (save / "_pcsx2_index").unlink()
        oversized = self.card / "BESLES-TOOBIG0001"
        oversized.mkdir()
        with (oversized / "LARGE.BIN").open("wb") as stream:
            stream.truncate(8 * 1024 * 1024)
        with self.assertRaisesRegex(FolderMemoryCardError, "exceed the declared virtual capacity"):
            inspect_folder_memory_card(self.card)

    def test_native_index_orders_files_by_host_name_at_each_directory_level(self):
        save = self.card / "SAVE"
        save.mkdir()
        for name in ("A.BIN", "B.BIN", "C.BIN"):
            (save / name).write_bytes(name.encode())
        (save / "_pcsx2_meta").mkdir()
        (save / "_pcsx2_meta" / "B.BIN").write_bytes(
            _entry("GUEST.BIN", mode=0x8497, length=5)
        )
        nested = save / "ZDIR"
        nested.mkdir()
        for name in ("A.DAT", "B.DAT"):
            (nested / name).write_bytes(b"x")
        (save / "_pcsx2_index").write_bytes(
            b"# native subset\r\n$ROOT:\r\n  timeCreated: 1\r\n"
            b"A.BIN:\r\n  order: 20\r\nB.BIN:\r\n  order: 1\r\n"
            b"C.BIN:\r\n  order: 4 # comment\r\nSTALE:\r\n  order: 7\r\n"
        )
        (nested / "_pcsx2_index").write_text(
            "$ROOT:\n  timeModified: 1\nA.DAT:\n  order: 9\nB.DAT:\n  order: 2\n"
        )
        before = (save / "_pcsx2_index").read_bytes()

        result = inspect_folder_memory_card(self.card)

        self.assertEqual(
            [entry.relative_path for entry in result.saves[0].files],
            ["ZDIR/B.DAT", "ZDIR/A.DAT", "GUEST.BIN", "C.BIN", "A.BIN"],
        )
        self.assertEqual((save / "_pcsx2_index").read_bytes(), before)
        self.assertEqual(len(result.diagnostics), 1)

    def test_unsupported_incomplete_or_ambiguous_index_falls_back_atomically(self):
        save = self.card / "SAVE"
        save.mkdir()
        for name in ("A", "B"):
            (save / name).write_bytes(b"x")
        index = save / "_pcsx2_index"
        cases = (
            b"A:\n  order: 2\nB:\n  order: 1\nA:\n  order: 3\n",
            b"A:\n  order: 2\n  order: 3\nB:\n  order: 1\n",
            b"A:\n  order: 2\nB:\n  order: 2\n",
            b"A:\n  order: 2\nB:\n  timeCreated: 1\n",
            b"A:\n  order: 2\n",
            b"A: {order: 2}\nB:\n  order: 1\n",
            b"'A':\n  order: 2\nB:\n  order: 1\n",
            b"A:\n  order: 02\nB:\n  order: 1\n",
            b"A:\n  order: -1\nB:\n  order: 1\n",
            b"A:\n  order: 4294967296\nB:\n  order: 1\n",
            b"A:\n  order: 2\nB:\n  order: 1\n  extra: 1\n",
            b"A:\n  order: 2\nB:\n  order: *alias\n",
            b"---\nA:\n  order: 2\nB:\n  order: 1\n",
            b"A:\n  order: 2\nB:\n\torder: 1\n",
            b"A:\n  order: 2\nB:\n  order: 1\n\xff",
        )
        for raw in cases:
            with self.subTest(raw=raw):
                index.write_bytes(raw)
                result = inspect_folder_memory_card(self.card)
                self.assertEqual([entry.name for entry in result.saves[0].files], ["A", "B"])
                self.assertTrue(any("host-name order" in d and "'SAVE'" in d for d in result.diagnostics))
                self.assertEqual(index.read_bytes(), raw)

    def test_root_index_does_not_order_directories_and_reports_bad_yaml(self):
        for name in ("A", "B"):
            (self.card / name).mkdir()
        index = self.card / "_pcsx2_index"
        index.write_text("A:\n  order: 9\nB:\n  order: 1\n")
        result = inspect_folder_memory_card(self.card)
        self.assertEqual([save.name for save in result.saves], ["A", "B"])
        self.assertEqual(len(result.diagnostics), 1)

        index.write_text("A: [malformed\n")
        result = inspect_folder_memory_card(self.card)
        self.assertEqual([save.name for save in result.saves], ["A", "B"])
        self.assertTrue(any("'.'" in item and "host-name order" in item for item in result.diagnostics))

    def test_numeric_and_non_ascii_index_keys_fall_back_without_rejecting_files(self):
        save = self.card / "SAVE"
        save.mkdir()
        (save / "Z").write_bytes(b"z")
        for name in ("123", "CAFÉ"):
            with self.subTest(name=name):
                path = save / name
                path.write_bytes(b"x")
                raw = f"{name}:\n  order: 2\nZ:\n  order: 1\n".encode("utf-8")
                index = save / "_pcsx2_index"
                index.write_bytes(raw)
                result = inspect_folder_memory_card(self.card)
                self.assertEqual([item.name for item in result.saves[0].files], [name, "Z"])
                self.assertTrue(any("'SAVE'" in d and "host-name order" in d for d in result.diagnostics))
                self.assertEqual(index.read_bytes(), raw)
                path.unlink()

    def test_index_presence_withholds_host_times_but_not_binary_metadata_times(self):
        save = self.card / "SAVE"
        save.mkdir()
        (save / "A").write_bytes(b"a")
        (save / "B").write_bytes(b"b")
        (save / "_pcsx2_meta").mkdir()
        (save / "_pcsx2_meta" / "A").write_bytes(_entry("A", mode=0x8497, length=1))
        root_index = self.card / "_pcsx2_index"
        index = save / "_pcsx2_index"
        no_index = inspect_folder_memory_card(self.card)
        self.assertIsNotNone(no_index.saves[0].modified_at)
        self.assertIsNotNone(no_index.saves[0].files[1].modified_at)

        for raw in (
            b"A:\n  order: 1\nB:\n  order: 2\n",
            b"A:\n  order: 1\n",
            b"A: {order: 1}\n",
        ):
            with self.subTest(raw=raw):
                root_index.write_bytes(raw)
                index.write_bytes(raw)
                result = inspect_folder_memory_card(self.card)
                item = result.saves[0]
                files = {entry.name: entry for entry in item.files}
                self.assertIsNone(item.created_at)
                self.assertIsNone(item.modified_at)
                self.assertIsNone(files["B"].created_at)
                self.assertIsNone(files["B"].modified_at)
                self.assertEqual(files["A"].created_at.year, 2020)
                self.assertEqual(files["A"].modified_at.year, 2021)
                self.assertIn("including unsupported or incomplete indexes", result.diagnostics[0])

    def test_index_order_does_not_bypass_orphan_file_metadata_rejection(self):
        save = self.card / "SAVE"
        save.mkdir()
        (save / "A").write_bytes(b"a")
        (save / "_pcsx2_meta").mkdir()
        (save / "_pcsx2_meta" / "MISSING").write_bytes(
            _entry("MISSING", mode=0x8497, length=1)
        )
        index = save / "_pcsx2_index"
        for raw in (None, b"A:\n  order: 1\n", b"A: {order: 1}\n"):
            with self.subTest(raw=raw):
                if raw is not None:
                    index.write_bytes(raw)
                with self.assertRaisesRegex(FolderMemoryCardError, "metadata with no corresponding"):
                    inspect_folder_memory_card(self.card)

    def test_index_symlink_and_oversized_index_remain_rejected(self):
        save = self.card / "SAVE"
        save.mkdir()
        index = save / "_pcsx2_index"
        outside = self.root / "outside-index"
        outside.write_text("A:\n  order: 1\n")
        try:
            index.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable")
        with self.assertRaisesRegex(FolderMemoryCardError, "linked"):
            inspect_folder_memory_card(self.card)
        index.unlink()
        with index.open("wb") as stream:
            stream.truncate(1024 * 1024 + 1)
        with self.assertRaisesRegex(FolderMemoryCardError, "too large"):
            inspect_folder_memory_card(self.card)


if __name__ == "__main__":
    unittest.main()

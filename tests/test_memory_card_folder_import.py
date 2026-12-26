import hashlib
import json
import os
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.memory_card_folder import (
    export_folder_save_directory,
    inspect_folder_memory_card,
)
from src.core.memory_card_folder_import import (
    FolderSaveImportPreview,
    FolderSaveImportResult,
    preview_folder_save_import,
    import_folder_save,
)
from src.core.memory_card_folder_write import FolderMemoryCardWriteError
from tests.test_memory_card_folder_write import _directory_entry, _superblock


def _folder_card(root, name, files, *, root_index=True):
    card = root / name
    card.mkdir()
    (card / "_pcsx2_superblock").write_bytes(_superblock())
    if root_index:
        entries = "".join(
            f"{save_name}:\n  order: {index}\n"
            for index, save_name in enumerate(files)
        )
        (card / "_pcsx2_index").write_bytes(
            f"$ROOT:\n  timeCreated: 1\n{entries}".encode("ascii")
        )
    for save_name, payload in files.items():
        save = card / save_name
        save.mkdir()
        (save / "_pcsx2_meta_directory").write_bytes(_directory_entry(save_name))
        (save / "DATA.BIN").write_bytes(payload)
        (save / "_pcsx2_index").write_bytes(b"DATA.BIN:\n  order: 4\n")
        metadata = bytearray(_directory_entry("DATA.BIN"))
        struct.pack_into("<I", metadata, 0, 0x8497)
        struct.pack_into("<I", metadata, 4, len(payload))
        struct.pack_into("<I", metadata, 32, 7)
        metadata_dir = save / "_pcsx2_meta"
        metadata_dir.mkdir()
        (metadata_dir / "DATA.BIN").write_bytes(metadata)
    return card


@unittest.skipIf(
    sys.platform == "darwin",
    "Folder-card save imports require a verified folder-card write backend.",
)
class FolderSaveImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source_card = _folder_card(
            self.root, "source-card", {"NEWSAVE": b"imported data"},
        )
        self.destination = _folder_card(
            self.root, "destination-card", {"OLDSAVE": b"keep me"},
        )
        self.exports = self.root / "exports"
        self.exports.mkdir()
        self.source = Path(export_folder_save_directory(
            self.source_card, "NEWSAVE", self.exports,
        ))

    def test_import_preserves_native_metadata_order_and_verified_backup(self):
        source_save = inspect_folder_memory_card(self.source_card).saves[0]
        original_index = (self.destination / "_pcsx2_index").read_bytes()
        preview = preview_folder_save_import(self.source, self.destination)
        self.assertIsInstance(preview, FolderSaveImportPreview)
        self.assertEqual(preview.directory_id, "NEWSAVE")
        self.assertEqual(preview.conflicts, ())

        result = import_folder_save(preview)

        self.assertIsInstance(result, FolderSaveImportResult)
        self.assertEqual(
            (self.destination / "_pcsx2_index").read_bytes(),
            original_index + b"NEWSAVE:\n  order: 1\n",
        )
        imported = next(
            save for save in inspect_folder_memory_card(self.destination).saves
            if save.name == "NEWSAVE"
        )
        self.assertEqual(imported.size_bytes, source_save.size_bytes)
        self.assertEqual(imported.mode, source_save.mode)
        self.assertEqual(imported.attributes, source_save.attributes)
        self.assertEqual(imported.created_at, source_save.created_at)
        self.assertEqual(imported.modified_at, source_save.modified_at)
        self.assertEqual(imported.files, source_save.files)
        native_file = next(item for item in imported.files if item.name == "DATA.BIN")
        self.assertIsNotNone(native_file.modified_at)
        self.assertEqual(
            int((self.destination / imported.source_relative_path / "DATA.BIN").stat().st_mtime),
            int(native_file.modified_at.timestamp()),
        )
        self.assertEqual(
            (self.destination / imported.source_relative_path / "DATA.BIN").read_bytes(),
            b"imported data",
        )
        self.assertTrue((Path(result.verified_backup) / "manifest.json").is_file())
        backup_card = Path(result.verified_backup) / "card"
        self.assertTrue((backup_card / "OLDSAVE" / "DATA.BIN").is_file())
        self.assertFalse((backup_card / "NEWSAVE").exists())
        journal = json.loads(Path(result.journal_path).read_text(encoding="utf-8"))
        self.assertEqual(journal["status"], "verified")
        self.assertEqual(journal["tree_sha256"], result.tree_sha256)

    def test_never_overwrites_an_existing_save(self):
        _folder_card(self.root, "collision-card", {"NEWSAVE": b"original"})
        collision = self.root / "collision-card"
        before = (collision / "NEWSAVE" / "DATA.BIN").read_bytes()
        preview = preview_folder_save_import(self.source, collision)
        self.assertTrue(preview.conflicts)
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "never overwrite"):
            import_folder_save(preview)
        self.assertEqual((collision / "NEWSAVE" / "DATA.BIN").read_bytes(), before)

    def test_destination_change_after_preview_aborts_without_import(self):
        preview = preview_folder_save_import(self.source, self.destination)
        (self.destination / "OLDSAVE" / "DATA.BIN").write_bytes(b"external change")
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "changed after preview"):
            import_folder_save(preview)
        self.assertFalse((self.destination / "NEWSAVE").exists())

    def test_import_without_existing_root_index_creates_native_ordering(self):
        (self.destination / "_pcsx2_index").unlink()
        preview = preview_folder_save_import(self.source, self.destination)
        result = import_folder_save(preview)
        self.assertEqual(
            (self.destination / "_pcsx2_index").read_bytes(),
            b"NEWSAVE:\n  order: 0\n",
        )
        self.assertTrue(Path(result.verified_backup).is_dir())

    def test_unsupported_root_index_is_refused_before_any_write(self):
        (self.destination / "_pcsx2_index").write_bytes(b"invalid: [yaml")
        before = (self.destination / "_pcsx2_index").read_bytes()
        with self.assertRaises(FolderMemoryCardWriteError):
            preview_folder_save_import(self.source, self.destination)
        self.assertEqual((self.destination / "_pcsx2_index").read_bytes(), before)
        self.assertFalse((self.destination / "NEWSAVE").exists())

    def test_index_failure_rolls_back_published_save_and_retains_backup(self):
        original_index = (self.destination / "_pcsx2_index").read_bytes()
        preview = preview_folder_save_import(self.source, self.destination)
        with patch(
            "src.core.memory_card_folder_import.FolderCardIndexTransaction.replace_index",
            side_effect=OSError("injected index installation failure"),
        ):
            with self.assertRaisesRegex(FolderMemoryCardWriteError, "Live save was rolled back"):
                import_folder_save(preview)
        self.assertEqual((self.destination / "_pcsx2_index").read_bytes(), original_index)
        self.assertFalse((self.destination / "NEWSAVE").exists())
        recoveries = list(self.root.glob(".destination-card-folder-import-*"))
        self.assertEqual(len(recoveries), 1)
        self.assertTrue((recoveries[0] / "verified-backup" / "manifest.json").is_file())
        states = (recoveries[0] / "states.jsonl").read_text(encoding="utf-8")
        self.assertIn('"status":"rolled_back"', states)

    def test_cancellation_after_staging_keeps_backup_without_publishing(self):
        preview = preview_folder_save_import(self.source, self.destination)
        cancelled = threading.Event()

        def progress(_done, _total, message):
            if message.startswith("Staging "):
                cancelled.set()

        with self.assertRaisesRegex(FolderMemoryCardWriteError, "cancelled"):
            import_folder_save(
                preview, progress=progress, cancel=cancelled.is_set,
            )
        self.assertFalse((self.destination / "NEWSAVE").exists())
        recoveries = list(self.root.glob(".destination-card-folder-import-*"))
        self.assertEqual(len(recoveries), 1)
        self.assertTrue((recoveries[0] / "verified-backup" / "manifest.json").is_file())
        states = (recoveries[0] / "states.jsonl").read_text(encoding="utf-8")
        self.assertNotIn('"status":"save_published"', states)

    def test_supported_psu_package_uses_the_same_native_import_path(self):
        from tests.test_memory_card_psu import _package

        package = self.root / "supported.psu"
        package.write_bytes(_package([(b"DATA.BIN", b"package payload")]))
        preview = preview_folder_save_import(package, self.destination)
        self.assertEqual(preview.package_format, "psu")
        self.assertEqual(preview.directory_id, "BESLES-TEST")
        result = import_folder_save(preview)
        imported = next(
            save for save in inspect_folder_memory_card(self.destination).saves
            if save.name == "BESLES-TEST"
        )
        self.assertEqual(
            (self.destination / imported.source_relative_path / "DATA.BIN").read_bytes(),
            b"package payload",
        )
        self.assertTrue(Path(result.verified_backup).is_dir())


if __name__ == "__main__":
    unittest.main()

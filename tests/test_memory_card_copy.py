import hashlib
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from mymc_py.builder import build_card

from src.core.memory_card import (
    create_formatted_memcard,
    preview_extracted_save_import,
)
from src.core.memory_card_backend import inspect_memory_card
from src.core.memory_card_copy import (
    MemoryCardCopyError,
    copy_single_save,
    prepare_single_save_copy,
)
from src.core.memory_card_folder import inspect_folder_memory_card
from src.core.memory_card_folder_backup import preview_folder_card_backup
from src.core.memory_card_folder_import import FolderSaveImportResult
from tests.test_memory_card_folder_import import _folder_card
from tests.test_memory_card_folder_write import _directory_entry


def _add_folder_card_file(card, save_name, name, data, order):
    save = card / save_name
    (save / name).write_bytes(data)
    metadata = bytearray(_directory_entry(name))
    from struct import pack_into
    pack_into("<I", metadata, 0, 0x8497)
    pack_into("<I", metadata, 4, len(data))
    pack_into("<I", metadata, 32, 7)
    (save / "_pcsx2_meta" / name).write_bytes(metadata)
    index = save / "_pcsx2_index"
    index.write_bytes(index.read_bytes() + f"{name}:\n  order: {order}\n".encode("ascii"))


class MemoryCardCopyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.staging = self.root / "staging"
        self.staging.mkdir()
        saves = self.root / "source-saves"
        save = saves / "BESLES-COPY00001"
        save.mkdir(parents=True)
        (save / "icon.sys").write_bytes(b"PS2D" + b"\0" * 1020)
        (save / "SAVE.BIN").write_bytes(b"save contents" * 300)
        self.source = self.root / "source.ps2"
        build_card(str(saves), str(self.source), size_mb=8)
        self.destination = self.root / "destination.ps2"
        create_formatted_memcard(str(self.destination), 8)

    def _prepare(self):
        return prepare_single_save_copy(
            str(self.source),
            "BESLES-COPY00001",
            str(self.destination),
            str(self.staging),
        )

    def test_copy_preserves_source_and_imports_only_selected_save(self):
        source_before = hashlib.sha256(self.source.read_bytes()).digest()
        destination_before = self.destination.read_bytes()

        preview = self._prepare()
        self.assertEqual(preview.import_preview.directory_id, "BESLES-COPY00001")
        self.assertFalse(preview.import_preview.replaces_existing)
        backup = Path(copy_single_save(preview))

        self.assertEqual(hashlib.sha256(self.source.read_bytes()).digest(), source_before)
        self.assertEqual(backup.read_bytes(), destination_before)
        copied, = inspect_memory_card(self.destination).saves
        self.assertEqual(copied.dir_name, "BESLES-COPY00001")
        self.assertEqual({item.name for item in copied.files}, {"icon.sys", "SAVE.BIN"})

    def test_rejects_same_card_and_hard_link(self):
        with self.assertRaisesRegex(MemoryCardCopyError, "same card"):
            prepare_single_save_copy(
                str(self.source),
                "BESLES-COPY00001",
                str(self.source),
                str(self.staging),
            )

        linked_card = self.root / "source-hardlink.ps2"
        linked_card.hardlink_to(self.source)
        with self.assertRaisesRegex(MemoryCardCopyError, "same card"):
            prepare_single_save_copy(
                str(self.source),
                "BESLES-COPY00001",
                str(linked_card),
                str(self.staging),
            )

    def test_rejects_card_or_export_changes_after_preview(self):
        preview = self._prepare()
        with self.destination.open("ab") as card:
            card.write(b"changed")
        with self.assertRaisesRegex(MemoryCardCopyError, "changed after"):
            copy_single_save(preview)

    def test_rejects_source_changes_after_preview(self):
        preview = self._prepare()
        with self.source.open("r+b") as card:
            card.seek(0)
            card.write(b"changed")
        with self.assertRaisesRegex(MemoryCardCopyError, "changed after"):
            copy_single_save(preview)

    def test_rejects_export_changes_after_preview(self):
        preview = self._prepare()
        (Path(preview.exported_directory) / "SAVE.BIN").write_bytes(b"changed")
        with self.assertRaisesRegex(MemoryCardCopyError, "Exported save changed"):
            copy_single_save(preview)

    def test_requires_explicit_replacement_confirmation(self):
        self.destination.write_bytes(self.source.read_bytes())
        original = self.destination.read_bytes()
        preview = self._prepare()
        self.assertTrue(preview.import_preview.replaces_existing)

        with self.assertRaisesRegex(MemoryCardCopyError, "explicitly confirm"):
            copy_single_save(preview)
        self.assertEqual(self.destination.read_bytes(), original)

        copy_single_save(preview, replace_existing=True)
        self.assertEqual(
            [save.dir_name for save in inspect_memory_card(self.destination).saves],
            ["BESLES-COPY00001"],
        )

    def test_rejects_insufficient_capacity_before_import(self):
        def no_free_space(*args, **kwargs):
            return replace(preview_extracted_save_import(*args, **kwargs), free_bytes=0)

        with patch(
            "src.core.memory_card_copy.preview_extracted_save_import",
            side_effect=no_free_space,
        ):
            preview = self._prepare()
            with self.assertRaisesRegex(MemoryCardCopyError, "not have enough free space"):
                copy_single_save(preview)

    @unittest.skipIf(
        sys.platform == "darwin",
        "No verified folder-card transaction backend exists on macOS.",
    )
    def test_image_to_folder_copy_keeps_image_source_unchanged(self):
        destination = _folder_card(
            self.root, "folder-destination", {"OLDSAVE": b"existing"},
        )
        source_before = hashlib.sha256(self.source.read_bytes()).digest()
        existing_before = (destination / "OLDSAVE" / "DATA.BIN").read_bytes()

        preview = prepare_single_save_copy(
            str(self.source), "BESLES-COPY00001", str(destination), str(self.staging),
        )
        self.assertEqual(preview.source_kind, "image")
        self.assertEqual(preview.destination_kind, "folder")
        result = copy_single_save(preview)

        self.assertIsInstance(result, FolderSaveImportResult)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).digest(), source_before)
        self.assertEqual(
            (destination / "OLDSAVE" / "DATA.BIN").read_bytes(), existing_before,
        )
        copied = next(
            item for item in inspect_folder_memory_card(destination).saves
            if item.name == "BESLES-COPY00001"
        )
        self.assertEqual(
            (destination / copied.source_relative_path / "SAVE.BIN").read_bytes(),
            b"save contents" * 300,
        )

    @unittest.skipIf(
        sys.platform == "darwin",
        "No verified folder-card transaction backend exists on macOS.",
    )
    def test_folder_to_image_copy_preserves_source_and_save_metadata(self):
        source = _folder_card(
            self.root, "folder-source", {"SAVE": b"folder save"},
        )
        _add_folder_card_file(source, "SAVE", "ICON.SYS", b"icon", 1)
        destination = self.root / "folder-to-image.ps2"
        create_formatted_memcard(str(destination), 8)
        source_before = preview_folder_card_backup(source)

        preview = prepare_single_save_copy(
            str(source), "SAVE", str(destination), str(self.staging),
        )
        self.assertEqual(preview.source_kind, "folder")
        self.assertEqual(preview.destination_kind, "image")
        backup = Path(copy_single_save(preview))

        copied = next(
            item for item in inspect_memory_card(destination).saves
            if item.dir_name == "SAVE"
        )
        self.assertEqual({item.name for item in copied.files}, {"DATA.BIN", "ICON.SYS"})
        self.assertNotEqual(
            hashlib.sha256(destination.read_bytes()).digest(),
            hashlib.sha256(backup.read_bytes()).digest(),
        )
        self.assertEqual(preview_folder_card_backup(source), source_before)
        self.assertEqual(
            (source / "SAVE" / "DATA.BIN").read_bytes(), b"folder save",
        )

    @unittest.skipIf(
        sys.platform == "darwin",
        "No verified folder-card transaction backend exists on macOS.",
    )
    def test_folder_to_folder_copy_preserves_file_index_order(self):
        source = _folder_card(
            self.root, "folder-source-order", {"SAVE": b"first"},
        )
        _add_folder_card_file(source, "SAVE", "ZFILE", b"z", 8)
        _add_folder_card_file(source, "SAVE", "AFILE", b"a", 0)
        destination = _folder_card(
            self.root, "folder-destination-order", {"OLDSAVE": b"keep"},
        )
        source_before = preview_folder_card_backup(source)

        preview = prepare_single_save_copy(
            str(source), "SAVE", str(destination), str(self.staging),
        )
        result = copy_single_save(preview)

        self.assertIsInstance(result, FolderSaveImportResult)
        copied = next(
            item for item in inspect_folder_memory_card(destination).saves
            if item.name == "SAVE"
        )
        self.assertEqual(
            [item.name for item in sorted(copied.files, key=lambda item: item.order)],
            ["AFILE", "DATA.BIN", "ZFILE"],
        )
        self.assertEqual(preview_folder_card_backup(source), source_before)

    @unittest.skipIf(
        sys.platform == "darwin",
        "No verified folder-card transaction backend exists on macOS.",
    )
    def test_folder_destination_conflict_is_previewed_and_never_overwritten(self):
        destination = _folder_card(
            self.root, "folder-conflict", {"BESLES-COPY00001": b"keep this"},
        )
        original = (destination / "BESLES-COPY00001" / "DATA.BIN").read_bytes()

        preview = prepare_single_save_copy(
            str(self.source),
            "BESLES-COPY00001",
            str(destination),
            str(self.staging),
        )
        self.assertTrue(preview.conflicts)
        with self.assertRaisesRegex(MemoryCardCopyError, "never overwrite"):
            copy_single_save(preview)
        self.assertEqual(
            (destination / "BESLES-COPY00001" / "DATA.BIN").read_bytes(),
            original,
        )

    @unittest.skipUnless(
        sys.platform == "darwin",
        "This safety-refusal check is specific to unsupported macOS transactions.",
    )
    def test_folder_card_copy_refuses_without_changing_destination(self):
        destination = _folder_card(
            self.root, "unsupported-folder-destination", {"OLDSAVE": b"keep"},
        )
        before = {
            path.relative_to(destination).as_posix(): path.read_bytes()
            for path in destination.rglob("*") if path.is_file()
        }

        with self.assertRaisesRegex(
            MemoryCardCopyError, "No verified folder-card transaction backend",
        ):
            prepare_single_save_copy(
                str(self.source), "BESLES-COPY00001",
                str(destination), str(self.staging),
            )

        after = {
            path.relative_to(destination).as_posix(): path.read_bytes()
            for path in destination.rglob("*") if path.is_file()
        }
        self.assertEqual(after, before)


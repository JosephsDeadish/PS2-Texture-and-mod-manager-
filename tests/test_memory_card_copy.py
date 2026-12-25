import hashlib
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


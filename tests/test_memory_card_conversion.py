import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from mymc_py.builder import build_card

from src.core.memory_card_backend import inspect_memory_card
from src.core.memory_card_conversion import (
    CardConversionError, convert_card, convert_image_to_folder,
    prepare_card_conversion, prepare_image_to_folder,
)
from src.core.memory_card_folder import inspect_folder_memory_card
from tests.test_memory_card_folder import _superblock
from tests.test_memory_card_folder_import import _folder_card


class CardConversionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def card(self, name, save):
        directory = self.root / (name + "-saves") / save
        directory.mkdir(parents=True)
        (directory / "DATA").write_bytes(save.encode() * 300)
        card = self.root / (name + ".ps2")
        build_card(str(directory.parent), str(card), size_mb=8)
        return card

    def test_create_resized_merge_with_originals_and_recovery(self):
        first = self.card("one", "SAVE1")
        second = self.card("two", "SAVE2")
        hashes = [hashlib.sha256(path.read_bytes()).digest() for path in (first, second)]
        target = self.root / "merged.ps2"
        preview = prepare_card_conversion((first, second), target, 16)
        self.assertEqual(preview.conflicts, ())
        self.assertFalse(target.exists())
        events = []
        self.assertEqual(convert_card(preview, confirm=True,
                                     progress=lambda item, done, total: events.append(done)),
                         str(target))
        self.assertEqual({save.dir_name for save in inspect_memory_card(target).saves},
                         {"SAVE1", "SAVE2"})
        self.assertEqual(inspect_memory_card(target).physical_capacity_bytes, 16 * 1024 * 1024)
        self.assertEqual(hashes, [hashlib.sha256(path.read_bytes()).digest()
                                  for path in (first, second)])
        self.assertEqual(events, [1, 2])
        self.assertTrue((Path(preview.recovery_directory) / "backups").is_dir())

    def test_conflicts_destination_race_and_changed_source_refuse(self):
        first = self.card("one", "SAVE")
        second = self.card("two", "SAVE")
        dest = self.root / "conflict.ps2"
        conflict = prepare_card_conversion((first, second), dest, 8)
        self.assertEqual(conflict.conflicts, ("save",))
        with self.assertRaises(CardConversionError):
            convert_card(conflict, confirm=True)
        self.assertFalse(dest.exists())

        preview = prepare_card_conversion((first,), dest, 8)
        dest.write_bytes(b"keep")
        with self.assertRaises(CardConversionError):
            convert_card(preview, confirm=True)
        self.assertEqual(dest.read_bytes(), b"keep")
        self.assertTrue(Path(preview.recovery_directory).is_dir())

        changed_target = self.root / "changed.ps2"
        changed = prepare_card_conversion((first,), changed_target, 8)
        with first.open("r+b") as stream:
            stream.seek(-1, 2)
            stream.write(b"\x00")
        with self.assertRaises(CardConversionError):
            convert_card(changed, confirm=True)
        self.assertFalse(changed_target.exists())

    def test_cancel_retains_recovery_and_never_publishes(self):
        card = self.card("one", "SAVE")
        target = self.root / "out.ps2"
        preview = prepare_card_conversion((card,), target, 8)
        with self.assertRaises(CardConversionError):
            convert_card(preview, confirm=True, cancel=lambda: True)
        self.assertFalse(target.exists())
        self.assertTrue(Path(preview.staged_card).exists())

    def test_folder_source_reconstructed_as_image_without_modifying_source(self):
        source = self.root / "folder-card"
        source.mkdir()
        (source / "_pcsx2_superblock").write_bytes(_superblock())
        save = source / "SAVE"
        save.mkdir()
        (save / "DATA").write_bytes(b"folder save")
        for path in (save / "DATA", save, source / "_pcsx2_superblock", source):
            os.utime(path, (1_700_000_000, 1_700_000_000))
        target = self.root / "folder-image.ps2"
        preview = prepare_card_conversion((source,), target, 8)
        self.assertEqual(preview.sources[0].kind, "folder")
        convert_card(preview, confirm=True)
        self.assertEqual([item.dir_name for item in inspect_memory_card(target).saves], ["SAVE"])
        self.assertEqual((save / "DATA").read_bytes(), b"folder save")

    def test_multiple_folder_sources_merge_into_one_image_without_modifying_sources(self):
        sources = []
        source_hashes = []
        for index, name in enumerate(("FIRST", "SECOND")):
            source = self.root / f"folder-{index}"
            source.mkdir()
            (source / "_pcsx2_superblock").write_bytes(_superblock())
            save = source / name
            save.mkdir()
            (save / "DATA").write_bytes((name.encode()) * 100)
            for path in (save / "DATA", save, source / "_pcsx2_superblock", source):
                os.utime(path, (1_700_000_000, 1_700_000_000))
            sources.append(source)
            source_hashes.append(hashlib.sha256(
                (source / "_pcsx2_superblock").read_bytes()
                + (save / "DATA").read_bytes()
            ).digest())

        target = self.root / "multi-folder-image.ps2"
        preview = prepare_card_conversion(tuple(sources), target, 8)
        self.assertEqual([item.kind for item in preview.sources], ["folder", "folder"])
        self.assertEqual(preview.conflicts, ())
        convert_card(preview, confirm=True)

        self.assertEqual(
            {save.dir_name for save in inspect_memory_card(target).saves},
            {"FIRST", "SECOND"},
        )
        self.assertEqual(source_hashes, [
            hashlib.sha256(
                (source / "_pcsx2_superblock").read_bytes()
                + (source / name / "DATA").read_bytes()
            ).digest()
            for source, name in zip(sources, ("FIRST", "SECOND"))
        ])

        duplicates = []
        for index in range(2):
            source = self.root / f"duplicate-folder-{index}"
            source.mkdir()
            (source / "_pcsx2_superblock").write_bytes(_superblock())
            save = source / "DUPLICATE"
            save.mkdir()
            (save / "DATA").write_bytes(bytes([index]) * 16)
            for path in (save / "DATA", save, source / "_pcsx2_superblock", source):
                os.utime(path, (1_700_000_000, 1_700_000_000))
            duplicates.append(source)
        blocked = prepare_card_conversion(
            tuple(duplicates), self.root / "duplicate-merge.ps2", 8,
        )
        self.assertEqual(blocked.conflicts, ("duplicate",))
        with self.assertRaises(CardConversionError):
            convert_card(blocked, confirm=True)
        self.assertFalse((self.root / "duplicate-merge.ps2").exists())

    def test_image_saves_import_into_formatted_folder_card_with_verified_backups(self):
        source = self.card("image-source", "NEWSAVE")
        source_bytes = hashlib.sha256(source.read_bytes()).digest()
        destination = self.root / "folder-destination"
        destination.mkdir()
        (destination / "_pcsx2_superblock").write_bytes(_superblock())

        preview = prepare_image_to_folder(source, destination)
        self.assertEqual(preview.conflicts, ())
        self.assertEqual(preview.items[0].save_name, "NEWSAVE")
        self.assertFalse((destination / "NEWSAVE").exists())

        result = convert_image_to_folder(preview, confirm=True)

        self.assertEqual(result.outcome, "completed")
        self.assertEqual([item.status for item in result.items], ["imported"])
        self.assertTrue(Path(result.items[0].verified_backup, "manifest.json").is_file())
        self.assertTrue(Path(result.items[0].recovery_directory, "result.json").is_file())
        folder_save = next(
            save for save in inspect_folder_memory_card(destination).saves
            if save.name == "NEWSAVE"
        )
        self.assertEqual(folder_save.files[0].size_bytes, 2100)
        self.assertEqual(
            hashlib.sha256(source.read_bytes()).digest(), source_bytes,
        )

    def test_folder_conversion_requires_explicit_conflict_skip_and_preserves_existing_save(self):
        source = self.card("image-source", "NEWSAVE")
        destination = _folder_card(
            self.root, "folder-destination", {"NEWSAVE": b"existing save"},
        )
        existing = (destination / "NEWSAVE" / "DATA.BIN").read_bytes()
        preview = prepare_image_to_folder(source, destination)
        self.assertEqual(preview.conflicts, ("NEWSAVE",))
        with self.assertRaisesRegex(CardConversionError, "explicitly skipping"):
            convert_image_to_folder(preview, confirm=True)

        result = convert_image_to_folder(
            preview, confirm=True, skip_save_names=preview.conflicts,
        )

        self.assertEqual(result.outcome, "partial")
        self.assertEqual([item.status for item in result.items], ["skipped"])
        self.assertEqual((destination / "NEWSAVE" / "DATA.BIN").read_bytes(), existing)

    def test_folder_conversion_cancellation_and_changed_destination_fail_closed(self):
        source = self.card("image-source", "NEWSAVE")
        destination = self.root / "folder-destination"
        destination.mkdir()
        (destination / "_pcsx2_superblock").write_bytes(_superblock())
        preview = prepare_image_to_folder(source, destination)

        cancelled = convert_image_to_folder(
            preview, confirm=True, cancel=lambda: True,
        )
        self.assertEqual(cancelled.outcome, "cancelled")
        self.assertFalse((destination / "NEWSAVE").exists())

        changed_preview = prepare_image_to_folder(source, destination)
        (destination / "external-change").write_bytes(b"unexpected")
        with self.assertRaisesRegex(CardConversionError, "Destination changed"):
            convert_image_to_folder(changed_preview, confirm=True)
        self.assertFalse((destination / "NEWSAVE").exists())

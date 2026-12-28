import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from mymc_py.builder import build_card

from src.core.memory_card_backend import inspect_memory_card
from src.core.memory_card_conversion import (
    CardConversionError, convert_card, prepare_card_conversion,
)
from tests.test_memory_card_folder import _superblock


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

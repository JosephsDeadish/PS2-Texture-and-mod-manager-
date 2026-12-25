"""Creation of PCSX2's unformatted folder-card representation."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.core import memory_card_folder_create as creator
from src.core.memory_card_folder import FolderMemoryCardError, inspect_folder_memory_card
from src.core.memory_card import discover_memcards
from src.models.mod import AppConfig


@unittest.skipUnless(os.name == "nt" or __import__("sys").platform.startswith("linux"),
                     "No supported filesystem backend")
class FolderCardCreationTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.card = self.root / "Card.ps2"

    def test_native_unformatted_card_and_discovery_diagnostic(self):
        self.assertEqual(creator.create_folder_memory_card(self.card), str(self.card))
        self.assertEqual([p.name for p in self.card.iterdir()], ["_pcsx2_superblock"])
        self.assertEqual((self.card / "_pcsx2_superblock").read_bytes(), b"")
        with self.assertRaisesRegex(FolderMemoryCardError, "unformatted.*PCSX2"):
            inspect_folder_memory_card(self.card)
        with patch("src.core.pcsx2_layout.find_pcsx2_config_dirs", return_value=[]):
            discovery = discover_memcards(AppConfig(memcards_path=str(self.root)))
        self.assertNotIn(str(self.card), discovery.cards)
        self.assertTrue(any("unformatted" in item.diagnostic for item in discovery.directories))

    def test_existing_file_directory_and_dangling_link_are_preserved(self):
        for kind in ("file", "directory", "link"):
            with self.subTest(kind=kind):
                path = self.root / (kind + ".ps2")
                if kind == "file":
                    path.write_bytes(b"keep")
                elif kind == "directory":
                    path.mkdir()
                    (path / "keep").write_bytes(b"keep")
                else:
                    try:
                        path.symlink_to(self.root / "missing", target_is_directory=True)
                    except OSError:
                        continue
                with self.assertRaises(creator.FolderCardCreationError):
                    creator.create_folder_memory_card(path)
                if kind == "file":
                    self.assertEqual(path.read_bytes(), b"keep")
                elif kind == "directory":
                    self.assertEqual((path / "keep").read_bytes(), b"keep")
                else:
                    self.assertTrue(path.is_symlink())

    def test_no_capacity_argument_or_fabricated_metadata(self):
        with self.assertRaises(TypeError):
            creator.create_folder_memory_card(self.card, size_mb=64)
        self.assertFalse(self.card.exists())

    def test_invalid_names_and_linked_parent_are_rejected(self):
        for name in ("CON.ps2", "bad:name.ps2", "card.PS2", ".ps2"):
            with self.subTest(name=name), self.assertRaises(creator.FolderCardCreationError):
                creator.create_folder_memory_card(self.root / name)
        target = self.root / "target"
        target.mkdir()
        link = self.root / "linked"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            return
        with self.assertRaises(creator.FolderCardCreationError):
            creator.create_folder_memory_card(link / "Card.ps2")
        self.assertEqual(list(target.iterdir()), [])

    def test_external_change_to_staging_aborts_and_is_retained(self):
        backend = creator._WindowsBackend if os.name == "nt" else creator._LinuxBackend
        original = backend.create_exclusive

        def mutate(instance, directory, name, data):
            result = original(instance, directory, name, data)
            stage = next(self.root.glob(".folder-card-create-*"))
            (stage / "external").write_bytes(b"keep")
            return result

        with patch.object(backend, "create_exclusive", mutate):
            with self.assertRaisesRegex(creator.FolderCardCreationError, "changed externally"):
                creator.create_folder_memory_card(self.card)
        self.assertFalse(self.card.exists())
        self.assertEqual(next(self.root.glob(".folder-card-create-*/external")).read_bytes(), b"keep")

    def test_racing_destination_is_not_replaced(self):
        backend = creator._WindowsBackend if os.name == "nt" else creator._LinuxBackend
        original = backend.move_noreplace

        def race(instance, *args, **kwargs):
            self.card.mkdir()
            (self.card / "keep").write_bytes(b"external")
            return original(instance, *args, **kwargs)

        with patch.object(backend, "move_noreplace", race):
            with self.assertRaises(creator.FolderCardCreationError):
                creator.create_folder_memory_card(self.card)
        self.assertEqual((self.card / "keep").read_bytes(), b"external")
        self.assertTrue(list(self.root.glob(".folder-card-create-*")))

    def test_mutation_immediately_before_publish_is_detected(self):
        original = creator._assert_contents
        checks = 0

        def mutate(*args):
            nonlocal checks
            checks += 1
            if checks == 2:
                (next(self.root.glob(".folder-card-create-*")) / "external").write_bytes(b"keep")
            return original(*args)

        with patch.object(creator, "_assert_contents", side_effect=mutate):
            with self.assertRaisesRegex(creator.FolderCardCreationError, "changed externally"):
                creator.create_folder_memory_card(self.card)
        self.assertFalse(self.card.exists())
        self.assertEqual(next(self.root.glob(".folder-card-create-*/external")).read_bytes(), b"keep")

    def test_mutation_during_publish_is_retained_and_reported(self):
        backend = creator._WindowsBackend if os.name == "nt" else creator._LinuxBackend
        original = backend.move_noreplace

        def mutate(instance, source, *args, **kwargs):
            result = original(instance, source, *args, **kwargs)
            (self.card / "external").write_bytes(b"keep")
            return result

        with patch.object(backend, "move_noreplace", mutate):
            with self.assertRaisesRegex(creator.FolderCardCreationError, "inspect it before retrying"):
                creator.create_folder_memory_card(self.card)
        self.assertEqual((self.card / "external").read_bytes(), b"keep")

    def test_failure_after_publish_reports_uncertainty_and_preserves_card(self):
        backend = creator._WindowsBackend if os.name == "nt" else creator._LinuxBackend
        original = backend.flush_directory
        calls = 0

        def fail_last(directory):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("sync failure")
            return original(directory)

        with patch.object(backend, "flush_directory", side_effect=fail_last):
            with self.assertRaisesRegex(creator.FolderCardCreationError, "inspect it before retrying"):
                creator.create_folder_memory_card(self.card)
        self.assertEqual((self.card / "_pcsx2_superblock").read_bytes(), b"")

    def test_file_creation_failure_retains_staging_without_publishing(self):
        backend = creator._WindowsBackend if os.name == "nt" else creator._LinuxBackend
        with patch.object(backend, "create_exclusive", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(creator.FolderCardCreationError, "disk full"):
                creator.create_folder_memory_card(self.card)
        self.assertFalse(self.card.exists())
        self.assertEqual(len(list(self.root.glob(".folder-card-create-*"))), 1)

    @unittest.skipIf(os.name == "nt", "Windows prevents renaming the open directory")
    def test_parent_replaced_during_staging_does_not_publish_to_replacement(self):
        original = creator._LinuxBackend.flush_directory
        moved = self.root.with_name(self.root.name + "-moved")
        self.addCleanup(lambda: moved.rename(self.root) if moved.exists() else None)
        calls = 0

        def move_parent(directory):
            nonlocal calls
            calls += 1
            original(directory)
            if calls == 1:
                self.root.rename(moved)
                self.root.mkdir()

        with patch.object(creator._LinuxBackend, "flush_directory", side_effect=move_parent):
            with self.assertRaisesRegex(creator.FolderCardCreationError, "changed"):
                creator.create_folder_memory_card(self.card)
        self.assertFalse(self.card.exists())
        self.assertTrue(list(moved.glob(".folder-card-create-*")))
        self.root.rmdir()


if __name__ == "__main__":
    unittest.main()

import hashlib
import os
import shutil
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from mymc_py.builder import build_card

from src.core.memory_card import create_formatted_memcard
from src.core.memory_card_backend import inspect_memory_card
from src.core.memory_card_batch_copy import copy_batch, prepare_batch_copy
from src.core.memory_card_copy import MemoryCardCopyError
from src.core.memory_card_folder import inspect_folder_memory_card
from tests.test_memory_card_folder import _superblock


NAMES = ("BESLES-BATCH0001", "BESLES-BATCH0002")


class BatchCopyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path.cwd() / (".batch-copy-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.staging = self.root / "staging"
        self.staging.mkdir()
        saves = self.root / "saves"
        for index, name in enumerate(NAMES):
            folder = saves / name
            folder.mkdir(parents=True)
            (folder / "icon.sys").write_bytes(b"PS2D" + b"\0" * 1020)
            (folder / "DATA").write_bytes(bytes([index + 1]) * 3000)
        self.source = self.root / "source.ps2"
        self.target = self.root / "target.ps2"
        build_card(str(saves), str(self.source), size_mb=8)
        create_formatted_memcard(str(self.target), 8)

    def prepare(self):
        return prepare_batch_copy(self.source, NAMES, self.target, self.staging)

    def test_copies_in_order_with_incremental_backups_and_progress(self):
        source_hash = hashlib.sha256(self.source.read_bytes()).digest()
        target_before = self.target.read_bytes()
        preview = self.prepare()
        self.assertEqual(preview.initial_free_bytes, preview.items[0].import_preview.free_bytes)
        self.assertGreater(preview.estimated_new_bytes, 0)
        events = []
        result = copy_batch(preview, confirm=True, progress=lambda item, done, total:
                            events.append((item.status, done, total)))
        self.assertEqual([item.status for item in result.items], ["copied", "copied"], result.error)
        self.assertEqual(events, [("verifying", 1, 2), ("verifying", 2, 2)])
        self.assertEqual(Path(result.items[0].backup_path).read_bytes(), target_before)
        self.assertEqual([s.dir_name for s in inspect_memory_card(result.items[1].backup_path).saves],
                         [NAMES[0]])
        self.assertEqual({s.dir_name for s in inspect_memory_card(self.target).saves}, set(NAMES))
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).digest(), source_hash)

    def test_conflicts_require_per_save_authorization(self):
        self.target.write_bytes(self.source.read_bytes())
        preview = self.prepare()
        self.assertTrue(all(item.import_preview.replaces_existing for item in preview.items))
        result = copy_batch(preview, confirm=True, replace_save_names=[NAMES[1]])
        self.assertEqual([item.status for item in result.items], ["skipped", "copied"], result.error)
        with self.assertRaises(MemoryCardCopyError):
            copy_batch(preview, confirm=True, replace_save_names=["not-confirmed"])

    def test_cancel_between_saves(self):
        preview = self.prepare()
        calls = []

        def cancel():
            calls.append(1)
            return len(calls) == 2

        result = copy_batch(preview, confirm=True, is_cancelled=cancel)
        self.assertEqual([item.status for item in result.items], ["copied", "cancelled"], result.error)
        self.assertEqual(result.stop_reason, "cancelled")

    def test_destination_change_after_confirmation_prevents_any_copy(self):
        preview = self.prepare()
        with self.target.open("ab") as stream:
            stream.write(b"changed")
        result = copy_batch(preview, confirm=True)
        self.assertEqual(result.stop_reason, "changed")
        self.assertEqual([item.status for item in result.items], ["skipped", "skipped"])

    def test_changed_card_in_progress_stops_before_next_write(self):
        preview = self.prepare()

        def change_source(item, done, total):
            with self.source.open("ab") as stream:
                stream.write(b"changed")

        result = copy_batch(preview, confirm=True, progress=change_source)
        self.assertEqual([item.status for item in result.items], ["uncertain", "skipped"], result.error)
        self.assertEqual(result.stop_reason, "changed")
        self.assertTrue(Path(result.items[0].backup_path).is_file())
        self.assertEqual([s.dir_name for s in inspect_memory_card(self.target).saves], [NAMES[0]])

    def test_destination_change_in_progress_stops_before_next_write(self):
        preview = self.prepare()

        def change_target(item, done, total):
            with self.target.open("ab") as stream:
                stream.write(b"changed")

        result = copy_batch(preview, confirm=True, progress=change_target)
        self.assertEqual([item.status for item in result.items], ["uncertain", "skipped"])
        self.assertEqual(result.stop_reason, "changed")

    def _assert_final_progress_change(self, card):
        preview = self.prepare()

        def change_final(item, done, total):
            if done == total:
                with card.open("ab") as stream:
                    stream.write(b"changed")

        result = copy_batch(preview, confirm=True, progress=change_final)
        self.assertEqual([item.status for item in result.items], ["copied", "uncertain"])
        self.assertEqual(result.stop_reason, "changed")
        self.assertTrue(Path(result.items[-1].backup_path).is_file())

    def test_source_change_during_final_progress_reports_uncertain(self):
        self._assert_final_progress_change(self.source)

    def test_destination_change_during_final_progress_reports_uncertain(self):
        self._assert_final_progress_change(self.target)

    def test_progress_exception_after_mutation_reports_uncertain(self):
        preview = self.prepare()

        def mutate_and_fail(*args):
            with self.source.open("ab") as stream:
                stream.write(b"changed")
            raise RuntimeError("progress failed")

        result = copy_batch(preview, confirm=True, progress=mutate_and_fail)
        self.assertEqual([item.status for item in result.items], ["uncertain", "skipped"])
        self.assertEqual(result.stop_reason, "changed")
        self.assertIn("progress failed", result.error)

    def test_copied_save_is_rechecked_after_progress(self):
        from src.core.memory_card_operations import _selected_save

        preview = self.prepare()
        callback_called = False

        def progress(*args):
            nonlocal callback_called
            callback_called = True

        def check_save(*args):
            if callback_called:
                raise ValueError("save verification failed")
            return _selected_save(*args)

        with patch("src.core.memory_card_batch_copy._selected_save", side_effect=check_save):
            result = copy_batch(preview, confirm=True, progress=progress)
        self.assertEqual([item.status for item in result.items], ["uncertain", "skipped"])
        self.assertEqual(result.stop_reason, "changed")
        self.assertIn("save verification failed", result.error)

    def test_uncertain_write_stops_and_keeps_backup_if_postcheck_fails(self):
        preview = self.prepare()
        with patch("src.core.memory_card_batch_copy._contents", side_effect=ValueError("test")):
            result = copy_batch(preview, confirm=True)
        self.assertEqual([item.status for item in result.items], ["uncertain", "skipped"])
        self.assertTrue(Path(result.items[0].backup_path).is_file())
        self.assertEqual(result.stop_reason, "failure")

    def test_single_copy_exception_is_uncertain_and_stops(self):
        preview = self.prepare()
        with patch("src.core.memory_card_batch_copy.copy_single_save",
                   side_effect=OSError("write outcome unknown")) as single:
            result = copy_batch(preview, confirm=True)
        self.assertEqual([item.status for item in result.items], ["uncertain", "skipped"])
        self.assertIn("write outcome unknown", result.error)
        self.assertEqual(single.call_count, 1)

    def test_unverified_backup_stops_the_batch(self):
        from src.core.memory_card_copy import copy_single_save

        preview = self.prepare()

        def damage_backup(*args, **kwargs):
            backup = copy_single_save(*args, **kwargs)
            with Path(backup).open("ab") as stream:
                stream.write(b"changed")
            return backup

        with patch("src.core.memory_card_batch_copy.copy_single_save", side_effect=damage_backup):
            result = copy_batch(preview, confirm=True)
        self.assertEqual([item.status for item in result.items], ["uncertain", "skipped"])
        self.assertIn("backup", result.error.lower())
        self.assertTrue(result.items[0].backup_path)

    def test_progress_exception_stops_after_confirmed_copy(self):
        preview = self.prepare()

        def fail(*args):
            raise RuntimeError("progress failed")

        result = copy_batch(preview, confirm=True, progress=fail)
        self.assertEqual([item.status for item in result.items], ["copied", "skipped"])
        self.assertIn("progress failed", result.error)
        self.assertTrue(Path(result.items[0].backup_path).is_file())

    def test_changed_export_and_confirmation(self):
        preview = self.prepare()
        with self.assertRaises(MemoryCardCopyError):
            copy_batch(preview, confirm=False)
        (Path(preview.items[0].exported_directory) / "DATA").write_bytes(b"changed")
        result = copy_batch(preview, confirm=True)
        self.assertEqual(result.stop_reason, "failure")
        self.assertNotEqual(result.items[0].status, "copied")
        self.assertEqual(inspect_memory_card(self.target).saves, ())

    def test_capacity_is_rechecked_and_skip_is_truthful(self):
        preview = self.prepare()
        from src.core.memory_card import preview_extracted_save_import

        def full(*args):
            return replace(preview_extracted_save_import(*args), free_bytes=0)

        with patch("src.core.memory_card_batch_copy.preview_extracted_save_import", side_effect=full):
            result = copy_batch(preview, confirm=True)
        self.assertEqual([item.status for item in result.items], ["skipped", "skipped"])
        self.assertTrue(all("space" in item.error for item in result.items))
        self.assertEqual(inspect_memory_card(self.target).saves, ())

    def test_duplicate_names_and_same_card_rejected(self):
        with self.assertRaises(MemoryCardCopyError):
            prepare_batch_copy(self.source, [NAMES[0], NAMES[0].lower()], self.target, self.staging)
        with self.assertRaises(MemoryCardCopyError):
            prepare_batch_copy(self.source, NAMES, self.source, self.staging)

    def _folder_source(self):
        card = self.root / "folder-source.ps2"
        card.mkdir()
        (card / "_pcsx2_superblock").write_bytes(_superblock())
        save = card / "SAVE"
        save.mkdir()
        (save / "DATA").write_bytes(b"folder save contents" * 100)
        for path in sorted(card.rglob("*"), key=lambda item: len(item.parts), reverse=True):
            os.utime(path, (1_700_000_000, 1_700_000_000))
        os.utime(card, (1_700_000_000, 1_700_000_000))
        return card

    def test_folder_source_migrates_to_image_with_verified_backup(self):
        source = self._folder_source()
        original = inspect_folder_memory_card(source)
        preview = prepare_batch_copy(source, ("SAVE",), self.target, self.staging)
        self.assertEqual(preview.source_kind, "folder")
        self.assertEqual(preview.source_saves[0].name, "SAVE")
        result = copy_batch(preview, confirm=True)
        self.assertEqual([item.status for item in result.items], ["copied"], result.error)
        self.assertTrue(Path(result.items[0].backup_path).is_file())
        self.assertEqual({save.dir_name for save in inspect_memory_card(self.target).saves}, {"SAVE"})
        self.assertEqual(inspect_folder_memory_card(source), original)

    def test_folder_source_conflict_skips_and_external_change_aborts(self):
        source = self._folder_source()
        first = prepare_batch_copy(source, ("SAVE",), self.target, self.staging)
        copied = copy_batch(first, confirm=True)
        self.assertEqual(copied.items[0].status, "copied")

        staging = self.root / "second-staging"
        staging.mkdir()
        conflict = prepare_batch_copy(source, ("SAVE",), self.target, staging)
        skipped = copy_batch(conflict, confirm=True)
        self.assertEqual(skipped.items[0].status, "skipped")
        self.assertIn("Replacement not authorized", skipped.items[0].error)

        second_target = self.root / "second-target.ps2"
        create_formatted_memcard(str(second_target), 8)
        staging2 = self.root / "third-staging"
        staging2.mkdir()
        changed = prepare_batch_copy(source, ("SAVE",), second_target, staging2)
        (source / "SAVE" / "DATA").write_bytes(b"external change")
        refused = copy_batch(changed, confirm=True)
        self.assertIn(refused.stop_reason, ("changed", "failure"))
        self.assertEqual(inspect_memory_card(second_target).saves, ())


if __name__ == "__main__":
    unittest.main()

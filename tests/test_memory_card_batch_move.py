import json
import shutil
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from mymc_py.builder import build_card

from src.core.memory_card import MemoryCardError, create_formatted_memcard
from src.core.memory_card_backend import inspect_memory_card
from src.core import memory_card_batch_move as batch_move_module
from src.core.memory_card_batch_move import move_batch, prepare_batch_move
from src.core.memory_card_operations import _save_snapshots, move_single_save


NAMES = ("BESLES-MOVE0001", "BESLES-MOVE0002")


@unittest.skipIf(
    sys.platform == "darwin",
    "Batch moves require the verified image-card deletion backend.",
)
class BatchMoveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path.cwd() / (".batch-move-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.staging = self.root / "staging"
        self.staging.mkdir()
        saves = self.root / "source-saves"
        for index, name in enumerate((*NAMES, "BESLES-KEEP00001")):
            folder = saves / name
            folder.mkdir(parents=True)
            (folder / "DATA.BIN").write_bytes((name.encode() + bytes([index])) * 30)
        self.source = self.root / "source.ps2"
        build_card(str(saves), str(self.source), size_mb=8)
        self.destination = self.root / "destination.ps2"
        create_formatted_memcard(str(self.destination), 8)

    def prepare(self, names=NAMES):
        return prepare_batch_move(
            self.source, names, self.destination, self.staging,
        )

    def test_batch_moves_with_journals_backups_and_progress(self):
        preview = self.prepare()
        events = []
        result = move_batch(
            preview,
            confirm=True,
            progress=lambda item, done, total:
                events.append((item.status, done, total)),
        )
        self.assertEqual([item.status for item in result.items], ["moved", "moved"], result.error)
        self.assertEqual(events, [("moved", 1, 2), ("moved", 2, 2)])
        self.assertEqual(result.stop_reason, "")
        self.assertEqual(
            {save.dir_name for save in inspect_memory_card(self.source).saves},
            {"BESLES-KEEP00001"},
        )
        self.assertEqual(
            {save.dir_name for save in inspect_memory_card(self.destination).saves},
            set(NAMES),
        )
        for item in result.items:
            for path in (
                item.destination_backup, item.source_backup,
                item.deletion_backup, item.recovery_record,
            ):
                self.assertTrue(Path(path).is_file(), path)
            record = json.loads(Path(item.recovery_record).read_text())
            self.assertEqual(record["status"], "complete")
            self.assertTrue(Path(record["destination_backup"]).is_file())

    def test_existing_conflict_is_never_overwritten_without_authorization(self):
        saves = self.root / "destination-saves"
        saves.mkdir()
        conflict = saves / NAMES[0]
        conflict.mkdir()
        (conflict / "DATA.BIN").write_bytes(b"old destination contents")
        self.destination.unlink()
        build_card(str(saves), str(self.destination), size_mb=8)
        initial_saves = inspect_memory_card(self.destination).saves
        initial_snapshot = _save_snapshots(self.destination, initial_saves)
        preview = self.prepare()
        self.assertTrue(preview.items[0].import_preview.replaces_existing)
        self.assertFalse(preview.items[1].import_preview.replaces_existing)

        result = move_batch(preview, confirm=True)
        self.assertEqual([item.status for item in result.items], ["skipped", "moved"])
        self.assertEqual(result.stop_reason, "")
        self.assertEqual(
            {save.dir_name for save in inspect_memory_card(self.source).saves},
            {NAMES[0], "BESLES-KEEP00001"},
        )
        destination_saves = inspect_memory_card(self.destination).saves
        final_snapshot = _save_snapshots(self.destination, destination_saves)
        self.assertEqual(final_snapshot[NAMES[0]], initial_snapshot[NAMES[0]])

    def test_replacement_requires_exact_confirmation_and_can_be_authorized(self):
        saves = self.root / "destination-saves"
        saves.mkdir()
        conflict = saves / NAMES[0]
        conflict.mkdir()
        (conflict / "DATA.BIN").write_bytes(b"old destination contents")
        self.destination.unlink()
        build_card(str(saves), str(self.destination), size_mb=8)
        preview = self.prepare()
        with self.assertRaisesRegex(MemoryCardError, "Replacement authorization"):
            move_batch(preview, confirm=True, replace_save_names=["not-a-conflict"])
        result = move_batch(preview, confirm=True, replace_save_names=[NAMES[0]])
        self.assertEqual([item.status for item in result.items], ["moved", "moved"], result.error)
        self.assertEqual(
            {save.dir_name for save in inspect_memory_card(self.source).saves},
            {"BESLES-KEEP00001"},
        )

    def test_cancellation_between_items_keeps_completed_recovery_state(self):
        preview = self.prepare()
        calls = []

        def cancel():
            calls.append(True)
            return len(calls) == 2

        result = move_batch(preview, confirm=True, is_cancelled=cancel)
        self.assertEqual([item.status for item in result.items], ["moved", "cancelled"])
        self.assertEqual(result.stop_reason, "cancelled")
        self.assertTrue(Path(result.items[0].recovery_record).is_file())
        self.assertEqual(
            {save.dir_name for save in inspect_memory_card(self.source).saves},
            {NAMES[1], "BESLES-KEEP00001"},
        )

    def test_uncertain_item_retains_journal_and_stops_later_moves(self):
        preview = self.prepare()

        def commit_then_raise(*args, **kwargs):
            move_single_save(*args, **kwargs)
            raise OSError("lost completion response")

        with patch("src.core.memory_card_batch_move.move_single_save",
                   side_effect=commit_then_raise):
            result = move_batch(preview, confirm=True)
        first, second = result.items
        self.assertEqual(first.status, "uncertain")
        self.assertTrue(Path(first.recovery_record).is_file())
        self.assertTrue(Path(first.destination_backup).is_file())
        self.assertTrue(Path(first.source_backup).is_file())
        self.assertEqual(second.status, "skipped")
        self.assertEqual(result.stop_reason, "failure")
        self.assertEqual(
            {save.dir_name for save in inspect_memory_card(self.source).saves},
            {NAMES[1], "BESLES-KEEP00001"},
        )

    def test_post_move_verification_failure_reports_uncertain_and_preserves_recovery(self):
        preview = self.prepare()
        original_resolve = batch_move_module._resolve_card
        move_finished = False
        events = []

        def finish_move(*args, **kwargs):
            nonlocal move_finished
            moved = move_single_save(*args, **kwargs)
            move_finished = True
            return moved

        def resolve(path):
            if move_finished:
                raise OSError("post-move identity probe failed")
            return original_resolve(path)

        def progress(item, completed, total):
            events.append((item.status, item.error, completed, total))
            raise RuntimeError("progress unavailable")

        with patch.object(batch_move_module, "move_single_save", side_effect=finish_move) as mover, \
                patch.object(batch_move_module, "_resolve_card", side_effect=resolve):
            result = move_batch(preview, confirm=True, progress=progress)

        first, second = result.items
        mover.assert_called_once()
        self.assertEqual([first.status, second.status], ["uncertain", "skipped"])
        self.assertEqual(first.error, "post-move identity probe failed")
        self.assertEqual(result.stop_reason, "changed")
        self.assertIn(first.error, result.error)
        self.assertIn("progress unavailable", result.error)
        self.assertEqual(events, [("uncertain", first.error, 1, 2)])
        for path in (first.destination_backup, first.source_backup,
                     first.deletion_backup, first.recovery_record):
            self.assertTrue(Path(path).is_file(), path)
        self.assertEqual(
            {save.dir_name for save in inspect_memory_card(self.source).saves},
            {NAMES[1], "BESLES-KEEP00001"},
        )

    def test_changed_card_before_execution_stops_without_a_move(self):
        preview = self.prepare()
        with self.destination.open("ab") as stream:
            stream.write(b"external change")
        result = move_batch(preview, confirm=True)
        self.assertEqual(result.stop_reason, "changed")
        self.assertEqual([item.status for item in result.items], ["skipped", "skipped"])
        self.assertEqual(
            {save.dir_name for save in inspect_memory_card(self.source).saves},
            {*NAMES, "BESLES-KEEP00001"},
        )


if __name__ == "__main__":
    unittest.main()

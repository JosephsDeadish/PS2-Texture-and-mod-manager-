import shutil
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from mymc_py.builder import build_card
from mymc_py.ps2mc import ps2mc

from src.core.memory_card import MemoryCardError
from src.core.memory_card_backend import inspect_memory_card
from src.core.memory_card_batch_delete import delete_batch, prepare_batch_delete
from src.core.memory_card_operations import delete_single_save


class BatchDeleteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path.cwd() / (".batch-delete-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        saves = self.root / "saves"
        self.names = ("BESLES-DELETE001", "BESLES-DELETE002", "BESLES-KEEP00001")
        for name in self.names:
            directory = saves / name
            directory.mkdir(parents=True)
            (directory / "DATA.BIN").write_bytes(name.encode() * 20)
        self.card = self.root / "card.ps2"
        build_card(str(saves), str(self.card), size_mb=8)

    def preview(self):
        return prepare_batch_delete(str(self.card), self.names[:2])

    @unittest.skipIf(
        sys.platform == "darwin",
        "No verified atomic image-card deletion backend exists on macOS.",
    )
    def test_batch_deletes_selected_and_retains_each_verified_backup(self):
        original = self.card.read_bytes()
        observed = []
        result = delete_batch(self.preview(), confirm=True, on_progress=observed.append)
        self.assertEqual([item.status for item in result.items], ["deleted", "deleted"])
        self.assertEqual(tuple(observed), result.items)
        self.assertEqual(result.stop_reason, "")
        self.assertEqual(Path(result.items[0].backup_path).read_bytes(), original)
        self.assertEqual(
            {s.dir_name for s in inspect_memory_card(result.items[1].backup_path).saves},
            set(self.names[1:]),
        )
        self.assertEqual({s.dir_name for s in inspect_memory_card(self.card).saves},
                         {self.names[2]})

    def test_confirmation_and_selection_validation(self):
        original = self.card.read_bytes()
        preview = self.preview()
        with self.assertRaisesRegex(MemoryCardError, "confirmation"):
            delete_batch(preview, confirm=False)
        for names in ((), (self.names[0], self.names[0]), (self.names[0].lower(),),
                      ("missing",), self.names[0]):
            with self.subTest(names=names), self.assertRaises(MemoryCardError):
                prepare_batch_delete(str(self.card), names)
        self.assertEqual(self.card.read_bytes(), original)

    def test_external_change_before_first_item_stops_all(self):
        preview = self.preview()
        with self.card.open("ab") as stream:
            stream.write(b"external")
        changed = self.card.read_bytes()
        result = delete_batch(preview, confirm=True)
        self.assertEqual(result.stop_reason, "changed")
        self.assertEqual([item.status for item in result.items], ["skipped", "skipped"])
        self.assertEqual(self.card.read_bytes(), changed)

    @unittest.skipIf(
        sys.platform == "darwin",
        "No verified atomic image-card deletion backend exists on macOS.",
    )
    def test_cancel_between_items(self):
        preview = self.preview()
        checks = iter((False, True))
        result = delete_batch(preview, confirm=True, is_cancelled=lambda: next(checks))
        self.assertEqual(result.stop_reason, "cancelled")
        self.assertEqual([item.status for item in result.items], ["deleted", "cancelled"])
        self.assertTrue(Path(result.items[0].backup_path).is_file())
        self.assertEqual({s.dir_name for s in inspect_memory_card(self.card).saves},
                         set(self.names[1:]))

    @unittest.skipIf(
        sys.platform == "darwin",
        "No verified atomic image-card deletion backend exists on macOS.",
    )
    def test_failure_is_ambiguous_and_stops_without_retry(self):
        preview = self.preview()

        def deleted_then_failed(item, *, confirm):
            delete_single_save(item, confirm=confirm)
            raise MemoryCardError("simulated uncertain commit")

        with patch("src.core.memory_card_batch_delete.delete_single_save",
                   side_effect=deleted_then_failed) as deletion:
            result = delete_batch(preview, confirm=True)
        self.assertEqual(deletion.call_count, 1)
        self.assertEqual([item.status for item in result.items], ["failed", "skipped"])
        self.assertIn("uncertain", result.items[0].error)
        self.assertEqual({s.dir_name for s in inspect_memory_card(self.card).saves},
                         set(self.names[1:]))

    @unittest.skipIf(
        sys.platform == "darwin",
        "No verified atomic image-card deletion backend exists on macOS.",
    )
    def test_external_change_after_success_stops_remaining(self):
        preview = self.preview()

        def changed_after_delete(item, *, confirm):
            backup = delete_single_save(item, confirm=confirm)
            with self.card.open("ab") as stream:
                stream.write(b"external")
            return backup

        with patch("src.core.memory_card_batch_delete.delete_single_save",
                   side_effect=changed_after_delete) as deletion:
            result = delete_batch(preview, confirm=True)
        self.assertEqual(deletion.call_count, 1)
        self.assertEqual([item.status for item in result.items], ["deleted", "skipped"])
        self.assertTrue(result.stop_reason in ("changed", "failure"))
        self.assertTrue(Path(result.items[0].backup_path).is_file())
        self.assertTrue(self.card.read_bytes().endswith(b"external"))

    def test_cancellation_callback_failure_is_reported(self):
        preview = self.preview()
        original = self.card.read_bytes()

        def fail():
            raise RuntimeError("callback error")

        result = delete_batch(preview, confirm=True, is_cancelled=fail)
        self.assertEqual(result.stop_reason, "failure")
        self.assertIn("callback error", result.error)
        self.assertEqual([item.status for item in result.items], ["skipped", "skipped"])
        self.assertEqual(self.card.read_bytes(), original)

    @unittest.skipIf(
        sys.platform == "darwin",
        "No verified atomic image-card deletion backend exists on macOS.",
    )
    def test_backup_failure_stops_without_deleting_anything(self):
        preview = self.preview()
        original = self.card.read_bytes()
        with patch("src.core.memory_card_operations.backup_memcard",
                   side_effect=OSError("backup failed")):
            result = delete_batch(preview, confirm=True)
        self.assertEqual([item.status for item in result.items], ["failed", "skipped"])
        self.assertIn("backup failed", result.items[0].error)
        self.assertEqual(result.items[0].backup_path, "")
        self.assertEqual(self.card.read_bytes(), original)

    @unittest.skipIf(
        sys.platform == "darwin",
        "No verified atomic image-card deletion backend exists on macOS.",
    )
    def test_content_change_after_first_deletion_stops_batch(self):
        preview = self.preview()

        def mutate_after_delete(item, *, confirm):
            backup = delete_single_save(item, confirm=confirm)
            with self.card.open("r+b") as stream:
                mc = ps2mc(stream, ignore_ecc=False)
                data = mc.open(("/" + self.names[1] + "/DATA.BIN").encode(), "r+b")
                data.write(b"changed")
                data.close()
                mc.close()
            return backup

        with patch("src.core.memory_card_batch_delete.delete_single_save",
                   side_effect=mutate_after_delete) as deletion:
            result = delete_batch(preview, confirm=True)
        self.assertEqual(deletion.call_count, 1)
        self.assertEqual(result.stop_reason, "changed")
        self.assertEqual([item.status for item in result.items], ["deleted", "skipped"])
        self.assertIn(self.names[1], {s.dir_name for s in inspect_memory_card(self.card).saves})

    @unittest.skipIf(
        sys.platform == "darwin",
        "No verified atomic image-card deletion backend exists on macOS.",
    )
    def test_external_change_during_final_deletion_is_reported(self):
        preview = prepare_batch_delete(str(self.card), self.names[:1])

        def changed_after_delete(item, *, confirm):
            backup = delete_single_save(item, confirm=confirm)
            with self.card.open("ab") as stream:
                stream.write(b"external")
            return backup

        with patch("src.core.memory_card_batch_delete.delete_single_save",
                   side_effect=changed_after_delete):
            result = delete_batch(preview, confirm=True)
        self.assertEqual([item.status for item in result.items], ["deleted"])
        self.assertNotEqual(result.stop_reason, "")
        self.assertTrue(result.error)

    @unittest.skipIf(
        sys.platform == "darwin",
        "No verified atomic image-card deletion backend exists on macOS.",
    )
    def test_progress_callback_failure_stops_with_success_and_backup(self):
        preview = self.preview()
        observed = []

        def progress(item):
            observed.append(item)
            raise RuntimeError("progress failed")

        result = delete_batch(preview, confirm=True, on_progress=progress)
        self.assertEqual(result.stop_reason, "failure")
        self.assertIn("progress failed", result.error)
        self.assertEqual([item.status for item in result.items], ["deleted", "skipped"])
        self.assertEqual(observed, [result.items[0]])
        self.assertTrue(Path(result.items[0].backup_path).is_file())
        self.assertEqual({s.dir_name for s in inspect_memory_card(self.card).saves},
                         set(self.names[1:]))

    @unittest.skipUnless(
        sys.platform == "darwin",
        "This safety-refusal check is specific to unsupported macOS transactions.",
    )
    def test_unsupported_platform_refuses_delete_without_mutating_image(self):
        preview = self.preview()
        original = self.card.read_bytes()

        result = delete_batch(preview, confirm=True)

        self.assertEqual([item.status for item in result.items], ["failed", "skipped"])
        self.assertIn("unsupported on this platform", result.items[0].error)
        self.assertEqual(self.card.read_bytes(), original)
        self.assertEqual(result.items[0].backup_path, "")

    def test_progress_reports_failed_attempt_and_retains_both_errors(self):
        preview = self.preview()
        observed = []

        def progress(item):
            observed.append(item)
            raise RuntimeError("callback failed")

        with patch("src.core.memory_card_batch_delete.delete_single_save",
                   side_effect=MemoryCardError("delete failed")):
            result = delete_batch(preview, confirm=True, on_progress=progress)
        self.assertEqual(observed, [result.items[0]])
        self.assertEqual(result.items[0].status, "failed")
        self.assertIn("delete failed", result.error)
        self.assertIn("callback failed", result.error)
        self.assertEqual(result.items[1].status, "skipped")


if __name__ == "__main__":
    unittest.main()

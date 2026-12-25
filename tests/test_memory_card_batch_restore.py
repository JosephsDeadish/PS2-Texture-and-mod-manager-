import os
import shutil
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from mymc_py.builder import build_card
from mymc_py.ps2mc import ps2mc

from src.core.memory_card import MemoryCardError, export_save_directory
from src.core.memory_card_backend import inspect_memory_card
from src.core.memory_card_batch_restore import preview_batch_restore, restore_batch
from src.core.memory_card import import_extracted_save_directory


class BatchRestoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path.cwd() / (".batch-restore-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.names = ("BESLES-RESTORE01", "BESLES-RESTORE02", "BESLES-KEEP00001")
        for folder, payload in (("source", b"backup"), ("target", b"current")):
            for name in self.names:
                save = self.root / folder / name
                save.mkdir(parents=True)
                (save / "DATA").write_bytes(payload + name.encode())
            build_card(str(self.root / folder), str(self.root / (folder + ".ps2")), size_mb=8)
        self.card = self.root / "target.ps2"
        folder = self.root / "export"
        folder.mkdir()
        self.sources = [
            Path(export_save_directory(str(self.root / "source.ps2"), name, str(folder)))
            for name in self.names[:2]
        ]

    def preview(self):
        return preview_batch_restore(tuple(zip(self.names[:2], self.sources)), str(self.card))

    def test_success_and_verified_per_item_backups(self):
        before = self.card.read_bytes()
        preview = self.preview()
        self.assertFalse(preview.capacity_is_cumulative)
        self.assertTrue(all(item.import_preview.replaces_existing for item in preview.items))
        observed = []
        first_card = []

        def progress(item, completed, total):
            observed.append((item.status, completed, total))
            if completed == 1:
                first_card.append(self.card.read_bytes())

        result = restore_batch(preview, confirm_replacements=True, progress=progress)
        self.assertEqual(result.outcome, "completed")
        self.assertEqual([item.status for item in result.items], ["succeeded", "succeeded"])
        self.assertEqual(observed, [("succeeded", 1, 2), ("succeeded", 2, 2)])
        self.assertEqual(Path(result.items[0].backup_path).read_bytes(), before)
        self.assertEqual(Path(result.items[1].backup_path).read_bytes(), first_card[0])
        verify = self.root / "verify"
        verify.mkdir()
        for name in self.names:
            data = Path(export_save_directory(str(self.card), name, str(verify))) / "DATA"
            prefix = b"current" if name == self.names[2] else b"backup"
            self.assertEqual(data.read_bytes(), prefix + name.encode())

    def test_requires_exact_selections_and_explicit_replacement(self):
        before = self.card.read_bytes()
        preview = self.preview()
        with self.assertRaisesRegex(MemoryCardError, "confirmation"):
            restore_batch(preview, confirm_replacements=False)
        for pairs in (
            [(self.names[0], self.sources[1])],
            [(self.names[0].lower(), self.sources[0])],
            [(self.names[0], self.sources[0]), (self.names[0], self.sources[0])],
            [("missing", self.sources[0])],
            [],
        ):
            with self.subTest(pairs=pairs), self.assertRaises(MemoryCardError):
                preview_batch_restore(pairs, str(self.card))
        self.assertEqual(self.card.read_bytes(), before)
        self.assertFalse((self.root / "backups").exists())

    def test_changed_card_and_folder_stop_before_write(self):
        preview = self.preview()
        (self.sources[0] / "DATA").write_bytes(b"tampered")
        before = self.card.read_bytes()
        result = restore_batch(preview, confirm_replacements=True)
        self.assertEqual([item.status for item in result.items], ["failed", "not_attempted"])
        self.assertEqual(self.card.read_bytes(), before)
        self.assertFalse((self.root / "backups").exists())

        preview = preview_batch_restore([(self.names[1], self.sources[1])], str(self.card))
        with self.card.open("ab") as stream:
            stream.write(b"external")
        changed = self.card.read_bytes()
        result = restore_batch(preview, confirm_replacements=True)
        self.assertEqual(result.items[0].status, "failed")
        self.assertIn("changed", result.error)
        self.assertEqual(self.card.read_bytes(), changed)

    def test_valid_folder_swap_at_import_boundary_is_rejected(self):
        preview = self.preview()
        other_root = self.root / "alternate"
        other_root.mkdir()
        alternate = Path(export_save_directory(
            str(self.card), self.names[0], str(other_root),
        ))
        original = self.root / "original-folder"
        before = self.card.read_bytes()

        def swap(source, *args, **kwargs):
            self.sources[0].rename(original)
            alternate.rename(self.sources[0])
            return import_extracted_save_directory(source, *args, **kwargs)

        with patch("src.core.memory_card_batch_restore.import_extracted_save_directory",
                   side_effect=swap):
            result = restore_batch(preview, confirm_replacements=True)
        self.assertEqual([item.status for item in result.items], ["uncertain", "not_attempted"])
        self.assertEqual(self.card.read_bytes(), before)

    def test_cancellation_and_callback_failure_preserve_partial_results(self):
        for callback_fails in (False, True):
            with self.subTest(callback_fails=callback_fails):
                preview = self.preview()
                seen = []

                def progress(item, completed, total):
                    seen.append(item)
                    if callback_fails:
                        raise RuntimeError("progress failed")

                result = restore_batch(
                    preview, confirm_replacements=True, progress=progress,
                    is_cancelled=lambda: bool(seen) and not callback_fails,
                )
                self.assertEqual(result.items[0].status, "succeeded")
                self.assertTrue(Path(result.items[0].backup_path).is_file())
                self.assertEqual(result.items[1].status,
                                 "not_attempted" if callback_fails else "cancelled")
                if callback_fails:
                    self.assertIn("progress failed", result.error)

    def test_ambiguous_exception_stops_even_after_commit(self):
        preview = self.preview()

        def commit_then_fail(*args, **kwargs):
            import_extracted_save_directory(*args, **kwargs)
            raise MemoryCardError("unknown commit state")

        with patch("src.core.memory_card_batch_restore.import_extracted_save_directory",
                   side_effect=commit_then_fail) as importer:
            result = restore_batch(preview, confirm_replacements=True)
        self.assertEqual(importer.call_count, 1)
        self.assertEqual(result.outcome, "uncertain")
        self.assertEqual([item.status for item in result.items], ["uncertain", "not_attempted"])
        self.assertIn("unknown commit state", result.error)

    def test_external_change_between_items_stops(self):
        preview = self.preview()

        def progress(item, completed, total):
            if completed == 1:
                info = self.card.stat()
                os.utime(self.card, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))

        result = restore_batch(preview, confirm_replacements=True, progress=progress)
        self.assertEqual([item.status for item in result.items], ["succeeded", "failed"])
        self.assertIn("changed", result.error)
        self.assertEqual(len(inspect_memory_card(self.card).saves), 3)

    def test_backup_failure_stops_and_does_not_change_card(self):
        preview = self.preview()
        before = self.card.read_bytes()
        with patch("src.core.memory_card.backup_memcard", side_effect=OSError("backup failed")):
            result = restore_batch(preview, confirm_replacements=True)
        self.assertEqual([item.status for item in result.items], ["uncertain", "not_attempted"])
        self.assertIn("backup failed", result.error)
        self.assertEqual(self.card.read_bytes(), before)

    def test_external_modification_after_commit_is_uncertain_with_backup(self):
        preview = self.preview()
        before = self.card.read_bytes()

        def mutate_after_import(*args, **kwargs):
            backup = import_extracted_save_directory(*args, **kwargs)
            with self.card.open("r+b") as stream:
                mc = ps2mc(stream, ignore_ecc=False)
                data = mc.open(("/" + self.names[2] + "/DATA").encode(), "r+b")
                data.write(b"altered")
                data.close()
                mc.close()
            return backup

        with patch("src.core.memory_card_batch_restore.import_extracted_save_directory",
                   side_effect=mutate_after_import) as importer:
            result = restore_batch(preview, confirm_replacements=True)
        self.assertEqual(importer.call_count, 1)
        self.assertEqual(result.outcome, "uncertain")
        self.assertEqual([item.status for item in result.items], ["uncertain", "not_attempted"])
        self.assertEqual(Path(result.items[0].backup_path).read_bytes(), before)

    def test_cancellation_callback_failure_before_any_write(self):
        preview = self.preview()
        before = self.card.read_bytes()

        def fail():
            raise RuntimeError("cancel check failed")

        result = restore_batch(preview, confirm_replacements=True, is_cancelled=fail)
        self.assertEqual(result.outcome, "failed")
        self.assertIn("cancel check failed", result.error)
        self.assertEqual([item.status for item in result.items],
                         ["not_attempted", "not_attempted"])
        self.assertEqual(self.card.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

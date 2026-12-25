import os
import shutil
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from mymc_py.builder import build_card
from mymc_py.ps2mc import ps2mc

from src.core.memory_card import MemoryCardError, card_file_identity
from src.core.memory_card_backend import MemoryCardBackendError, inspect_memory_card
from src.core.memory_card_operations import (
    delete_single_save,
    move_single_save,
    prepare_single_save_delete,
)
from src.core.memory_card_copy import prepare_single_save_copy


class SingleSaveDeleteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path.cwd() / (".delete-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        saves = self.root / "saves"
        for name in ("BESLES-DELETE001", "BESLES-KEEP00001"):
            directory = saves / name
            directory.mkdir(parents=True)
            (directory / "DATA.BIN").write_bytes((name.encode() + b"\x00") * 300)
        self.card = self.root / "card.ps2"
        build_card(str(saves), str(self.card), size_mb=8)
        with self.card.open("r+b") as stream:
            mc = ps2mc(stream, ignore_ecc=False)
            for name in (b"BESLES-DELETE001", b"BESLES-KEEP00001"):
                mc.mkdir(b"/" + name + b"/nested")
                output = mc.open(b"/" + name + b"/nested/EXTRA", "wb")
                output.write(b"nested contents " + name)
                output.close()
            mc.close()

    def preview(self):
        return prepare_single_save_delete(str(self.card), "BESLES-DELETE001")

    def test_confirmed_deletion_preserves_other_save_and_verified_backup(self):
        original = self.card.read_bytes()
        before = inspect_memory_card(self.card)
        kept = next(save for save in before.saves if save.dir_name == "BESLES-KEEP00001")
        preview = self.preview()
        self.assertEqual(preview.card_identity, card_file_identity(str(self.card)))
        backup = Path(delete_single_save(preview, confirm=True))
        self.assertEqual(backup.read_bytes(), original)
        after = inspect_memory_card(self.card)
        self.assertEqual(after.saves, (kept,))
        self.assertEqual(after.ecc_pages_checked, 16384)
        with self.card.open("rb") as stream:
            mc = ps2mc(stream, ignore_ecc=False)
            output = mc.open(b"/BESLES-KEEP00001/nested/EXTRA", "rb")
            self.assertEqual(output.read(), b"nested contents BESLES-KEEP00001")
            output.close()
            mc.close()

    def test_requires_confirmation_and_rejects_stale_preview(self):
        preview = self.preview()
        original = self.card.read_bytes()
        with self.assertRaisesRegex(MemoryCardError, "confirmation"):
            delete_single_save(preview, confirm=False)
        self.assertEqual(self.card.read_bytes(), original)
        with self.assertRaisesRegex(MemoryCardError, "Selected save changed"):
            delete_single_save(replace(preview, save=replace(preview.save, mode=0)),
                               confirm=True)
        self.assertEqual(self.card.read_bytes(), original)
        with self.card.open("ab") as stream:
            stream.write(b"x")
        changed = self.card.read_bytes()
        with self.assertRaisesRegex(MemoryCardError, "changed"):
            delete_single_save(preview, confirm=True)
        self.assertEqual(self.card.read_bytes(), changed)

    def test_preview_requires_exact_existing_save(self):
        for name in ("missing", "besles-delete001", "../BESLES-DELETE001"):
            with self.subTest(name=name), self.assertRaises(MemoryCardError):
                prepare_single_save_delete(str(self.card), name)

    def test_backup_failure_and_bad_backup_leave_original_unchanged(self):
        preview = self.preview()
        original = self.card.read_bytes()
        for result in (OSError("backup failed"), str(self.root / "missing"), str(self.card)):
            with self.subTest(result=result), patch(
                "src.core.memory_card_operations.backup_memcard",
                side_effect=result if isinstance(result, Exception) else None,
                return_value=result,
            ):
                with self.assertRaises(MemoryCardError):
                    delete_single_save(preview, confirm=True)
                self.assertEqual(self.card.read_bytes(), original)

    def test_staged_validation_failure_leaves_original_unchanged(self):
        preview = self.preview()
        original = self.card.read_bytes()
        with patch("src.core.memory_card_operations._save_snapshots",
                   side_effect=[{}, {"unexpected": ()}]):
            with self.assertRaisesRegex(MemoryCardError, "preserve unrelated"):
                delete_single_save(preview, confirm=True)
        self.assertEqual(self.card.read_bytes(), original)
        self.assertFalse((self.root / "backups").exists())

    def test_staged_write_failure_leaves_original_unchanged(self):
        preview = self.preview()
        original = self.card.read_bytes()
        with patch.object(ps2mc, "remove", side_effect=OSError("write failed")):
            with self.assertRaisesRegex(MemoryCardError, "write failed"):
                delete_single_save(preview, confirm=True)
        self.assertEqual(self.card.read_bytes(), original)
        self.assertFalse(list(self.root.glob(".card.ps2.save-delete-*.tmp")))

    def test_changed_card_during_backup_is_not_replaced(self):
        preview = self.preview()

        def change_card(*_args):
            with self.card.open("ab") as stream:
                stream.write(b"external change")
            return str(self.card)

        with patch("src.core.memory_card_operations.backup_memcard", side_effect=change_card):
            with self.assertRaises(MemoryCardError):
                delete_single_save(preview, confirm=True)
        self.assertTrue(self.card.read_bytes().endswith(b"external change"))

    def test_unsupported_exchange_leaves_original_and_backup(self):
        preview = self.preview()
        original = self.card.read_bytes()
        with patch("src.core.memory_card_operations._exchange_card_paths", return_value=False):
            with self.assertRaisesRegex(MemoryCardError, "exchange is unavailable"):
                delete_single_save(preview, confirm=True)
        self.assertEqual(self.card.read_bytes(), original)
        self.assertEqual(next((self.root / "backups").iterdir()).read_bytes(), original)

    def test_directory_sync_failure_rolls_back(self):
        preview = self.preview()
        original = self.card.read_bytes()
        with patch("src.core.memory_card_operations._sync_directory",
                   side_effect=[OSError("sync failed"), None]):
            with self.assertRaisesRegex(MemoryCardError, "original restored"):
                delete_single_save(preview, confirm=True)
        self.assertEqual(self.card.read_bytes(), original)
        self.assertEqual(next((self.root / "backups").iterdir()).read_bytes(), original)

    def test_failed_rollback_retains_displaced_original_and_backup(self):
        preview = self.preview()
        original = self.card.read_bytes()
        from src.core.memory_card_operations import _exchange_card_paths

        with patch("src.core.memory_card_operations._sync_directory",
                   side_effect=OSError("sync failed")), patch(
            "src.core.memory_card_operations._exchange_card_paths",
        ) as exchange:
            # Invoke the real exchange first, then simulate an unavailable rollback.
            exchange.side_effect = lambda a, b: (
                _exchange_card_paths(a, b) if exchange.call_count == 1 else False
            )
            with self.assertRaisesRegex(MemoryCardError, "rollback could not be confirmed"):
                delete_single_save(preview, confirm=True)
        staged, = self.root.glob(".card.ps2.save-delete-*.tmp")
        self.assertEqual(staged.read_bytes(), original)
        self.assertEqual(next((self.root / "backups").iterdir()).read_bytes(), original)

    def test_no_ecc_card_and_corrupt_ecc_input(self):
        raw = self.card.read_bytes()
        self.card.write_bytes(b"".join(raw[offset:offset + 512]
                                      for offset in range(0, len(raw), 528)))
        preview = self.preview()
        backup = Path(delete_single_save(preview, confirm=True))
        self.assertEqual(inspect_memory_card(self.card).spare_size, 0)
        self.assertEqual(inspect_memory_card(backup).spare_size, 0)

        self.card.write_bytes(raw)
        with self.card.open("r+b") as stream:
            stream.seek(100 * 528)
            byte = stream.read(1)
            stream.seek(100 * 528)
            stream.write(bytes([byte[0] ^ 1]))
        damaged = self.card.read_bytes()
        with self.assertRaises(MemoryCardBackendError):
            self.preview()
        self.assertEqual(self.card.read_bytes(), damaged)

    def test_symlink_card_is_rejected(self):
        link = self.root / "link.ps2"
        try:
            os.symlink(self.card, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        with self.assertRaises(MemoryCardError):
            prepare_single_save_delete(str(link), "BESLES-DELETE001")


class SingleSaveMoveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path.cwd() / (".move-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        source_saves = self.root / "source-saves"
        selected = source_saves / "BESLES-MOVE0001"
        selected.mkdir(parents=True)
        (selected / "DATA.BIN").write_bytes(b"move contents" * 100)
        (source_saves / "BESLES-KEEP00001").mkdir()
        (source_saves / "BESLES-KEEP00001" / "KEEP.BIN").write_bytes(b"keep")
        self.source = self.root / "source.ps2"
        build_card(str(source_saves), str(self.source), size_mb=8)
        empty = self.root / "empty"
        empty.mkdir()
        destination_save = empty / "BESLES-DEST0001"
        destination_save.mkdir()
        (destination_save / "OTHER.BIN").write_bytes(b"other")
        self.destination = self.root / "destination.ps2"
        build_card(str(empty), str(self.destination), size_mb=8)

    def _preview(self):
        staging = self.root / "staging"
        staging.mkdir(exist_ok=True)
        return prepare_single_save_copy(
            str(self.source), "BESLES-MOVE0001", str(self.destination), str(staging),
        )

    def test_move_verifies_destination_and_persists_recovery_record(self):
        before = inspect_memory_card(self.source)
        moving = next(save for save in before.saves if save.dir_name == "BESLES-MOVE0001")
        result = move_single_save(self._preview(), confirm=True)
        after_source = inspect_memory_card(self.source)
        after_destination = inspect_memory_card(self.destination)
        self.assertNotIn("BESLES-MOVE0001", {save.dir_name for save in after_source.saves})
        self.assertEqual(next(save for save in after_destination.saves
                              if save.dir_name == "BESLES-MOVE0001"), moving)
        self.assertTrue(Path(result.destination_backup).is_file())
        self.assertTrue(Path(result.source_backup).is_file())
        self.assertTrue(Path(result.deletion_backup).is_file())
        record = __import__("json").loads(Path(result.recovery_record).read_text())
        self.assertEqual(record["status"], "complete")
        self.assertEqual(record["save_directory"], "BESLES-MOVE0001")

    def test_source_remains_when_deletion_fails_after_verified_copy(self):
        preview = self._preview()
        original = self.source.read_bytes()
        with patch("src.core.memory_card_operations.delete_single_save",
                   side_effect=MemoryCardError("simulated source deletion failure")):
            with self.assertRaisesRegex(MemoryCardError, "Recovery record"):
                move_single_save(preview, confirm=True)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertIn("BESLES-MOVE0001", {
            save.dir_name for save in inspect_memory_card(self.destination).saves
        })
        recovery, = self.root.glob(".ps2mm-save-move-*.json")
        import json
        record = json.loads(recovery.read_text())
        self.assertEqual(record["status"], "partial-or-recovery-required")
        self.assertTrue(Path(record["source_backup"]).is_file())

    def test_destination_change_during_source_backup_stops_before_deletion(self):
        from mymc_py.ps2mc import ps2mc

        from src.core.memory_card_operations import backup_memcard

        preview = self._preview()
        original_source = self.source.read_bytes()

        def backup_then_change_destination(*args, **kwargs):
            backup = backup_memcard(*args, **kwargs)
            with self.destination.open("r+b") as stream:
                mc = ps2mc(stream, ignore_ecc=False)
                output = mc.open(b"/BESLES-MOVE0001/DATA.BIN", "wb")
                output.write(b"Move contents" * 100)
                output.close()
                mc.close()
            return backup

        with patch("src.core.memory_card_operations.backup_memcard",
                   side_effect=backup_then_change_destination):
            with self.assertRaisesRegex(MemoryCardError, "Destination .* before source deletion"):
                move_single_save(preview, confirm=True)
        self.assertEqual(self.source.read_bytes(), original_source)
        recovery, = self.root.glob(".ps2mm-save-move-*.json")
        import json
        record = json.loads(recovery.read_text())
        self.assertEqual(record["status"], "partial-or-recovery-required")
        self.assertTrue(Path(record["source_backup"]).is_file())

    def test_move_journal_exists_before_copy_can_modify_destination(self):
        preview = self._preview()
        original_source = self.source.read_bytes()
        with patch("src.core.memory_card_copy.copy_single_save",
                   side_effect=OSError("interrupted copy")):
            with self.assertRaisesRegex(MemoryCardError, "Recovery record"):
                move_single_save(preview, confirm=True)
        self.assertEqual(self.source.read_bytes(), original_source)
        recovery, = self.root.glob(".ps2mm-save-move-*.json")
        import json
        record = json.loads(recovery.read_text())
        self.assertEqual(record["status"], "partial-or-recovery-required")
        self.assertEqual(record["source_identity"][0:2],
                         list(preview.source_identity[0:2]))
        self.assertEqual(record["destination_identity"][0:2],
                         list(preview.destination_identity[0:2]))

    def test_changed_destination_save_contents_prevent_source_deletion(self):
        from src.core.memory_card_copy import copy_single_save

        preview = self._preview()
        original_source = self.source.read_bytes()

        def copy_then_change_contents(*args, **kwargs):
            backup = copy_single_save(*args, **kwargs)
            with self.destination.open("r+b") as stream:
                mc = ps2mc(stream, ignore_ecc=False)
                output = mc.open(b"/BESLES-MOVE0001/DATA.BIN", "wb")
                output.write(b"Move contents" * 100)
                output.close()
                mc.close()
            return backup

        with patch("src.core.memory_card_copy.copy_single_save",
                   side_effect=copy_then_change_contents):
            with self.assertRaisesRegex(MemoryCardError, "contents or metadata"):
                move_single_save(preview, confirm=True)
        self.assertEqual(self.source.read_bytes(), original_source)
        self.assertIn("BESLES-MOVE0001", {
            save.dir_name for save in inspect_memory_card(self.destination).saves
        })

    def test_destination_lock_is_held_until_source_deletion_finishes(self):
        from src.core.memory_card import _open_exclusive_card_access
        from src.core.memory_card_operations import delete_single_save as delete

        preview = self._preview()
        observed_lock = []

        def verify_lock_then_delete(*args, **kwargs):
            with self.assertRaises(MemoryCardError):
                _open_exclusive_card_access(self.destination)
            observed_lock.append(True)
            return delete(*args, **kwargs)

        with patch("src.core.memory_card_operations.delete_single_save",
                   side_effect=verify_lock_then_delete):
            result = move_single_save(preview, confirm=True)
        self.assertEqual(observed_lock, [True])
        self.assertTrue(Path(result.recovery_record).is_file())


if __name__ == "__main__":
    unittest.main()

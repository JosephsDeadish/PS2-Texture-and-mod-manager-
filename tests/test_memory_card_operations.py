import os
import shutil
import sys
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from mymc_py.builder import build_card
from mymc_py.ps2mc import ps2mc

from src.core.memory_card import (
    MemoryCardError,
    card_file_identity,
    create_formatted_memcard,
)
from src.core.memory_card_backend import MemoryCardBackendError, inspect_memory_card
from src.core.memory_card_folder import inspect_folder_memory_card
from src.core.memory_card_folder_backup import preview_folder_card_backup
from src.core.memory_card_operations import (
    delete_single_save,
    list_pending_single_save_deletions,
    move_single_save,
    prepare_single_save_delete,
    recover_single_save_delete,
)
from src.core.memory_card_copy import prepare_single_save_copy
from src.core.memory_card_copy import MemoryCardCopyCancelled
from tests.test_memory_card_folder_import import _folder_card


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

    @unittest.skipIf(
        sys.platform == "darwin",
        "Image-card deletion requires the verified exchange backend.",
    )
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
        if os.name == "nt":
            journal, = self.root.glob(".ps2mm-save-delete-*.json")
            displaced, = self.root.glob(".card.ps2.save-delete-*.original")
            self.assertEqual(__import__("json").loads(journal.read_text())["status"], "complete")
            self.assertEqual(displaced.read_bytes(), original)
            self.assertEqual(recover_single_save_delete(journal), str(self.card))
        with self.card.open("rb") as stream:
            mc = ps2mc(stream, ignore_ecc=False)
            output = mc.open(b"/BESLES-KEEP00001/nested/EXTRA", "rb")
            self.assertEqual(output.read(), b"nested contents BESLES-KEEP00001")
            output.close()
            mc.close()

    @patch("src.core.memory_card_operations.single_save_delete_support",
           return_value=(True, "test pre-commit safeguards"))
    def test_requires_confirmation_and_rejects_stale_preview(self, _support):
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

    @patch("src.core.memory_card_operations.single_save_delete_support",
           return_value=(True, "test pre-commit safeguards"))
    def test_backup_failure_and_bad_backup_leave_original_unchanged(self, _support):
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

    @patch("src.core.memory_card_operations.single_save_delete_support",
           return_value=(True, "test pre-commit safeguards"))
    def test_staged_validation_failure_leaves_original_unchanged(self, _support):
        preview = self.preview()
        original = self.card.read_bytes()
        with patch("src.core.memory_card_operations._save_snapshots",
                   side_effect=[{}, {"unexpected": ()}]):
            with self.assertRaisesRegex(MemoryCardError, "preserve unrelated"):
                delete_single_save(preview, confirm=True)
        self.assertEqual(self.card.read_bytes(), original)
        self.assertFalse((self.root / "backups").exists())

    @patch("src.core.memory_card_operations.single_save_delete_support",
           return_value=(True, "test pre-commit safeguards"))
    def test_staged_write_failure_leaves_original_unchanged(self, _support):
        preview = self.preview()
        original = self.card.read_bytes()
        with patch.object(ps2mc, "remove", side_effect=OSError("write failed")):
            with self.assertRaisesRegex(MemoryCardError, "write failed"):
                delete_single_save(preview, confirm=True)
        self.assertEqual(self.card.read_bytes(), original)
        self.assertFalse(list(self.root.glob(".card.ps2.save-delete-*.tmp")))

    @patch("src.core.memory_card_operations.single_save_delete_support",
           return_value=(True, "test pre-commit safeguards"))
    def test_changed_card_during_backup_is_not_replaced(self, _support):
        preview = self.preview()

        def change_card(*_args, source_descriptor):
            with os.fdopen(os.dup(source_descriptor), "r+b") as stream:
                stream.seek(0, os.SEEK_END)
                stream.write(b"external change")
            return str(self.card)

        with patch("src.core.memory_card_operations.backup_memcard", side_effect=change_card):
            with self.assertRaises(MemoryCardError):
                delete_single_save(preview, confirm=True)
        self.assertTrue(self.card.read_bytes().endswith(b"external change"))

    @unittest.skipIf(os.name == "nt", "Windows uses its journaled no-replace transaction")
    @patch("src.core.memory_card_operations.single_save_delete_support",
           return_value=(True, "test exchange failure after staging"))
    def test_unsupported_exchange_leaves_original_and_backup(self, _support):
        preview = self.preview()
        original = self.card.read_bytes()
        with patch("src.core.memory_card_operations._exchange_card_paths", return_value=False):
            with self.assertRaisesRegex(MemoryCardError, "exchange is unavailable"):
                delete_single_save(preview, confirm=True)
        self.assertEqual(self.card.read_bytes(), original)
        self.assertEqual(next((self.root / "backups").iterdir()).read_bytes(), original)

    @unittest.skipIf(
        sys.platform == "darwin",
        "Image-card deletion requires the verified exchange backend.",
    )
    def test_directory_sync_failure_rolls_back(self):
        preview = self.preview()
        original = self.card.read_bytes()

        if os.name == "nt":
            sync_calls = 0

            def fail_after_publication(_path):
                nonlocal sync_calls
                sync_calls += 1
                if sync_calls == 6:
                    raise OSError("sync failed")

            sync_side_effect = fail_after_publication
        else:
            sync_side_effect = [OSError("sync failed"), None]

        with patch(
            "src.core.memory_card_operations._sync_directory",
            side_effect=sync_side_effect,
        ):
            with self.assertRaisesRegex(MemoryCardError, r"original (?:was )?restored"):
                delete_single_save(preview, confirm=True)
        self.assertEqual(self.card.read_bytes(), original)
        self.assertEqual(next((self.root / "backups").iterdir()).read_bytes(), original)

    @unittest.skipIf(os.name == "nt", "Linux-only atomic exchange rollback")
    @unittest.skipIf(
        sys.platform == "darwin",
        "Image-card deletion requires the verified exchange backend.",
    )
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

    @unittest.skipUnless(os.name == "nt", "Windows handle-relative recovery")
    def test_windows_recovery_restores_original_after_displacement(self):
        preview = self.preview()
        original = self.card.read_bytes()
        from src.core.memory_card_operations import _write_move_recovery_record

        real_write = _write_move_recovery_record

        def interrupt_after_displacement(path, state, expected_identity=None):
            result = real_write(path, state, expected_identity)
            if state.get("status") == "original-displaced":
                raise SystemExit("simulated process interruption")
            return result

        with patch(
            "src.core.memory_card_operations._write_move_recovery_record",
            side_effect=interrupt_after_displacement,
        ), self.assertRaises(SystemExit):
            delete_single_save(preview, confirm=True)

        journal, = self.root.glob(".ps2mm-save-delete-*.json")
        displaced, = self.root.glob(".card.ps2.save-delete-*.original")
        self.assertFalse(self.card.exists())
        self.assertEqual(displaced.read_bytes(), original)
        pending, = list_pending_single_save_deletions(self.root)
        self.assertEqual(pending, str(journal))
        self.assertEqual(recover_single_save_delete(pending), str(self.card))
        self.assertEqual(self.card.read_bytes(), original)
        self.assertEqual(__import__("json").loads(journal.read_text())["status"], "rolled-back")
        self.assertTrue(next((self.root / "backups").iterdir()).is_file())

    @unittest.skipUnless(os.name == "nt", "Windows handle-relative recovery")
    def test_windows_recovery_uses_displaced_original_if_backup_was_removed(self):
        preview = self.preview()
        original = self.card.read_bytes()
        from src.core.memory_card_operations import _write_move_recovery_record

        real_write = _write_move_recovery_record

        def interrupt_after_displacement(path, state, expected_identity=None):
            result = real_write(path, state, expected_identity)
            if state.get("status") == "original-displaced":
                raise SystemExit("simulated process interruption")
            return result

        with patch(
            "src.core.memory_card_operations._write_move_recovery_record",
            side_effect=interrupt_after_displacement,
        ), self.assertRaises(SystemExit):
            delete_single_save(preview, confirm=True)

        journal, = self.root.glob(".ps2mm-save-delete-*.json")
        next((self.root / "backups").iterdir()).unlink()
        self.assertEqual(recover_single_save_delete(journal), str(self.card))
        self.assertEqual(self.card.read_bytes(), original)

    @unittest.skipUnless(os.name == "nt", "Windows handle-relative recovery")
    def test_windows_recovery_refuses_card_collision_without_losing_original(self):
        preview = self.preview()
        original = self.card.read_bytes()
        from src.core.memory_card_operations import _write_move_recovery_record

        real_write = _write_move_recovery_record

        def interrupt_after_displacement(path, state, expected_identity=None):
            result = real_write(path, state, expected_identity)
            if state.get("status") == "original-displaced":
                raise SystemExit("simulated process interruption")
            return result

        with patch(
            "src.core.memory_card_operations._write_move_recovery_record",
            side_effect=interrupt_after_displacement,
        ), self.assertRaises(SystemExit):
            delete_single_save(preview, confirm=True)

        journal, = self.root.glob(".ps2mm-save-delete-*.json")
        displaced, = self.root.glob(".card.ps2.save-delete-*.original")
        unexpected = b"external replacement"
        self.card.write_bytes(unexpected)
        with self.assertRaisesRegex(MemoryCardError, "Unexpected card image"):
            recover_single_save_delete(journal)
        self.assertEqual(self.card.read_bytes(), unexpected)
        self.assertEqual(displaced.read_bytes(), original)
        self.assertTrue(next((self.root / "backups").iterdir()).is_file())

    @unittest.skipUnless(os.name == "nt", "Windows no-replace publication")
    def test_windows_publication_collision_preserves_all_images(self):
        preview = self.preview()
        original = self.card.read_bytes()
        from src.core.memory_card_operations import _windows_move_image_noreplace

        real_move = _windows_move_image_noreplace
        calls = 0

        def create_collision(source, parent_handle, name, identity, *, descriptor=None):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.card.write_bytes(b"external card replacement")
            return real_move(
                source, parent_handle, name, identity, descriptor=descriptor,
            )

        with patch(
            "src.core.memory_card_operations._windows_move_image_noreplace",
            side_effect=create_collision,
        ), self.assertRaisesRegex(MemoryCardError, "automatic recovery"):
            delete_single_save(preview, confirm=True)

        displaced, = self.root.glob(".card.ps2.save-delete-*.original")
        staged, = self.root.glob(".card.ps2.save-delete-*.tmp")
        journal, = self.root.glob(".ps2mm-save-delete-*.json")
        self.assertEqual(self.card.read_bytes(), b"external card replacement")
        self.assertEqual(displaced.read_bytes(), original)
        self.assertTrue(staged.is_file())
        self.assertTrue(next((self.root / "backups").iterdir()).is_file())
        self.assertIn(
            __import__("json").loads(journal.read_text())["status"],
            {"original-displaced", "publish-started"},
        )

    @unittest.skipUnless(os.name == "nt", "Windows automatic rollback")
    def test_windows_ordinary_failure_rolls_back_displaced_original(self):
        preview = self.preview()
        original = self.card.read_bytes()
        from src.core.memory_card_operations import (
            _windows_move_image_noreplace,
        )

        real_move = _windows_move_image_noreplace
        real_identity = card_file_identity
        displaced_identity_descriptors = []

        def move_then_fail(source, parent_handle, name, identity, *, descriptor=None):
            result = real_move(
                source, parent_handle, name, identity, descriptor=descriptor,
            )
            if Path(source) == self.card:
                raise OSError("injected failure after displacement")
            return result

        def inspect_displaced(path, *, descriptor=None):
            if str(path).endswith(".original"):
                displaced_identity_descriptors.append(descriptor)
            return real_identity(path, descriptor=descriptor)

        with patch(
            "src.core.memory_card_operations._windows_move_image_noreplace",
            side_effect=move_then_fail,
        ), patch(
            "src.core.memory_card_operations.card_file_identity",
            side_effect=inspect_displaced,
        ), self.assertRaisesRegex(MemoryCardError, "original restored"):
            delete_single_save(preview, confirm=True)

        self.assertTrue(displaced_identity_descriptors)
        self.assertTrue(all(
            descriptor is not None for descriptor in displaced_identity_descriptors
        ))
        self.assertEqual(self.card.read_bytes(), original)
        journal, = self.root.glob(".ps2mm-save-delete-*.json")
        self.assertEqual(__import__("json").loads(journal.read_text())["status"], "rolled-back")

    @unittest.skipUnless(os.name == "nt", "Windows handle-relative recovery")
    def test_windows_recovery_rolls_back_published_replacement(self):
        preview = self.preview()
        original = self.card.read_bytes()
        from src.core.memory_card_operations import _write_move_recovery_record

        real_write = _write_move_recovery_record

        def interrupt_after_publication(path, state, expected_identity=None):
            result = real_write(path, state, expected_identity)
            if state.get("status") == "replacement-published":
                raise SystemExit("simulated process interruption")
            return result

        with patch(
            "src.core.memory_card_operations._write_move_recovery_record",
            side_effect=interrupt_after_publication,
        ), self.assertRaises(SystemExit):
            delete_single_save(preview, confirm=True)

        journal, = self.root.glob(".ps2mm-save-delete-*.json")
        displaced, = self.root.glob(".card.ps2.save-delete-*.original")
        self.assertNotEqual(self.card.read_bytes(), original)
        self.assertEqual(displaced.read_bytes(), original)
        self.assertEqual(recover_single_save_delete(journal), str(self.card))
        self.assertEqual(self.card.read_bytes(), original)
        self.assertFalse(list(self.root.glob(".card.ps2.save-delete-*.tmp")))

    @unittest.skipIf(
        sys.platform == "darwin",
        "Image-card deletion requires the verified exchange backend.",
    )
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


@unittest.skipIf(
    sys.platform == "darwin",
    "Moves requiring source-image deletion need the verified exchange backend.",
)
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

        from src.core.memory_card_operations import (
            _open_exclusive_card_access,
            backup_memcard,
        )

        preview = self._preview()
        original_source = self.source.read_bytes()
        destination_descriptor = []

        def capture_destination(path):
            descriptor = _open_exclusive_card_access(path)
            if path == self.destination:
                destination_descriptor.append(descriptor)
            return descriptor

        def backup_then_change_destination(*args, **kwargs):
            backup = backup_memcard(*args, **kwargs)
            with os.fdopen(os.dup(destination_descriptor[0]), "r+b") as stream:
                mc = ps2mc(stream, ignore_ecc=False)
                output = mc.open(b"/BESLES-MOVE0001/DATA.BIN", "wb")
                output.write(b"Move contents" * 100)
                output.close()
                mc.close()
            return backup

        with patch("src.core.memory_card_operations.backup_memcard",
                   side_effect=backup_then_change_destination), patch(
            "src.core.memory_card_operations._open_exclusive_card_access",
            side_effect=capture_destination,
        ):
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

    def test_image_to_folder_move_verifies_destination_before_deleting_source(self):
        destination = _folder_card(
            self.root, "folder-destination", {"BESLES-DEST0001": b"keep"},
        )
        preview = prepare_single_save_copy(
            str(self.source), "BESLES-MOVE0001", str(destination),
            str(self.root / "staging"),
        )

        result = move_single_save(preview, confirm=True)

        self.assertEqual(
            {save.dir_name for save in inspect_memory_card(self.source).saves},
            {"BESLES-KEEP00001"},
        )
        self.assertEqual(
            {save.name for save in inspect_folder_memory_card(destination).saves},
            {"BESLES-DEST0001", "BESLES-MOVE0001"},
        )
        self.assertTrue(Path(result.destination_backup).exists())
        self.assertTrue(Path(result.source_backup).is_file())
        self.assertTrue(Path(result.deletion_backup).is_file())
        self.assertTrue(Path(result.recovery_record).is_file())
        self.assertTrue(
            __import__("json").loads(Path(result.recovery_record).read_text())[
                "status"
            ] == "complete"
        )

    def test_folder_to_image_move_retains_source_recovery_and_metadata(self):
        source = _folder_card(
            self.root,
            "folder-source",
            {"SAVE": b"move from folder", "KEEP": b"leave behind"},
        )
        destination = self.root / "folder-to-image.ps2"
        create_formatted_memcard(str(destination), 8)
        source_snapshot = preview_folder_card_backup(source)
        preview = prepare_single_save_copy(
            str(source), "SAVE", str(destination), str(self.root / "staging"),
        )

        result = move_single_save(preview, confirm=True)

        self.assertEqual(
            {save.name for save in inspect_folder_memory_card(source).saves},
            {"KEEP"},
        )
        self.assertEqual(
            {save.dir_name for save in inspect_memory_card(destination).saves},
            {"SAVE"},
        )
        self.assertNotEqual(preview_folder_card_backup(source), source_snapshot)
        self.assertTrue(Path(result.destination_backup).is_file())
        self.assertTrue(Path(result.source_backup).is_dir())
        self.assertTrue(Path(result.deletion_backup).is_dir())
        self.assertTrue(Path(result.source_recovery_record).is_file())
        record = __import__("json").loads(Path(result.recovery_record).read_text())
        self.assertEqual(record["status"], "complete")
        self.assertEqual(record["source_recovery_record"], result.source_recovery_record)

    def test_folder_to_folder_move_retains_both_card_recovery_records(self):
        source = _folder_card(
            self.root,
            "folder-source",
            {"SAVE": b"move folder to folder", "KEEP": b"keep"},
        )
        destination = _folder_card(
            self.root, "folder-destination", {"EXISTING": b"existing"},
        )
        preview = prepare_single_save_copy(
            str(source), "SAVE", str(destination), str(self.root / "staging"),
        )

        result = move_single_save(preview, confirm=True)

        self.assertEqual(
            {save.name for save in inspect_folder_memory_card(source).saves},
            {"KEEP"},
        )
        self.assertEqual(
            {save.name for save in inspect_folder_memory_card(destination).saves},
            {"EXISTING", "SAVE"},
        )
        self.assertTrue(Path(result.destination_backup).exists())
        self.assertTrue(Path(result.source_backup).is_dir())
        self.assertTrue(Path(result.deletion_backup).is_dir())
        self.assertTrue(Path(result.destination_recovery_record).is_file())
        self.assertTrue(Path(result.source_recovery_record).is_file())

    def test_folder_to_folder_move_preserves_supported_index_order(self):
        from tests.test_memory_card_copy import _add_folder_card_file

        source = _folder_card(self.root, "folder-source-order", {"SAVE": b"middle"})
        _add_folder_card_file(source, "SAVE", "ZFILE", b"z", 8)
        _add_folder_card_file(source, "SAVE", "AFILE", b"a", 0)
        destination = _folder_card(self.root, "folder-destination-order", {})
        preview = prepare_single_save_copy(
            str(source), "SAVE", str(destination), str(self.root / "staging"),
        )

        result = move_single_save(preview, confirm=True)

        saved = next(
            item for item in inspect_folder_memory_card(destination).saves
            if item.name == "SAVE"
        )
        self.assertEqual(
            [item.name for item in sorted(saved.files, key=lambda item: item.order)],
            ["AFILE", "DATA.BIN", "ZFILE"],
        )
        self.assertTrue(Path(result.source_recovery_record).is_file())

    def test_folder_destination_conflict_prevents_move_without_overwrite(self):
        source = _folder_card(self.root, "folder-source-conflict", {"SAVE": b"source"})
        destination = _folder_card(
            self.root, "folder-destination-conflict", {"SAVE": b"destination"},
        )
        destination_before = (destination / "SAVE" / "DATA.BIN").read_bytes()
        preview = prepare_single_save_copy(
            str(source), "SAVE", str(destination), str(self.root / "staging"),
        )

        with self.assertRaisesRegex(MemoryCardError, "already exists"):
            move_single_save(preview, confirm=True)

        self.assertEqual(
            (destination / "SAVE" / "DATA.BIN").read_bytes(), destination_before,
        )
        self.assertIn(
            "SAVE", {save.name for save in inspect_folder_memory_card(source).saves},
        )
        self.assertFalse(list(self.root.glob(".ps2mm-save-move-*.json")))

    def test_cancellation_after_destination_verification_keeps_source(self):
        destination = _folder_card(
            self.root, "folder-destination-cancel", {"KEEP": b"keep"},
        )
        preview = prepare_single_save_copy(
            str(self.source), "BESLES-MOVE0001", str(destination),
            str(self.root / "staging"),
        )
        cancelled = False

        def progress(_done, _total, message):
            nonlocal cancelled
            if message == "Destination save independently verified":
                cancelled = True

        with self.assertRaisesRegex(MemoryCardCopyCancelled, "cancelled"):
            move_single_save(
                preview, confirm=True, progress=progress, cancel=lambda: cancelled,
            )

        self.assertIn(
            "BESLES-MOVE0001", {save.dir_name for save in inspect_memory_card(self.source).saves},
        )
        self.assertIn(
            "BESLES-MOVE0001",
            {save.name for save in inspect_folder_memory_card(destination).saves},
        )
        record, = self.root.glob(".ps2mm-save-move-*.json")
        self.assertEqual(
            __import__("json").loads(record.read_text())["status"],
            "partial-or-recovery-required",
        )

    def test_changed_folder_destination_prevents_source_deletion(self):
        destination = _folder_card(
            self.root, "folder-destination", {"KEEP": b"keep"},
        )
        preview = prepare_single_save_copy(
            str(self.source), "BESLES-MOVE0001", str(destination),
            str(self.root / "staging"),
        )
        source_before = self.source.read_bytes()
        verify = __import__(
            "src.core.memory_card_operations", fromlist=["_verify_card_save"],
        )._verify_card_save
        calls = 0

        def change_before_second_verification(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                (destination / "BESLES-MOVE0001" / "DATA.BIN").write_bytes(b"changed")
            return verify(*args, **kwargs)

        with patch(
            "src.core.memory_card_operations._verify_card_save",
            side_effect=change_before_second_verification,
        ), self.assertRaisesRegex(MemoryCardError, "did not complete safely"):
            move_single_save(preview, confirm=True)

        self.assertEqual(self.source.read_bytes(), source_before)
        self.assertIn("BESLES-MOVE0001", {
            save.dir_name for save in inspect_memory_card(self.source).saves
        })
        record, = self.root.glob(".ps2mm-save-move-*.json")
        self.assertEqual(
            __import__("json").loads(record.read_text())["status"],
            "partial-or-recovery-required",
        )


if __name__ == "__main__":
    unittest.main()

"""Whole-card restore safety checks."""

import errno
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.core.memory_card import (
    MC_SUPERBLOCK_MAGIC,
    MemoryCardError,
    backup_memcard,
    restore_memcard,
)


class MemoryCardRestoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / "backup.ps2"
        self.destination = self.root / "card.ps2"
        self.old = MC_SUPERBLOCK_MAGIC + b"A" * (512 - len(MC_SUPERBLOCK_MAGIC))
        self.new = MC_SUPERBLOCK_MAGIC + b"B" * (512 - len(MC_SUPERBLOCK_MAGIC))
        self.destination.write_bytes(self.old)
        self.source.write_bytes(self.new)

    def restore(self):
        return restore_memcard(str(self.source), str(self.destination))

    def test_backup_memcard_verifies_complete_copy_before_returning(self):
        from src.core import memory_card

        events = []
        original_compare = memory_card._card_copies_match

        def verify(first, second):
            events.append("verify")
            return original_compare(first, second)

        def record_fsync(fd):
            events.append(
                "directory-fsync"
                if stat.S_ISDIR(memory_card.os.fstat(fd).st_mode)
                else "file-fsync"
            )

        with patch("src.core.memory_card.os.fsync", side_effect=record_fsync), \
             patch("src.core.memory_card._card_copies_match", side_effect=verify):
            recovery = Path(backup_memcard(str(self.destination), str(self.root / "backups")))
        self.assertEqual(recovery.read_bytes(), self.old)
        expected_events = ["file-fsync"]
        if memory_card.os.name == "posix":
            expected_events.extend(["directory-fsync", "directory-fsync"])
        expected_events.append("verify")
        self.assertEqual(events, expected_events)

    def test_backup_memcard_reports_and_preserves_a_corrupt_unverified_copy(self):
        from src.core import memory_card

        original_copy = memory_card.shutil.copyfileobj

        def corrupt_copy(source, output, *args, **kwargs):
            original_copy(source, output, *args, **kwargs)
            output.seek(0)
            output.write(b"X")

        with patch("src.core.memory_card.shutil.copyfileobj", side_effect=corrupt_copy):
            with self.assertRaisesRegex(MemoryCardError, "unverified backup, do not rely on it") as error:
                backup_memcard(str(self.destination), str(self.root / "backups"))
        backups = list((self.root / "backups").iterdir())
        self.assertEqual(len(backups), 1)
        self.assertIn(str(backups[0]), str(error.exception))
        self.assertNotEqual(backups[0].read_bytes(), self.old)

    def test_backup_memcard_rejects_source_changed_during_copy(self):
        from src.core import memory_card

        original_copy = memory_card.shutil.copyfileobj

        def change_source_after_copy(source, output, *args, **kwargs):
            original_copy(source, output, *args, **kwargs)
            self.destination.write_bytes(self.new)

        with patch("src.core.memory_card.shutil.copyfileobj", side_effect=change_source_after_copy):
            with self.assertRaisesRegex(MemoryCardError, "unverified backup, do not rely on it"):
                backup_memcard(str(self.destination), str(self.root / "backups"))

    def test_backup_memcard_rejects_linked_backup_directory(self):
        linked = self.root / "backups"
        target = self.root / "outside"
        target.mkdir()
        try:
            linked.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Directory symlinks are unavailable")

        with self.assertRaisesRegex(MemoryCardError, "linked or non-directory"):
            backup_memcard(str(self.destination), str(linked))
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(self.destination.read_bytes(), self.old)

    def test_backup_memcard_rejects_replaced_backup_inode(self):
        from src.core import memory_card

        backup_directory = self.root / "backups"
        original_verify = memory_card._verify_created_backup
        original_lstat = Path.lstat
        verify_calls = 0

        def replace_backup(path, name, directory_fd, directory_identities, identity):
            nonlocal verify_calls
            verify_calls += 1
            if verify_calls == 2:
                current = original_lstat(path)
                changed = SimpleNamespace(
                    st_mode=current.st_mode,
                    st_dev=current.st_dev,
                    st_ino=current.st_ino + 1,
                )

                def substituted_lstat(candidate, *args, **kwargs):
                    if candidate == path:
                        return changed
                    return original_lstat(candidate, *args, **kwargs)

                with patch.object(
                    Path, "lstat", autospec=True, side_effect=substituted_lstat,
                ):
                    return original_verify(
                        path, name, directory_fd, directory_identities, identity,
                    )
            return original_verify(
                path, name, directory_fd, directory_identities, identity,
            )

        with patch.object(memory_card, "_verify_created_backup", side_effect=replace_backup):
            with self.assertRaisesRegex(MemoryCardError, "Memory card path changed"):
                backup_memcard(str(self.destination), str(backup_directory))
        self.assertEqual(self.destination.read_bytes(), self.old)

    def test_backup_fsync_failure_aborts_before_verification_and_removes_partial_copy(self):
        with patch("src.core.memory_card.os.fsync", side_effect=OSError("disk full")), \
             patch("src.core.memory_card._card_copies_match") as compare:
            with self.assertRaisesRegex(MemoryCardError, "Backup failed: disk full"):
                backup_memcard(str(self.destination), str(self.root / "backups"))
        compare.assert_not_called()
        self.assertEqual(list((self.root / "backups").iterdir()), [])
        self.assertEqual(self.destination.read_bytes(), self.old)

    def test_backup_directory_sync_failure_aborts_on_io_error(self):
        from src.core import memory_card

        if memory_card.os.name != "posix":
            self.skipTest("Directory fsync is only performed on POSIX")
        original_fsync = memory_card.os.fsync

        def fail_directory_sync(fd):
            if stat.S_ISDIR(memory_card.os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "directory sync failed")
            return original_fsync(fd)

        with patch("src.core.memory_card.os.fsync", side_effect=fail_directory_sync), \
             patch("src.core.memory_card._card_copies_match") as compare:
            with self.assertRaisesRegex(MemoryCardError, "Backup failed: \\[Errno 5\\] directory sync failed"):
                backup_memcard(str(self.destination), str(self.root / "backups"))
        compare.assert_not_called()
        self.assertEqual(list((self.root / "backups").iterdir()), [])
        self.assertEqual(self.destination.read_bytes(), self.old)

    def test_backup_directory_sync_unsupported_error_falls_back(self):
        from src.core import memory_card

        if memory_card.os.name != "posix":
            self.skipTest("Directory fsync is only performed on POSIX")
        original_fsync = memory_card.os.fsync

        def unsupported_directory_sync(fd):
            if stat.S_ISDIR(memory_card.os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "directory fsync unsupported")
            return original_fsync(fd)

        with patch("src.core.memory_card.os.fsync", side_effect=unsupported_directory_sync), \
             self.assertLogs("src.core.memory_card", level="WARNING"):
            recovery = Path(backup_memcard(str(self.destination), str(self.root / "backups")))
        self.assertEqual(recovery.read_bytes(), self.old)

    def test_import_rejects_stale_expected_destination_before_reading_card(self):
        from src.core import memory_card

        expected = memory_card.card_file_identity(str(self.destination))
        self.destination.write_bytes(self.new)
        with patch("src.core.memory_card.is_valid_memcard") as valid:
            with self.assertRaisesRegex(MemoryCardError, "changed before save import"):
                memory_card.import_raw_save(
                    str(self.source),
                    str(self.destination),
                    "SAVE",
                    expected_destination_identity=expected,
                )
        valid.assert_not_called()
        self.assertEqual(self.destination.read_bytes(), self.new)

    def test_copy_rejects_stale_expected_destination_before_export(self):
        from src.core import memory_card

        expected = memory_card.card_file_identity(str(self.destination))
        self.destination.write_bytes(self.new)
        with tempfile.TemporaryDirectory() as temp_dir, \
             patch("src.core.memory_card.export_save") as export:
            with self.assertRaisesRegex(MemoryCardError, "changed before save copy"):
                memory_card.copy_save_between_cards(
                    str(self.source),
                    "SAVE",
                    str(self.destination),
                    temp_dir,
                    expected_destination_identity=expected,
                )
        export.assert_not_called()
        self.assertEqual(self.destination.read_bytes(), self.new)

    def test_import_rejects_changed_content_with_identical_stat_metadata(self):
        from src.core import memory_card

        unchanged = self.destination.stat()
        original_stat = Path.stat

        def stat_snapshot(path, *args, **kwargs):
            return unchanged if path == self.destination else original_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", autospec=True, side_effect=stat_snapshot):
            expected = memory_card.card_file_identity(str(self.destination))
            self.destination.write_bytes(self.new)
            with patch("src.core.memory_card.is_valid_memcard") as valid:
                with self.assertRaisesRegex(MemoryCardError, "changed before save import"):
                    memory_card.import_raw_save(
                        str(self.source), str(self.destination), "SAVE",
                        expected_destination_identity=expected,
                    )

        valid.assert_not_called()
        self.assertEqual(self.destination.read_bytes(), self.new)

    def test_copy_rejects_changed_content_with_identical_stat_metadata(self):
        from src.core import memory_card

        unchanged = self.destination.stat()
        original_stat = Path.stat

        def stat_snapshot(path, *args, **kwargs):
            return unchanged if path == self.destination else original_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", autospec=True, side_effect=stat_snapshot):
            expected = memory_card.card_file_identity(str(self.destination))
            self.destination.write_bytes(self.new)
            with patch("src.core.memory_card.export_save") as export:
                with self.assertRaisesRegex(MemoryCardError, "changed before save copy"):
                    memory_card.copy_save_between_cards(
                        str(self.source), "SAVE", str(self.destination), str(self.root),
                        expected_destination_identity=expected,
                    )

        export.assert_not_called()
        self.assertEqual(self.destination.read_bytes(), self.new)

    def test_copy_rejects_destination_changed_during_source_export(self):
        from src.core import memory_card

        expected = memory_card.card_file_identity(str(self.destination))
        with tempfile.TemporaryDirectory() as temp_dir:
            export_path = Path(temp_dir) / "save.bin"

            def mutate_during_export(*args, **kwargs):
                export_path.write_bytes(b"save data")
                self.destination.write_bytes(self.new)
                return str(export_path)

            with patch("src.core.memory_card.export_save", side_effect=mutate_during_export), \
                 patch("src.core.memory_card.is_valid_memcard") as valid, \
                 patch("src.core.memory_card.os.replace") as replace:
                with self.assertRaisesRegex(MemoryCardError, "changed before save import"):
                    memory_card.copy_save_between_cards(
                        str(self.source),
                        "SAVE",
                        str(self.destination),
                        temp_dir,
                        expected_destination_identity=expected,
                    )
            valid.assert_not_called()
            replace.assert_not_called()
            self.assertEqual(self.destination.read_bytes(), self.new)

    def test_copy_preserves_existing_export_and_removes_private_staging(self):
        from src.core import memory_card

        source_data = self.old + b"\x00" * 512 + b"SAVE" + b"S" * 508
        destination_data = self.old + b"\x00" * 512 + b"SAVE" + b"D" * 508
        self.source.write_bytes(source_data)
        self.destination.write_bytes(destination_data)
        existing_export = self.root / "SAVE.bin"
        existing_export.write_bytes(b"existing export")

        self.assertTrue(memory_card.copy_save_between_cards(
            str(self.source), "SAVE", str(self.destination), str(self.root)
        ))

        self.assertEqual(self.destination.read_bytes(), source_data)
        self.assertEqual(self.source.read_bytes(), source_data)
        self.assertEqual(existing_export.read_bytes(), b"existing export")
        self.assertEqual(list(self.root.glob(".memcard-copy-*")), [])

    def test_copy_does_not_export_over_destination_named_like_save(self):
        from src.core import memory_card

        destination = self.root / "SAVE.bin"
        source_data = self.old + b"\x00" * 512 + b"SAVE" + b"S" * 508
        destination_data = self.old + b"\x00" * 512 + b"SAVE" + b"D" * 508
        self.source.write_bytes(source_data)
        destination.write_bytes(destination_data)
        identity = memory_card.card_file_identity(str(destination))

        self.assertTrue(memory_card.copy_save_between_cards(
            str(self.source), "SAVE", str(destination), str(self.root),
            expected_destination_identity=identity,
        ))

        self.assertEqual(destination.read_bytes(), source_data)
        self.assertEqual(self.source.read_bytes(), source_data)
        self.assertEqual(list(self.root.glob(".memcard-copy-*")), [])

    def test_copy_cleans_private_staging_when_import_fails(self):
        from src.core import memory_card

        self.source.write_bytes(self.old + b"SAVE" + b"S" * 508)
        existing_export = self.root / "SAVE.bin"
        existing_export.write_bytes(b"existing export")
        with patch("src.core.memory_card.import_raw_save", side_effect=MemoryCardError("import failed")):
            with self.assertRaisesRegex(MemoryCardError, "import failed"):
                memory_card.copy_save_between_cards(
                    str(self.source), "SAVE", str(self.destination), str(self.root)
                )
        self.assertEqual(self.destination.read_bytes(), self.old)
        self.assertEqual(existing_export.read_bytes(), b"existing export")
        self.assertEqual(list(self.root.glob(".memcard-copy-*")), [])

    def test_import_does_not_replace_destination_changed_during_staging(self):
        from src.core import memory_card

        card = self.root / "import-target.ps2"
        memory_card.create_memcard(str(card), size_mb=1)
        original_data = bytearray(card.read_bytes())
        original_data[1152:1158] = b"SAVEID"
        card.write_bytes(original_data)
        changed_data = bytearray(original_data)
        changed_data[300] ^= 0xFF
        original_copystat = memory_card.shutil.copystat

        def mutate_after_staging(source, staged, *args, **kwargs):
            result = original_copystat(source, staged, *args, **kwargs)
            card.write_bytes(changed_data)
            return result

        with patch("src.core.memory_card.shutil.copystat", side_effect=mutate_after_staging), \
             patch("src.core.memory_card.os.replace") as replace:
            with self.assertRaisesRegex(MemoryCardError, "changed while save was being staged"):
                memory_card.import_raw_save(str(self.source), str(card), "SAVEID")
        replace.assert_not_called()
        self.assertEqual(card.read_bytes(), bytes(changed_data))
        self.assertEqual(list(self.root.glob(".import-target.ps2.*.tmp")), [])

    def test_import_rejects_invalid_directory_ids_without_writing(self):
        from src.core import memory_card

        for name in ("", " ", ".", "..", "A" * 33, "SA/VE", "SA\\VE", "SA\nVE", "SAVÉ", None):
            with self.subTest(name=name), \
                 patch("src.core.memory_card.os.replace") as replace:
                with self.assertRaisesRegex(MemoryCardError, "Save directory ID"):
                    memory_card.import_raw_save(str(self.source), str(self.destination), name)
                replace.assert_not_called()
                self.assertEqual(self.destination.read_bytes(), self.old)

    def test_import_rejects_superblock_match_even_with_later_match(self):
        from src.core import memory_card

        original = self.old + b"Sony PS2" + b"\x00" * 504
        self.destination.write_bytes(original)
        with patch("src.core.memory_card.os.replace") as replace:
            with self.assertRaisesRegex(MemoryCardError, "matched the memory card superblock"):
                memory_card.import_raw_save(str(self.source), str(self.destination), "Sony PS2")
        replace.assert_not_called()
        self.assertEqual(self.destination.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".card.ps2.*.tmp")), [])

    def test_import_rejects_empty_save_without_replacing_card(self):
        from src.core import memory_card

        self.source.write_bytes(b"")
        original = self.old + b"SAVE" + b"\x00" * 508
        self.destination.write_bytes(original)
        for name in ("SAVE", "NOT-FOUND"):
            with self.subTest(name=name), patch("src.core.memory_card.os.replace") as replace:
                with self.assertRaisesRegex(MemoryCardError, "Source save file is empty"):
                    memory_card.import_raw_save(str(self.source), str(self.destination), name)
                replace.assert_not_called()
                self.assertEqual(self.destination.read_bytes(), original)

    def test_import_rejects_match_only_in_second_reserved_page(self):
        from src.core import memory_card

        original = self.old + b"SAVE" + b"\x00" * 508 + b"\x00" * 1024
        self.destination.write_bytes(original)
        with patch("src.core.memory_card.os.replace") as replace:
            with self.assertRaisesRegex(MemoryCardError, "matched the memory card superblock"):
                memory_card.import_raw_save(str(self.source), str(self.destination), "SAVE")
        replace.assert_not_called()
        self.assertEqual(self.destination.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".card.ps2.*.tmp")), [])

    def test_import_preserves_valid_spaces_and_allows_first_unreserved_page(self):
        from src.core import memory_card

        name = " SAVE "
        header = self.old + b"\x00" * 512
        self.destination.write_bytes(header + name.encode("ascii") + b"D" * (512 - len(name)))
        payload = name.encode("ascii") + b"S" * (512 - len(name))
        self.source.write_bytes(payload)

        self.assertTrue(memory_card.import_raw_save(str(self.source), str(self.destination), name))
        self.assertEqual(self.destination.read_bytes(), header + payload)

    def test_restores_image_and_preserves_original_in_backup(self):
        recovery = Path(self.restore())
        self.assertEqual(self.destination.read_bytes(), self.new)
        self.assertEqual(recovery.read_bytes(), self.old)
        self.assertEqual(self.source.read_bytes(), self.new)

    def test_restore_syncs_destination_directory_after_replacement(self):
        from src.core import memory_card

        events = []
        original_sync = memory_card._sync_directory
        original_replace = memory_card.os.replace

        def record_sync(path):
            events.append(("sync", Path(path)))
            return original_sync(path)

        def record_replace(source, destination):
            result = original_replace(source, destination)
            events.append(("replace", Path(destination)))
            return result

        with patch("src.core.memory_card._sync_directory", side_effect=record_sync), \
             patch("src.core.memory_card.os.replace", side_effect=record_replace):
            recovery = Path(self.restore())

        self.assertEqual(events[-2:], [
            ("replace", self.destination),
            ("sync", self.destination.parent),
        ])
        self.assertEqual(self.destination.read_bytes(), self.new)
        self.assertEqual(recovery.read_bytes(), self.old)

    def test_restore_reports_directory_sync_failure_after_applied_replacement(self):
        from src.core import memory_card

        original_sync = memory_card._sync_directory
        original_replace = memory_card.os.replace
        replacement_done = False

        def fail_destination_sync(path):
            if replacement_done and Path(path) == self.destination.parent:
                raise OSError(errno.EIO, "directory sync failed")
            return original_sync(path)

        def mark_replacement(source, destination):
            nonlocal replacement_done
            result = original_replace(source, destination)
            replacement_done = True
            return result

        with patch("src.core.memory_card._sync_directory", side_effect=fail_destination_sync), \
             patch("src.core.memory_card.os.replace", side_effect=mark_replacement):
            with self.assertRaisesRegex(
                MemoryCardError, "restore was applied, but its directory entry could not be confirmed durable"
            ) as error:
                self.restore()

        self.assertIn("Pre-restore backup:", str(error.exception))
        self.assertEqual(self.destination.read_bytes(), self.new)
        recovery, = (self.root / "backups").iterdir()
        self.assertEqual(recovery.read_bytes(), self.old)

    def test_rejects_bad_header_size_and_aliases_without_writing(self):
        for data in (b"not a card", self.new + b"x"):
            with self.subTest(data=data[:30]):
                self.source.write_bytes(data)
                with self.assertRaises(MemoryCardError):
                    self.restore()
                self.assertEqual(self.destination.read_bytes(), self.old)
                self.assertFalse((self.root / "backups").exists())
        self.source.unlink()
        self.source.hardlink_to(self.destination)
        with self.assertRaises(MemoryCardError):
            self.restore()
        self.assertEqual(self.destination.read_bytes(), self.old)

    def test_backup_failure_prevents_replacement(self):
        with patch("src.core.memory_card.backup_memcard", side_effect=MemoryCardError("disk full")):
            with self.assertRaisesRegex(MemoryCardError, "disk full"):
                self.restore()
        self.assertEqual(self.destination.read_bytes(), self.old)

    def test_bad_recovery_copy_aborts_before_replacement(self):
        recovery = self.root / "bad-recovery.ps2"
        for data in (self.old[:-1], self.old[:-1] + b"Z"):
            with self.subTest(length=len(data)):
                recovery.write_bytes(data)
                with patch("src.core.memory_card.backup_memcard", return_value=str(recovery)), \
                     patch("src.core.memory_card.os.replace") as replace:
                    with self.assertRaisesRegex(MemoryCardError, "backup verification failed") as error:
                        self.restore()
                self.assertIn(str(recovery), str(error.exception))
                self.assertIn("Unverified pre-restore backup", str(error.exception))
                replace.assert_not_called()
                self.assertEqual(self.destination.read_bytes(), self.old)

    def test_comparison_checks_beyond_first_chunk(self):
        recovery = self.root / "bad-recovery.ps2"
        self.old += b"A" * (1024 * 1024)
        self.new += b"B" * (1024 * 1024)
        self.destination.write_bytes(self.old)
        self.source.write_bytes(self.new)
        recovery.write_bytes(self.old[:-1] + b"Z")
        with patch("src.core.memory_card.backup_memcard", return_value=str(recovery)):
            with self.assertRaisesRegex(MemoryCardError, "backup verification failed"):
                self.restore()
        self.assertEqual(self.destination.read_bytes(), self.old)

    def test_corrupted_staged_image_aborts_before_replacement(self):
        from src.core import memory_card

        original_copy = memory_card.shutil.copyfileobj

        def corrupt_staging(source, destination, *args, **kwargs):
            original_copy(source, destination, *args, **kwargs)
            name = getattr(destination, "name", None)
            if isinstance(name, str) and Path(name).parent == self.root:
                destination.seek(-1, 2)
                destination.write(b"Z")

        with patch("src.core.memory_card.shutil.copyfileobj", side_effect=corrupt_staging), \
             patch("src.core.memory_card.os.replace") as replace:
            with self.assertRaisesRegex(MemoryCardError, "Staged card image verification failed"):
                self.restore()
        replace.assert_not_called()
        self.assertEqual(self.destination.read_bytes(), self.old)
        recovery, = (self.root / "backups").iterdir()
        self.assertEqual(recovery.read_bytes(), self.old)

    def test_metadata_copy_failure_preserves_card(self):
        from src.core import memory_card

        original_copystat = memory_card.shutil.copystat

        def fail_staged_metadata(source, destination, *args, **kwargs):
            if Path(destination).parent == self.root:
                raise OSError("metadata write failed")
            return original_copystat(source, destination, *args, **kwargs)

        with patch("src.core.memory_card.shutil.copystat", side_effect=fail_staged_metadata):
            with self.assertRaisesRegex(MemoryCardError, "Pre-restore backup:"):
                self.restore()
        self.assertEqual(self.destination.read_bytes(), self.old)
        recovery, = (self.root / "backups").iterdir()
        self.assertEqual(recovery.read_bytes(), self.old)
        self.assertEqual({p.name for p in self.root.iterdir()}, {"backup.ps2", "card.ps2", "backups"})

    def test_staging_failure_preserves_card_and_reports_backup(self):
        from src.core import memory_card

        original_fsync = memory_card.os.fsync
        regular_file_calls = 0

        def fail_restore_staging(fd):
            nonlocal regular_file_calls
            if stat.S_ISDIR(memory_card.os.fstat(fd).st_mode):
                return original_fsync(fd)
            regular_file_calls += 1
            if regular_file_calls == 2:
                raise OSError("disk full")
            return original_fsync(fd)

        with patch("src.core.memory_card.os.fsync", side_effect=fail_restore_staging) as fsync:
            with self.assertRaisesRegex(MemoryCardError, "Pre-restore backup:"):
                self.restore()
        self.assertEqual(regular_file_calls, 2)
        self.assertEqual(self.destination.read_bytes(), self.old)
        recovery, = (self.root / "backups").iterdir()
        self.assertEqual(recovery.read_bytes(), self.old)
        self.assertEqual({p.name for p in self.root.iterdir()}, {"backup.ps2", "card.ps2", "backups"})

    def test_failed_replace_preserves_original_and_reports_backup(self):
        with patch("src.core.memory_card.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(MemoryCardError) as error:
                self.restore()
        self.assertIn("Pre-restore backup:", str(error.exception))
        self.assertEqual(self.destination.read_bytes(), self.old)
        recovery, = (self.root / "backups").iterdir()
        self.assertEqual(recovery.read_bytes(), self.old)
        self.assertEqual({p.name for p in self.root.iterdir()}, {"backup.ps2", "card.ps2", "backups"})

    def test_changed_destination_is_not_overwritten(self):
        from src.core import memory_card

        original_backup = memory_card.backup_memcard

        def mutate_after_backup(*args):
            recovery = original_backup(*args)
            self.destination.write_bytes(self.new)
            return recovery

        with patch.object(memory_card, "backup_memcard", side_effect=mutate_after_backup):
            with self.assertRaisesRegex(MemoryCardError, "changed during restore"):
                self.restore()
        self.assertEqual(self.destination.read_bytes(), self.new)

    def test_ui_cancel_and_confirmation(self):
        from tests.test_core import TestMemoryCardPanelStatePersistence

        fixture = TestMemoryCardPanelStatePersistence()
        module = fixture._import_memcard_panel()
        panel = fixture._make_panel(module)
        panel._current_card = str(self.destination)
        panel._card_valid = True
        panel._show_card_result = MagicMock()
        panel._load_saves = MagicMock()
        panel.emit_status = MagicMock()
        for answer in (2, 1):
            dialog = MagicMock()
            dialog.exec.return_value = answer
            message_box = MagicMock(return_value=dialog)
            message_box.StandardButton = SimpleNamespace(Yes=1, No=2)
            message_box.Icon = SimpleNamespace(Warning=1)
            with patch.object(module, "QFileDialog") as picker, \
                 patch.object(module, "QMessageBox", message_box), \
                 patch.object(module, "restore_memcard", return_value="/recovery.ps2") as restore:
                picker.getOpenFileName.return_value = (str(self.source), "")
                panel._restore_card()
            dialog.setDefaultButton.assert_called_once_with(2)
            if answer == 2:
                restore.assert_not_called()
            else:
                restore.assert_called_once_with(str(self.source), str(self.destination))
                self.assertIn("/recovery.ps2", panel._show_card_result.call_args.args[1])
            self.assertFalse(panel._write_busy)

    def test_ui_refuses_changed_backup_after_confirmation(self):
        from tests.test_core import TestMemoryCardPanelStatePersistence

        fixture = TestMemoryCardPanelStatePersistence()
        module = fixture._import_memcard_panel()
        panel = fixture._make_panel(module)
        panel._current_card = str(self.destination)
        panel._card_valid = True
        panel._show_card_result = MagicMock()
        panel._load_saves = MagicMock()
        panel.emit_status = MagicMock()
        dialog = MagicMock()

        def change_backup():
            self.source.write_bytes(self.old)
            return 1

        dialog.exec.side_effect = change_backup
        message_box = MagicMock(return_value=dialog)
        message_box.StandardButton = SimpleNamespace(Yes=1, No=2)
        message_box.Icon = SimpleNamespace(Warning=1)
        with patch.object(module, "QFileDialog") as picker, \
             patch.object(module, "QMessageBox", message_box), \
             patch.object(module, "restore_memcard") as restore:
            picker.getOpenFileName.return_value = (str(self.source), "")
            panel._restore_card()
        restore.assert_not_called()
        self.assertIn("changed", panel._show_card_result.call_args.args[1])
        self.assertEqual(self.destination.read_bytes(), self.old)

    def test_ui_refuses_destination_changed_during_backup(self):
        from tests.test_core import TestMemoryCardPanelStatePersistence

        fixture = TestMemoryCardPanelStatePersistence()
        module = fixture._import_memcard_panel()
        panel = fixture._make_panel(module)
        panel._current_card = str(self.destination)
        panel._card_valid = True
        panel._show_card_result = MagicMock()
        panel._load_saves = MagicMock()
        panel.emit_status = MagicMock()
        dialog = MagicMock()
        dialog.exec.return_value = 1
        message_box = MagicMock(return_value=dialog)
        message_box.StandardButton = SimpleNamespace(Yes=1, No=2)
        message_box.Icon = SimpleNamespace(Warning=1)

        def mutate_after_backup(*args):
            self.destination.write_bytes(self.new)
            return "/backups/verified.ps2"

        with patch.object(module, "QMessageBox", message_box), \
             patch.object(module, "backup_memcard", side_effect=mutate_after_backup), \
             patch.object(module, "import_raw_save") as write, \
             patch.object(module, "copy_save_between_cards") as copy:
            panel._write_save_with_backup(str(self.source), str(self.destination), "SAVE", copying=False)
        write.assert_not_called()
        copy.assert_not_called()
        result = panel._show_card_result.call_args.args[1]
        self.assertIn("changed after backup", result)
        self.assertIn("/backups/verified.ps2", result)
        self.assertIn("restore", result)

    def test_ui_does_not_write_when_real_backup_verification_fails(self):
        from src.core import memory_card
        from tests.test_core import TestMemoryCardPanelStatePersistence

        fixture = TestMemoryCardPanelStatePersistence()
        module = fixture._import_memcard_panel()
        panel = fixture._make_panel(module)
        panel._current_card = str(self.destination)
        panel._card_valid = True
        panel._show_card_result = MagicMock()
        panel._load_saves = MagicMock()
        panel.emit_status = MagicMock()
        dialog = MagicMock()
        dialog.exec.return_value = 1
        message_box = MagicMock(return_value=dialog)
        message_box.StandardButton = SimpleNamespace(Yes=1, No=2)
        message_box.Icon = SimpleNamespace(Warning=1)
        backup = memory_card.backup_memcard
        original_copy = memory_card.shutil.copyfileobj

        def corrupt_copy(source, output, *args, **kwargs):
            original_copy(source, output, *args, **kwargs)
            output.seek(0)
            output.write(b"X")

        with patch.object(module, "QMessageBox", message_box), \
             patch.object(module, "backup_memcard", side_effect=lambda *a: backup(*a)), \
             patch("src.core.memory_card.shutil.copyfileobj", side_effect=corrupt_copy), \
             patch.object(module, "import_raw_save") as write, \
             patch.object(module, "copy_save_between_cards") as copy:
            panel._write_save_with_backup(str(self.source), str(self.destination), "SAVE", copying=False)
        write.assert_not_called()
        copy.assert_not_called()
        result = panel._show_card_result.call_args.args[1]
        self.assertIn("unverified backup, do not rely on it", result)
        self.assertIn("No save write was attempted", result)
        self.assertTrue(list((self.root / "backups").iterdir()))


if __name__ == "__main__":
    unittest.main()

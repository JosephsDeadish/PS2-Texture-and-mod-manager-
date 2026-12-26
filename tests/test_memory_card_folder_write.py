import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import struct
import tempfile
import sys
import unittest
from unittest import mock

from src.core.memory_card_folder import FolderMemoryCardError, inspect_folder_memory_card
from src.core import memory_card_folder_write as writer
from src.core.memory_card_folder_write import (
    FolderMemoryCardWriteError,
    delete_folder_save,
    folder_save_identity,
    restore_folder_save,
)
from src.core.folder_card_fs_transaction import FolderCardIndexTransaction


def _superblock():
    clusters = 8 * 1024
    raw = bytearray(b"\xff" * 8192)
    raw[0x16] = 0x6F
    offset = clusters // 0x100 + 9
    end = clusters - 0x10 - offset
    blocks = clusters // 8
    struct.pack_into("<HHH", raw, 0x28, 512, 2, 16)
    struct.pack_into(
        "<6I", raw, 0x30, clusters, offset, end, 2, blocks - 1, blocks - 2,
    )
    return bytes(raw)


def _directory_entry(name):
    raw = bytearray(512)
    struct.pack_into("<II", raw, 0, 0x8427, 2)
    struct.pack_into("<6BH", raw, 8, 0, 5, 4, 3, 2, 1, 2020)
    struct.pack_into("<6BH", raw, 24, 0, 10, 9, 8, 7, 6, 2021)
    encoded = name.encode("latin-1")
    raw[0x40:0x40 + len(encoded)] = encoded
    return bytes(raw)


def _terminate_windows_delete_after_save_move(card_path):
    append_state = writer._windows_append_state

    def terminate_after_move(recovery, status):
        append_state(recovery, status)
        if status == "save_moved":
            os._exit(88)

    writer._windows_append_state = terminate_after_move
    identity = folder_save_identity(card_path, "BESLES-TEST00001")
    delete_folder_save(
        card_path, "BESLES-TEST00001", expected_identity=identity,
    )


linux_writer_fault_injection = unittest.skipIf(
    os.name == "nt",
    "This fault injection targets the Linux directory-descriptor writer.",
)


@unittest.skipIf(
    sys.platform == "darwin",
    "No verified folder-card write backend exists on macOS.",
)
class FolderMemoryCardWriteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parent,
            prefix=".folder-card-write-test-",
        )
        self.addCleanup(self.temp.cleanup)
        self.parent = Path(self.temp.name)
        self.card = self.parent / "folder-card"
        self.card.mkdir()
        (self.card / "_pcsx2_superblock").write_bytes(_superblock())
        (self.card / "_pcsx2_index").write_bytes(
            b"$ROOT:\n  timeCreated: 1\nHOSTSAVE:\n  order: 2\n"
        )
        self.save = self.card / "HOSTSAVE"
        self.save.mkdir()
        (self.save / "_pcsx2_meta_directory").write_bytes(
            _directory_entry("BESLES-TEST00001")
        )
        (self.save / "DATA.BIN").write_bytes(b"synthetic fixture payload")
        (self.save / "_pcsx2_index").write_bytes(
            b"$ROOT:\n  timeCreated: 1\nDATA.BIN:\n  order: 4\n"
        )

    def test_delete_retains_verified_raw_and_shared_backups_and_restore_is_exact(self):
        original_digest = hashlib.sha256(
            (self.save / "DATA.BIN").read_bytes()
            + (self.save / "_pcsx2_meta_directory").read_bytes()
            + (self.save / "_pcsx2_index").read_bytes()
        ).hexdigest()
        root_index_before = (self.card / "_pcsx2_index").read_bytes()
        identity = folder_save_identity(self.card, "BESLES-TEST00001")

        result = delete_folder_save(
            self.card, "BESLES-TEST00001", expected_identity=identity,
        )

        self.assertFalse(self.save.exists())
        self.assertEqual(
            (self.card / "_pcsx2_index").read_bytes(),
            b"$ROOT:\n  timeCreated: 1\n",
        )
        self.assertEqual(
            result.post_index_sha256,
            hashlib.sha256((self.card / "_pcsx2_index").read_bytes()).hexdigest(),
        )
        self.assertEqual(
            (Path(result.recovery_directory) / "root-index.backup").read_bytes(),
            root_index_before,
        )
        self.assertTrue((Path(result.raw_save_backup) / "_pcsx2_index").is_file())
        self.assertTrue(
            (Path(result.extracted_save_backup) / "DATA.BIN").is_file()
        )
        self.assertEqual(result.backup_sha256, identity.tree_sha256)
        self.assertEqual(
            inspect_folder_memory_card(self.card).saves,
            (),
        )
        if os.name == "nt":
            states = [
                json.loads(line)["status"]
                for line in (Path(result.recovery_directory) / "states.jsonl")
                .read_text()
                .splitlines()
            ]
            self.assertEqual(states[-1], "deleted")
        else:
            self.assertIn('"status":"deleted"', Path(result.journal_path).read_text())

        restored = Path(restore_folder_save(result.recovery_directory))

        self.assertEqual(restored, self.save)
        self.assertEqual((self.card / "_pcsx2_index").read_bytes(), root_index_before)
        self.assertEqual(
            hashlib.sha256(
                (restored / "DATA.BIN").read_bytes()
                + (restored / "_pcsx2_meta_directory").read_bytes()
                + (restored / "_pcsx2_index").read_bytes()
            ).hexdigest(),
            original_digest,
        )
        self.assertEqual(
            inspect_folder_memory_card(self.card).saves[0].name,
            "BESLES-TEST00001",
        )
        self.assertEqual(restore_folder_save(result.recovery_directory), str(restored))

    def test_stale_identity_and_occupied_restore_path_are_refused(self):
        identity = folder_save_identity(self.card, "BESLES-TEST00001")
        (self.save / "DATA.BIN").write_bytes(b"changed after confirmation")
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "changed after confirmation"):
            delete_folder_save(
                self.card, "BESLES-TEST00001", expected_identity=identity,
            )
        self.assertTrue(self.save.exists())

        fresh = folder_save_identity(self.card, "BESLES-TEST00001")
        result = delete_folder_save(
            self.card, "BESLES-TEST00001", expected_identity=fresh,
        )
        occupied = self.card / "HOSTSAVE"
        occupied.mkdir()
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "will not overwrite"):
            restore_folder_save(result.recovery_directory)
        self.assertTrue((Path(result.raw_save_backup) / "DATA.BIN").is_file())

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks are unavailable")
    def test_link_inside_save_is_rejected_without_moving_save(self):
        outside = self.parent / "outside.bin"
        outside.write_bytes(b"must remain untouched")
        (self.save / "LINK.BIN").symlink_to(outside)
        with self.assertRaises(FolderMemoryCardError):
            folder_save_identity(self.card, "BESLES-TEST00001")
        self.assertTrue(self.save.is_dir())
        self.assertEqual(outside.read_bytes(), b"must remain untouched")

    def test_removal_preserves_unrelated_bytes_comments_and_order(self):
        index = self.card / "_pcsx2_index"
        original = (
            b"# leading\r\n$ROOT: # root\r\n  timeCreated: 1\r\n"
            b"\r\nHOSTSAVE:\r\n  order: 2 # selected\r\n"
            b"# keep this comment\r\nOTHER:\r\n  order: 3\r\n"
        )
        expected = (
            b"# leading\r\n$ROOT: # root\r\n  timeCreated: 1\r\n"
            b"\r\n# keep this comment\r\nOTHER:\r\n  order: 3\r\n"
        )
        index.write_bytes(original)
        result = delete_folder_save(
            self.card, "BESLES-TEST00001",
            expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
        )
        self.assertEqual(index.read_bytes(), expected)
        restore_folder_save(result.recovery_directory)
        self.assertEqual(index.read_bytes(), original)

    def test_absent_index_and_missing_key_remain_unchanged(self):
        index = self.card / "_pcsx2_index"
        for value in (None, b"$ROOT:\n  timeCreated: 1\nOTHER:\n  order: 4\n"):
            with self.subTest(value=value):
                if value is None:
                    index.unlink()
                else:
                    index.write_bytes(value)
                result = delete_folder_save(
                    self.card, "BESLES-TEST00001",
                    expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
                )
                self.assertEqual(index.read_bytes() if index.exists() else None, value)
                restore_folder_save(result.recovery_directory)
                self.assertEqual(index.read_bytes() if index.exists() else None, value)

    def test_unsupported_or_duplicate_index_is_refused_before_move(self):
        index = self.card / "_pcsx2_index"
        cases = (
            b"HOSTSAVE:\n  order: 1\nHOSTSAVE:\n  order: 2\n",
            b"HOSTSAVE:\n  order: 1\n  order: 2\n",
            b"HOSTSAVE: {order: 1}\n",
            b"'HOSTSAVE':\n  order: 1\n",
            b"HOSTSAVE:\n  order: &a 1\n",
            b"HOSTSAVE:\n  order: nope\n",
            b"HOSTSAVE:\n\torder: 1\n",
            b"HOSTSAVE:#not a mapping\n",
            b"HOSTSAVE:\n  order: 1#not a comment\n",
            b"HOSTSAVE:\n  order: 1\nOTHER:\n  order: \xff\n",
            b"HOSTSAVE:\n  order: 1 # \x7f\n",
        )
        for raw in cases:
            with self.subTest(raw=raw):
                index.write_bytes(raw)
                identity = folder_save_identity(self.card, "BESLES-TEST00001")
                with self.assertRaises(FolderMemoryCardWriteError):
                    delete_folder_save(self.card, "BESLES-TEST00001", expected_identity=identity)
                self.assertTrue(self.save.is_dir())
                self.assertEqual(index.read_bytes(), raw)

    def test_restore_refuses_external_index_changes(self):
        index = self.card / "_pcsx2_index"
        result = delete_folder_save(
            self.card, "BESLES-TEST00001",
            expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
        )
        for external in (b"$ROOT:\n  timeCreated: 900\n", None):
            with self.subTest(external=external):
                if index.exists():
                    index.unlink()
                if external is not None:
                    index.write_bytes(external)
                with self.assertRaisesRegex(FolderMemoryCardWriteError, "changed externally"):
                    restore_folder_save(result.recovery_directory)
                self.assertEqual(index.read_bytes() if index.exists() else None, external)
                self.assertFalse(self.save.exists())
                self.assertTrue(Path(result.raw_save_backup).is_dir())

    @linux_writer_fault_injection
    def test_index_install_failure_rolls_back_delete(self):
        index = self.card / "_pcsx2_index"
        original = index.read_bytes()
        identity = folder_save_identity(self.card, "BESLES-TEST00001")
        real_rename = writer._rename_noreplace

        def fail_install(src_fd, src, dst_fd, dst):
            if src.startswith("index-staged-") and dst == "_pcsx2_index":
                raise OSError("injected index installation failure")
            return real_rename(src_fd, src, dst_fd, dst)

        with mock.patch.object(writer, "_rename_noreplace", side_effect=fail_install):
            with self.assertRaises(FolderMemoryCardWriteError):
                delete_folder_save(self.card, "BESLES-TEST00001", expected_identity=identity)
        self.assertEqual(index.read_bytes(), original)
        self.assertTrue(self.save.is_dir())

    @linux_writer_fault_injection
    def test_restore_move_failure_is_resumable(self):
        index = self.card / "_pcsx2_index"
        result = delete_folder_save(
            self.card, "BESLES-TEST00001",
            expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
        )
        original = (Path(result.recovery_directory) / "root-index.backup").read_bytes()
        real_rename = writer._rename_noreplace

        def fail_save_restore(src_fd, src, dst_fd, dst):
            if src == "save" and dst == "HOSTSAVE":
                raise OSError("injected restore failure")
            return real_rename(src_fd, src, dst_fd, dst)

        with mock.patch.object(writer, "_rename_noreplace", side_effect=fail_save_restore):
            with self.assertRaises(FolderMemoryCardWriteError):
                restore_folder_save(result.recovery_directory)
        self.assertEqual(index.read_bytes(), original)
        self.assertTrue(Path(result.raw_save_backup).is_dir())
        self.assertFalse(self.save.exists())
        restore_folder_save(result.recovery_directory)

    @linux_writer_fault_injection
    def test_restore_resumes_after_each_durable_transition(self):
        class SimulatedCrash(BaseException):
            pass

        for point in ("restoring-journal", "index", "save", "restored-journal"):
            with self.subTest(point=point):
                index = self.card / "_pcsx2_index"
                original = index.read_bytes()
                result = delete_folder_save(
                    self.card, "BESLES-TEST00001",
                    expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
                )
                real_journal = writer._write_journal
                real_replace = writer._replace_index
                real_rename = writer._rename_noreplace

                def crash_journal(fd, journal):
                    real_journal(fd, journal)
                    if (point == "restoring-journal" and journal["status"] == "restoring"
                            or point == "restored-journal" and journal["status"] == "restored"):
                        raise SimulatedCrash()

                def crash_replace(*args):
                    real_replace(*args)
                    if point == "index":
                        raise SimulatedCrash()

                def crash_rename(src_fd, src, dst_fd, dst):
                    real_rename(src_fd, src, dst_fd, dst)
                    if point == "save" and src == "save" and dst == "HOSTSAVE":
                        raise SimulatedCrash()

                with (mock.patch.object(writer, "_write_journal", side_effect=crash_journal),
                      mock.patch.object(writer, "_replace_index", side_effect=crash_replace),
                      mock.patch.object(writer, "_rename_noreplace", side_effect=crash_rename)):
                    with self.assertRaises(SimulatedCrash):
                        restore_folder_save(result.recovery_directory)
                journal = json.loads(Path(result.journal_path).read_text())
                self.assertEqual(journal["status"], "restored" if point == "restored-journal" else "restoring")
                self.assertEqual(restore_folder_save(result.recovery_directory), str(self.save))
                self.assertEqual(restore_folder_save(result.recovery_directory), str(self.save))
                self.assertEqual(index.read_bytes(), original)
                self.assertTrue(self.save.is_dir())

    @linux_writer_fault_injection
    def test_interrupted_restore_refuses_external_changes(self):
        class SimulatedCrash(BaseException):
            pass

        index = self.card / "_pcsx2_index"
        result = delete_folder_save(
            self.card, "BESLES-TEST00001",
            expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
        )
        real_replace = writer._replace_index

        def crash_after_index(*args):
            real_replace(*args)
            raise SimulatedCrash()

        with mock.patch.object(writer, "_replace_index", side_effect=crash_after_index):
            with self.assertRaises(SimulatedCrash):
                restore_folder_save(result.recovery_directory)
        external = b"OTHER:\n  order: 777\n"
        index.write_bytes(external)
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "changed externally"):
            restore_folder_save(result.recovery_directory)
        self.assertEqual(index.read_bytes(), external)
        self.assertFalse(self.save.exists())
        self.assertTrue(Path(result.raw_save_backup).is_dir())

    @linux_writer_fault_injection
    def test_interrupted_restore_refuses_missing_index_between_renames(self):
        class SimulatedCrash(BaseException):
            pass

        index = self.card / "_pcsx2_index"
        result = delete_folder_save(
            self.card, "BESLES-TEST00001",
            expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
        )
        displaced = Path(result.recovery_directory) / "index-displaced-interrupted"

        def crash_between_renames(*args):
            index.rename(displaced)
            raise SimulatedCrash()

        with mock.patch.object(writer, "_replace_index", side_effect=crash_between_renames):
            with self.assertRaises(SimulatedCrash):
                restore_folder_save(result.recovery_directory)
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "changed externally"):
            restore_folder_save(result.recovery_directory)
        self.assertFalse(index.exists())
        self.assertTrue(displaced.is_file())
        self.assertTrue(Path(result.raw_save_backup).is_dir())

    @linux_writer_fault_injection
    def _interrupt_index_swap(self, during):
        class SimulatedCrash(BaseException):
            pass

        real_rename = writer._rename_noreplace

        def crash_after_displacement(src_fd, src, dst_fd, dst):
            real_rename(src_fd, src, dst_fd, dst)
            if src == "_pcsx2_index" and dst.startswith("index-displaced-"):
                raise SimulatedCrash()

        if during == "delete":
            previous = set(self.parent.glob(".folder-card-folder-card-recovery-*"))
            identity = folder_save_identity(self.card, "BESLES-TEST00001")
            with mock.patch.object(writer, "_rename_noreplace", side_effect=crash_after_displacement):
                with self.assertRaises(SimulatedCrash):
                    delete_folder_save(self.card, "BESLES-TEST00001", expected_identity=identity)
            recovery, = set(self.parent.glob(".folder-card-folder-card-recovery-*")) - previous
        else:
            result = delete_folder_save(
                self.card, "BESLES-TEST00001",
                expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
            )
            recovery = Path(result.recovery_directory)
            with mock.patch.object(writer, "_rename_noreplace", side_effect=crash_after_displacement):
                with self.assertRaises(SimulatedCrash):
                    restore_folder_save(recovery)
        return recovery

    @linux_writer_fault_injection
    def test_recovers_verified_missing_index_during_delete_and_restore(self):
        index = self.card / "_pcsx2_index"
        original = index.read_bytes()
        for during in ("delete", "restore"):
            with self.subTest(during=during):
                recovery = self._interrupt_index_swap(during)
                self.assertFalse(index.exists())
                self.assertEqual(restore_folder_save(recovery), str(self.save))
                self.assertEqual(index.read_bytes(), original)
                self.assertEqual(restore_folder_save(recovery), str(self.save))
                self.assertTrue(next(recovery.glob("index-staged-*")).is_file())

    @linux_writer_fault_injection
    def test_missing_index_recovery_rejects_ambiguous_or_tampered_pair(self):
        recovery = self._interrupt_index_swap("restore")
        displaced = next(recovery.glob("index-displaced-*"))
        staged = next(recovery.glob("index-staged-*"))
        original_displaced = displaced.read_bytes()
        original_staged = staged.read_bytes()
        index = self.card / "_pcsx2_index"
        journal_path = recovery / "journal.json"
        journal = json.loads(journal_path.read_text())
        cases = ("displaced", "staged", "extra", "name", "status", "linked")
        for case in cases:
            with self.subTest(case=case):
                extra = recovery / "index-staged-extra"
                renamed = recovery / "index-staged-000000000000000000000000"
                if case == "displaced":
                    displaced.write_bytes(b"external")
                elif case == "staged":
                    staged.write_bytes(b"external")
                elif case == "extra":
                    extra.write_bytes(original_staged)
                elif case == "name":
                    staged.rename(renamed)
                elif case == "status":
                    journal["status"] = "deleted"
                    journal_path.write_text(json.dumps(journal))
                else:
                    displaced.unlink()
                    displaced.symlink_to(staged)
                with self.assertRaises(FolderMemoryCardWriteError):
                    restore_folder_save(recovery)
                self.assertFalse(index.exists())
                self.assertTrue((recovery / "save").is_dir())
                if displaced.is_symlink():
                    displaced.unlink()
                displaced.write_bytes(original_displaced)
                if renamed.exists():
                    renamed.rename(staged)
                staged.write_bytes(original_staged)
                if extra.exists():
                    extra.unlink()
                journal["status"] = "restoring"
                journal_path.write_text(json.dumps(journal))
        self.assertEqual(restore_folder_save(recovery), str(self.save))

    @linux_writer_fault_injection
    def test_missing_index_recovery_does_not_overwrite_new_index(self):
        recovery = self._interrupt_index_swap("restore")
        index = self.card / "_pcsx2_index"
        external = b"OTHER:\n  order: 777\n"
        real_rename = writer._rename_noreplace

        def create_before_install(src_fd, src, dst_fd, dst):
            if src.startswith("index-displaced-") and dst == "_pcsx2_index":
                index.write_bytes(external)
            return real_rename(src_fd, src, dst_fd, dst)

        with mock.patch.object(writer, "_rename_noreplace", side_effect=create_before_install):
            with self.assertRaises(FolderMemoryCardWriteError):
                restore_folder_save(recovery)
        self.assertEqual(index.read_bytes(), external)
        self.assertTrue(next(recovery.glob("index-displaced-*")).is_file())
        self.assertTrue((recovery / "save").is_dir())
        index.unlink()
        self.assertEqual(restore_folder_save(recovery), str(self.save))

    @linux_writer_fault_injection
    def test_missing_index_recovery_checks_save_and_backup_first(self):
        recovery = self._interrupt_index_swap("restore")
        backup = recovery / "root-index.backup"
        original_backup = backup.read_bytes()
        backup.write_bytes(b"tampered")
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "backup failed verification"):
            restore_folder_save(recovery)
        backup.write_bytes(original_backup)
        save_file = recovery / "save" / "DATA.BIN"
        save_file.write_bytes(b"tampered")
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "failed verification"):
            restore_folder_save(recovery)
        self.assertFalse((self.card / "_pcsx2_index").exists())
        self.assertTrue(next(recovery.glob("index-displaced-*")).is_file())
        self.assertFalse(self.save.exists())

    @linux_writer_fault_injection
    def test_missing_index_recovery_can_resume_after_displaced_move(self):
        class SimulatedCrash(BaseException):
            pass

        index = self.card / "_pcsx2_index"
        original = index.read_bytes()
        for during in ("delete", "restore"):
            with self.subTest(during=during):
                recovery = self._interrupt_index_swap(during)
                real_rename = writer._rename_noreplace

                def crash_after_install(src_fd, src, dst_fd, dst):
                    real_rename(src_fd, src, dst_fd, dst)
                    if src.startswith("index-displaced-") and dst == "_pcsx2_index":
                        raise SimulatedCrash()

                with mock.patch.object(writer, "_rename_noreplace", side_effect=crash_after_install):
                    with self.assertRaises(SimulatedCrash):
                        restore_folder_save(recovery)
                self.assertEqual(restore_folder_save(recovery), str(self.save))
                self.assertEqual(index.read_bytes(), original)

    @linux_writer_fault_injection
    def test_interrupted_after_save_move_checks_index_and_save_identity(self):
        class SimulatedCrash(BaseException):
            pass

        index = self.card / "_pcsx2_index"
        original = index.read_bytes()
        result = delete_folder_save(
            self.card, "BESLES-TEST00001",
            expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
        )
        real_rename = writer._rename_noreplace

        def crash_after_move(src_fd, src, dst_fd, dst):
            real_rename(src_fd, src, dst_fd, dst)
            if src == "save" and dst == "HOSTSAVE":
                raise SimulatedCrash()

        with mock.patch.object(writer, "_rename_noreplace", side_effect=crash_after_move):
            with self.assertRaises(SimulatedCrash):
                restore_folder_save(result.recovery_directory)
        index.write_bytes(b"OTHER:\n  order: 777\n")
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "changed externally"):
            restore_folder_save(result.recovery_directory)
        self.assertEqual(index.read_bytes(), b"OTHER:\n  order: 777\n")
        index.write_bytes(original)
        (self.save / "DATA.BIN").write_bytes(b"external edit")
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "failed verification"):
            restore_folder_save(result.recovery_directory)
        self.assertEqual((self.save / "DATA.BIN").read_bytes(), b"external edit")

    def test_deleted_journal_does_not_authorize_predelete_index(self):
        index = self.card / "_pcsx2_index"
        original = index.read_bytes()
        result = delete_folder_save(
            self.card, "BESLES-TEST00001",
            expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
        )
        index.write_bytes(original)
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "changed externally"):
            restore_folder_save(result.recovery_directory)
        self.assertEqual(index.read_bytes(), original)
        self.assertTrue(Path(result.raw_save_backup).is_dir())

    def test_external_creation_after_absent_index_blocks_restore(self):
        index = self.card / "_pcsx2_index"
        index.unlink()
        result = delete_folder_save(
            self.card, "BESLES-TEST00001",
            expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
        )
        index.write_bytes(b"OTHER:\n  order: 2\n")
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "changed externally"):
            restore_folder_save(result.recovery_directory)
        self.assertEqual(index.read_bytes(), b"OTHER:\n  order: 2\n")
        self.assertFalse(self.save.exists())

    @linux_writer_fault_injection
    def test_journal_failure_after_index_update_rolls_back_delete(self):
        index = self.card / "_pcsx2_index"
        original = index.read_bytes()
        identity = folder_save_identity(self.card, "BESLES-TEST00001")
        real_write = writer._write_journal

        def fail_final_journal(fd, journal):
            if journal["status"] == "deleted":
                raise OSError("injected journal failure")
            return real_write(fd, journal)

        with mock.patch.object(writer, "_write_journal", side_effect=fail_final_journal):
            with self.assertRaises(FolderMemoryCardWriteError):
                delete_folder_save(self.card, "BESLES-TEST00001", expected_identity=identity)
        self.assertEqual(index.read_bytes(), original)
        self.assertTrue(self.save.is_dir())

    @linux_writer_fault_injection
    def test_external_creation_during_index_swap_is_not_overwritten(self):
        index = self.card / "_pcsx2_index"
        original = index.read_bytes()
        identity = folder_save_identity(self.card, "BESLES-TEST00001")
        real_rename = writer._rename_noreplace
        external = b"OTHER:\n  order: 777\n"

        def inject_external(src_fd, src, dst_fd, dst):
            real_rename(src_fd, src, dst_fd, dst)
            if src == "_pcsx2_index" and dst.startswith("index-displaced-"):
                index.write_bytes(external)

        with mock.patch.object(writer, "_rename_noreplace", side_effect=inject_external):
            with self.assertRaises(FolderMemoryCardWriteError):
                delete_folder_save(self.card, "BESLES-TEST00001", expected_identity=identity)
        self.assertEqual(index.read_bytes(), external)
        self.assertTrue(self.save.is_dir())
        recovery = next(self.parent.glob(".folder-card-folder-card-recovery-*"))
        self.assertEqual((recovery / "root-index.backup").read_bytes(), original)
        self.assertEqual(next(recovery.glob("index-displaced-*")).read_bytes(), original)

    def test_restore_rejects_modified_backup(self):
        result = delete_folder_save(
            self.card, "BESLES-TEST00001",
            expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
        )
        index = self.card / "_pcsx2_index"
        after = index.read_bytes()
        (Path(result.recovery_directory) / "root-index.backup").write_bytes(b"tampered")
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "backup failed verification"):
            restore_folder_save(result.recovery_directory)
        self.assertEqual(index.read_bytes(), after)
        self.assertTrue(Path(result.raw_save_backup).is_dir())
        self.assertFalse(self.save.exists())

    @unittest.skipUnless(os.name == "nt", "Windows native folder-card backend only.")
    def test_windows_delete_restore_updates_index_and_retains_verified_backups(self):
        original_index = (self.card / "_pcsx2_index").read_bytes()
        identity = folder_save_identity(self.card, "BESLES-TEST00001")
        result = delete_folder_save(
            self.card, "BESLES-TEST00001", expected_identity=identity,
        )
        recovery = Path(result.recovery_directory)
        self.assertFalse(self.save.exists())
        self.assertEqual(
            (self.card / "_pcsx2_index").read_bytes(),
            b"$ROOT:\n  timeCreated: 1\n",
        )
        self.assertEqual((recovery / "root-index.backup").read_bytes(), original_index)
        self.assertEqual(writer._tree_digest(recovery / "save"), identity.tree_sha256)
        self.assertTrue((recovery / "shared-save" / "BESLES-TEST00001"
                         / ".ps2mm-save-metadata.json").is_file())
        states = (recovery / "states.jsonl").read_text().splitlines()
        self.assertEqual(
            [json.loads(line)["status"] for line in states],
            ["save_moved", "index_updated", "deleted"],
        )

        restored = restore_folder_save(
            recovery, expected_save_name="BESLES-TEST00001",
        )
        self.assertEqual(Path(restored), self.save)
        self.assertEqual((self.card / "_pcsx2_index").read_bytes(), original_index)
        self.assertEqual(writer._tree_digest(self.save), identity.tree_sha256)
        self.assertFalse((recovery / "save").exists())
        self.assertTrue(
            (recovery / "shared-save" / "BESLES-TEST00001"
             / ".ps2mm-save-metadata.json").is_file()
        )
        self.assertEqual(
            restore_folder_save(recovery, expected_save_name="BESLES-TEST00001"),
            str(self.save),
        )

    @unittest.skipUnless(os.name == "nt", "Windows native folder-card backend only.")
    def test_windows_process_termination_after_save_move_recovers(self):
        process = multiprocessing.get_context("spawn").Process(
            target=_terminate_windows_delete_after_save_move,
            args=(str(self.card),),
        )
        process.start()
        process.join(30)
        if process.is_alive():
            process.terminate()
            process.join(5)
            self.fail("Interrupted folder-card deletion child did not terminate.")
        self.assertEqual(process.exitcode, 88)
        recovery, = self.parent.glob(".folder-card-folder-card-recovery-*")
        self.assertFalse(self.save.exists())
        self.assertTrue((recovery / "save" / "DATA.BIN").is_file())
        self.assertEqual(
            restore_folder_save(recovery, expected_save_name="BESLES-TEST00001"),
            str(self.save),
        )
        self.assertEqual(
            (self.card / "_pcsx2_index").read_bytes(),
            b"$ROOT:\n  timeCreated: 1\nHOSTSAVE:\n  order: 2\n",
        )

    @unittest.skipUnless(os.name == "nt", "Windows native folder-card backend only.")
    def test_windows_restart_recovery_after_save_move_and_index_move(self):
        class SimulatedCrash(BaseException):
            pass

        identity = folder_save_identity(self.card, "BESLES-TEST00001")
        append_state = writer._windows_append_state

        def interrupt_after_save_move(recovery, status):
            append_state(recovery, status)
            if status == "save_moved":
                raise SimulatedCrash()

        with mock.patch.object(
            writer, "_windows_append_state", side_effect=interrupt_after_save_move,
        ):
            with self.assertRaises(SimulatedCrash):
                delete_folder_save(
                    self.card, "BESLES-TEST00001", expected_identity=identity,
                )
        recovery, = self.parent.glob(".folder-card-folder-card-recovery-*")
        self.assertFalse(self.save.exists())
        self.assertTrue((recovery / "save").is_dir())
        self.assertEqual(
            restore_folder_save(recovery, expected_save_name="BESLES-TEST00001"),
            str(self.save),
        )
        self.assertTrue(self.save.is_dir())

        identity = folder_save_identity(self.card, "BESLES-TEST00001")
        append = FolderCardIndexTransaction._append

        def interrupt_after_displacement(transaction, directory, event):
            append(transaction, directory, event)
            if event.get("status") == "displaced":
                raise SimulatedCrash()

        with mock.patch.object(
            FolderCardIndexTransaction, "_append", interrupt_after_displacement,
        ):
            with self.assertRaises(SimulatedCrash):
                delete_folder_save(
                    self.card, "BESLES-TEST00001", expected_identity=identity,
                )
        recovery = max(
            self.parent.glob(".folder-card-folder-card-recovery-*"),
            key=lambda path: path.stat().st_mtime_ns,
        )
        self.assertFalse((self.card / "_pcsx2_index").exists())
        self.assertTrue((recovery / "save").is_dir())
        self.assertEqual(
            restore_folder_save(recovery, expected_save_name="BESLES-TEST00001"),
            str(self.save),
        )
        self.assertEqual(
            (self.card / "_pcsx2_index").read_bytes(),
            b"$ROOT:\n  timeCreated: 1\nHOSTSAVE:\n  order: 2\n",
        )

    @unittest.skipUnless(os.name == "nt", "Windows native folder-card backend only.")
    def test_windows_restore_refuses_external_index_and_occupied_save(self):
        result = delete_folder_save(
            self.card, "BESLES-TEST00001",
            expected_identity=folder_save_identity(self.card, "BESLES-TEST00001"),
        )
        external_index = b"$ROOT:\n  timeCreated: 10\n"
        (self.card / "_pcsx2_index").write_bytes(external_index)
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "changed externally"):
            restore_folder_save(result.recovery_directory)
        self.assertEqual((self.card / "_pcsx2_index").read_bytes(), external_index)
        self.assertTrue(Path(result.raw_save_backup).is_dir())
        (self.card / "_pcsx2_index").write_bytes(b"$ROOT:\n  timeCreated: 1\n")
        (self.card / "HOSTSAVE").mkdir()
        with self.assertRaisesRegex(FolderMemoryCardWriteError, "Both save locations"):
            restore_folder_save(result.recovery_directory)
        self.assertTrue(Path(result.raw_save_backup).is_dir())


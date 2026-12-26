import hashlib
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from src.core.folder_card_fs_transaction import (
    FolderCardIndexTransaction,
    FolderCardTransactionError,
    _LinuxBackend,
    _WindowsBackend,
    _validate_name,
)


class SimulatedInterruption(BaseException):
    pass


@unittest.skipUnless(os.name == "nt", "Windows drive classification")
class WindowsDriveGateTests(unittest.TestCase):
    def test_remote_and_unknown_drives_are_rejected_before_filesystem_probe(self):
        from src.core.folder_card_fs_transaction import _windows

        with tempfile.TemporaryDirectory() as root:
            for drive_type in (0, 1, 4, 5, 6):
                with self.subTest(drive_type=drive_type):
                    with mock.patch.object(_windows, "drive_type", return_value=drive_type), \
                            mock.patch.object(_windows, "filesystem_name") as filesystem:
                        with self.assertRaisesRegex(FolderCardTransactionError, "local NTFS"):
                            _WindowsBackend().open_directory(root)
                        filesystem.assert_not_called()

class WindowsEntryNameValidationTests(unittest.TestCase):
    def test_unsafe_windows_entry_names_are_rejected(self):
        with mock.patch.object(os, "name", "nt"):
            for name in (
                "CON", "CONIN$", "CONOUT$", "COM1.txt", "LPT³.log",
                "unsafe:name", "trailing.", "control\x1f",
            ):
                with self.subTest(name=name), self.assertRaises(FolderCardTransactionError):
                    _validate_name(name)


def _terminate_after_first_index_move(card_directory, recovery_directory):
    transaction = FolderCardIndexTransaction(card_directory, recovery_directory)
    move = transaction.backend.move_noreplace
    calls = 0

    def move_then_terminate(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = move(*args, **kwargs)
        if calls == 1:
            os._exit(87)
        return result

    transaction.backend.move_noreplace = move_then_terminate
    transaction.replace_index(b"replacement")


@unittest.skipUnless(
    os.name == "nt" or sys.platform.startswith("linux"),
    "The proof-of-concept backend supports Linux and Windows only.",
)
class FolderCardFilesystemTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parent,
            prefix=".folder-fs-transaction-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.card = self.root / "card"
        self.recovery = self.root / "recovery"
        self.card.mkdir()
        self.recovery.mkdir()
        self.index = self.card / "_pcsx2_index"
        self.original = b"$ROOT:\n  timeCreated: 1\nSAVE:\n  order: 2\n"
        self.replacement = b"$ROOT:\n  timeCreated: 1\n"
        self.index.write_bytes(self.original)
        self.transaction = FolderCardIndexTransaction(self.card, self.recovery)

    def _backend(self):
        return _LinuxBackend() if os.name == "posix" else _WindowsBackend()

    def _identity(self, directory, name):
        return self._backend().path_identity(Path(directory) / name)

    def test_successful_index_replace_keeps_original_backup(self):
        backup = self.transaction.replace_index(self.replacement)
        self.assertEqual(self.index.read_bytes(), self.replacement)
        self.assertEqual(backup.read_bytes(), self.original)
        self.assertEqual(
            self.transaction.recover(),
            "already completed",
        )

    def test_expected_original_index_refuses_external_modification(self):
        external = b"$ROOT:\n  timeCreated: 9\nSAVE:\n  order: 4\n"
        self.index.write_bytes(external)
        with self.assertRaisesRegex(FolderCardTransactionError, "changed before"):
            self.transaction.replace_index(
                self.replacement, expected_original=self.original,
            )
        self.assertEqual(self.index.read_bytes(), external)
        self.assertFalse((self.recovery / "transaction.jsonl").exists())

    def test_completed_transaction_can_be_checked_after_a_later_index_update(self):
        self.transaction.replace_index(self.replacement)
        later_recovery = self.root / "later-recovery"
        later_recovery.mkdir()
        later = FolderCardIndexTransaction(self.card, later_recovery)
        later.replace_index(b"$ROOT:\n  timeCreated: 2\n")

        with self.assertRaisesRegex(
            FolderCardTransactionError, "Completed transaction artifacts",
        ):
            self.transaction.recover()
        self.assertEqual(
            self.transaction.recover(
                allowed_subsequent_index_hashes={
                    hashlib.sha256(b"$ROOT:\n  timeCreated: 2\n").hexdigest()
                }
            ),
            "already completed",
        )
        self.assertEqual(self.index.read_bytes(), b"$ROOT:\n  timeCreated: 2\n")
        self.index.write_bytes(b"unknown external index")
        with self.assertRaisesRegex(
            FolderCardTransactionError, "Completed transaction artifacts",
        ):
            self.transaction.recover(
                allowed_subsequent_index_hashes={
                    hashlib.sha256(b"$ROOT:\n  timeCreated: 2\n").hexdigest()
                }
            )
        self.assertEqual(self.index.read_bytes(), b"unknown external index")

    def test_completed_recovery_rejects_invalid_allowed_index_hashes(self):
        self.transaction.replace_index(self.replacement)
        with self.assertRaisesRegex(FolderCardTransactionError, "hashes are invalid"):
            self.transaction.recover(
                allowed_subsequent_index_hashes={"not-a-sha256-digest"}
            )
        self.assertEqual(self.index.read_bytes(), self.replacement)

    def test_destination_collision_never_replaces_existing_file(self):
        backend = self._backend()
        source = self.root / "source.bin"
        source.write_bytes(b"source")
        (self.recovery / "occupied.bin").write_bytes(b"keep")
        identity = self._identity(self.root, source.name)
        with backend.open_directory(self.recovery) as destination:
            with self.assertRaises(OSError):
                backend.move_noreplace(
                    source, destination, "occupied.bin", identity,
                    hashlib.sha256(b"source").hexdigest(),
                )
        self.assertEqual(source.read_bytes(), b"source")
        self.assertEqual((self.recovery / "occupied.bin").read_bytes(), b"keep")

    def test_exclusive_creation_refuses_an_existing_name(self):
        backend = self._backend()
        (self.recovery / "exclusive.bin").write_bytes(b"original")
        with backend.open_directory(self.recovery) as directory:
            with self.assertRaises(OSError):
                backend.create_exclusive(directory, "exclusive.bin", b"replacement")
        self.assertEqual((self.recovery / "exclusive.bin").read_bytes(), b"original")

    def test_source_identity_and_content_are_rechecked_before_move(self):
        backend = self._backend()
        source = self.root / "source.bin"
        source.write_bytes(b"first")
        identity = self._identity(self.root, source.name)
        source.write_bytes(b"changed")
        with backend.open_directory(self.recovery) as destination:
            with self.assertRaises(FolderCardTransactionError):
                backend.move_noreplace(
                    source, destination, "moved.bin", identity,
                    hashlib.sha256(b"first").hexdigest(),
                )
        self.assertEqual(source.read_bytes(), b"changed")
        self.assertFalse((self.recovery / "moved.bin").exists())

    def test_replaced_source_path_is_not_moved(self):
        backend = self._backend()
        source = self.root / "source.bin"
        prior = self.root / "prior.bin"
        source.write_bytes(b"expected")
        identity = self._identity(self.root, source.name)
        source.rename(prior)
        source.write_bytes(b"replacement")
        with backend.open_directory(self.recovery) as destination:
            with self.assertRaises(FolderCardTransactionError):
                backend.move_noreplace(source, destination, "moved.bin", identity)
        self.assertEqual(source.read_bytes(), b"replacement")
        self.assertEqual(prior.read_bytes(), b"expected")
        self.assertFalse((self.recovery / "moved.bin").exists())

    def test_directory_handle_anchors_move_during_parent_substitution(self):
        backend = self._backend()
        source = self.root / "source.bin"
        source.write_bytes(b"anchored")
        identity = self._identity(self.root, source.name)
        displaced = self.root / "recovery-original"
        substituted = False
        with backend.open_directory(self.recovery) as destination:
            try:
                self.recovery.rename(displaced)
            except OSError:
                pass
            else:
                substituted = True
                self.recovery.mkdir()
            backend.move_noreplace(source, destination, "moved.bin", identity)
        if substituted:
            self.assertEqual((displaced / "moved.bin").read_bytes(), b"anchored")
            self.assertFalse((self.recovery / "moved.bin").exists())
        else:
            self.assertEqual((self.recovery / "moved.bin").read_bytes(), b"anchored")
        self.assertFalse(source.exists())

    def test_reparse_point_source_is_refused(self):
        backend = self._backend()
        source = self.root / "linked.bin"
        target = self.root / "target.bin"
        target.write_bytes(b"untouched")
        try:
            source.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("Creating a symlink is not permitted on this runner.")
        identity = self._identity(self.root, source.name)
        with backend.open_directory(self.recovery) as destination:
            with self.assertRaises(OSError):
                backend.move_noreplace(source, destination, "moved.bin", identity)
        self.assertTrue(source.is_symlink())
        self.assertEqual(target.read_bytes(), b"untouched")

    def test_interruption_after_displacement_recovers_without_overwrite(self):
        real_move = self.transaction.backend.move_noreplace
        calls = 0

        def interrupt_after_first_move(*args, **kwargs):
            nonlocal calls
            calls += 1
            result = real_move(*args, **kwargs)
            if calls == 1:
                raise SimulatedInterruption()
            return result

        with mock.patch.object(
            self.transaction.backend, "move_noreplace", side_effect=interrupt_after_first_move
        ):
            with self.assertRaises(SimulatedInterruption):
                self.transaction.replace_index(self.replacement)
        self.assertFalse(self.index.exists())
        self.assertEqual(self.transaction.recover(), "rolled back")
        self.assertEqual(self.index.read_bytes(), self.original)

    def test_process_termination_after_displacement_recovers(self):
        process = multiprocessing.get_context("spawn").Process(
            target=_terminate_after_first_index_move,
            args=(str(self.card), str(self.recovery)),
        )
        process.start()
        process.join(20)
        if process.is_alive():
            process.terminate()
            process.join(5)
            self.fail("Interrupted transaction child did not terminate.")
        self.assertEqual(process.exitcode, 87)
        self.assertFalse(self.index.exists())
        self.assertEqual(self.transaction.recover(), "rolled back")
        self.assertEqual(self.index.read_bytes(), self.original)

    def test_recovery_rejects_substituted_card_directory(self):
        process = multiprocessing.get_context("spawn").Process(
            target=_terminate_after_first_index_move,
            args=(str(self.card), str(self.recovery)),
        )
        process.start()
        process.join(20)
        if process.is_alive():
            process.terminate()
            process.join(5)
            self.fail("Interrupted transaction child did not terminate.")
        self.assertEqual(process.exitcode, 87)
        displaced_card = self.root / "card-original"
        self.card.rename(displaced_card)
        self.card.mkdir()
        with self.assertRaisesRegex(FolderCardTransactionError, "directory identity changed"):
            self.transaction.recover()
        self.assertFalse((self.card / "_pcsx2_index").exists())
        self.assertEqual(
            next(self.recovery.glob("index-displaced-*")).read_bytes(), self.original
        )

    def test_failed_index_install_preserves_original_and_staged_replacement(self):
        with self.assertRaisesRegex(FolderCardTransactionError, "Injected"):
            self.transaction.replace_index(self.replacement, fail_install=True)
        self.assertFalse(self.index.exists())
        self.assertEqual(self.transaction.recover(), "rolled back")
        self.assertEqual(self.index.read_bytes(), self.original)
        staged = next(self.recovery.glob("index-staged-*"))
        self.assertEqual(staged.read_bytes(), self.replacement)

    def test_failed_no_replace_index_move_recovers_original(self):
        move = self.transaction.backend.move_noreplace

        def fail_staged_install(source, destination, name, *args, **kwargs):
            if Path(source).name.startswith("index-staged-") and name == "_pcsx2_index":
                raise OSError("injected no-replace index move failure")
            return move(source, destination, name, *args, **kwargs)

        with mock.patch.object(
            self.transaction.backend, "move_noreplace", side_effect=fail_staged_install
        ):
            with self.assertRaisesRegex(OSError, "injected no-replace"):
                self.transaction.replace_index(self.replacement)
        self.assertFalse(self.index.exists())
        self.assertEqual(self.transaction.recover(), "rolled back")
        self.assertEqual(self.index.read_bytes(), self.original)

    def test_interruption_after_install_can_be_rolled_back(self):
        append = self.transaction._append

        def interrupt_after_install(recovery, record):
            if record.get("status") == "installed":
                raise SimulatedInterruption()
            append(recovery, record)

        with mock.patch.object(self.transaction, "_append", side_effect=interrupt_after_install):
            with self.assertRaises(SimulatedInterruption):
                self.transaction.replace_index(self.replacement)
        self.assertEqual(self.index.read_bytes(), self.replacement)
        self.assertEqual(self.transaction.recover(), "rolled back")
        self.assertEqual(self.index.read_bytes(), self.original)

    def test_recovery_preserves_unexpected_index_and_incomplete_backup(self):
        with self.assertRaisesRegex(FolderCardTransactionError, "Injected"):
            self.transaction.replace_index(self.replacement, fail_install=True)
        external = b"external index"
        self.index.write_bytes(external)
        with self.assertRaisesRegex(FolderCardTransactionError, "External or unknown"):
            self.transaction.recover()
        self.assertEqual(self.index.read_bytes(), external)
        self.assertEqual(
            next(self.recovery.glob("index-displaced-*")).read_bytes(), self.original
        )

    def test_completed_recovery_verifies_index_and_retained_backup(self):
        backup = self.transaction.replace_index(self.replacement)
        self.index.write_bytes(b"external index")
        with self.assertRaisesRegex(FolderCardTransactionError, "Completed transaction artifacts"):
            self.transaction.recover()
        self.assertEqual(self.index.read_bytes(), b"external index")
        self.assertEqual(backup.read_bytes(), self.original)

    def test_recovery_rejects_corrupt_complete_journal_record(self):
        with self.assertRaisesRegex(FolderCardTransactionError, "Injected"):
            self.transaction.replace_index(self.replacement, fail_install=True)
        journal = self.recovery / "transaction.jsonl"
        lines = journal.read_bytes().splitlines(keepends=True)
        lines[1] = b"{invalid}\n"
        journal.write_bytes(b"".join(lines))
        with self.assertRaisesRegex(FolderCardTransactionError, "malformed"):
            self.transaction.recover()
        self.assertFalse(self.index.exists())
        self.assertEqual(
            next(self.recovery.glob("index-displaced-*")).read_bytes(), self.original
        )

    def test_recovery_ignores_only_an_incomplete_final_journal_record(self):
        with self.assertRaisesRegex(FolderCardTransactionError, "Injected"):
            self.transaction.replace_index(self.replacement, fail_install=True)
        journal = self.recovery / "transaction.jsonl"
        with journal.open("ab") as stream:
            stream.write(b'{"status":"partial"')
        self.assertEqual(self.transaction.recover(), "rolled back")
        self.assertEqual(self.index.read_bytes(), self.original)

    def test_linked_card_directory_is_rejected(self):
        link = self.root / "card-link"
        if os.name == "nt":
            result = subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(link), str(self.card)],
                capture_output=True,
                text=True,
            )
            if result.returncode:
                self.skipTest("Creating a junction is not permitted on this runner.")
        else:
            try:
                link.symlink_to(self.card, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("Creating a symlink is not permitted on this runner.")
        backend = self._backend()
        with self.assertRaises(OSError):
            backend.open_directory(link)


if __name__ == "__main__":
    unittest.main()

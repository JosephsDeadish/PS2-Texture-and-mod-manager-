"""Restore preview uses the same mapping and safety rules as restore."""

import json
import io
import importlib.util
import errno
import os
import shutil
import stat
import unittest
import uuid
import warnings
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.core.backup_manager import (
    BackupEntry, RestorePreview, RestoreReport, _BACKUP_MANIFEST_COMMENT, preview_restore, restore_backup,
)


def _replace_destination(destination, kwargs, parent):
    if "dst_dir_fd" in kwargs:
        actual = os.fstat(kwargs["dst_dir_fd"])
        expected = parent.stat()
        if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
            raise AssertionError("restore replaced a file in the wrong directory")
        return parent / destination
    return Path(destination)


class RestorePreviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path.cwd() / f".restore-preview-test-{uuid.uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        self.dest = self.root / "renamed"
        self.dest.mkdir()
        self.config = SimpleNamespace(textures_path=str(self.dest))
        self.archive = self.root / "backup.zip"
        self.entry = BackupEntry(str(self.archive), "backup.zip", "", 0)

    def write_archive(self, names, comment=b""):
        with zipfile.ZipFile(self.archive, "w") as archive:
            for name in names:
                archive.writestr(name, b"data")
            archive.comment = comment

    def assert_interrupted_recovery_supported_or_preserves_snapshot(self):
        from src.core.backup_manager import (
            _supports_interrupted_restore_recovery, recover_restore_snapshot,
        )

        if _supports_interrupted_restore_recovery():
            return True
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        with patch("src.core.backup_manager.get_backup_dir", return_value=self.root):
            report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
            self.assertEqual((report.restored, report.failed), (1, 0))
            with self.assertRaisesRegex(NotImplementedError, "manual recovery"):
                recover_restore_snapshot(report.recovery_path, self.entry, self.config)
        manifest = json.loads(Path(report.recovery_path, "manifest.json").read_text())
        self.assertEqual(
            Path(report.recovery_path, manifest["files"][0]["recovery_file"]).read_bytes(),
            b"old",
        )
        self.assertEqual(existing.read_bytes(), b"data")
        return False

    def test_manifest_preview_is_metadata_only_and_matches_restore(self):
        (self.dest / "existing").write_bytes(b"old")
        self.write_archive(
            ["old/existing", "old/new", "old/../escape", "unknown/a", "single", "old/dir/"],
            _BACKUP_MANIFEST_COMMENT + json.dumps(
                {"version": 1, "roots": {"old": "textures_path"}}
            ).encode("ascii"),
        )
        with patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("payload read")), \
             patch.object(Path, "rglob", side_effect=AssertionError("tree scan")), \
             patch.object(Path, "mkdir", side_effect=AssertionError("mutation")):
            preview = preview_restore(self.entry, self.config)
        self.assertEqual((preview.mapped, preview.overwrites, preview.skipped), (2, 1, 3))
        self.assertIn("old/new", preview.mapped_paths[1])
        self.assertEqual(preview.overwrite_paths, [str(self.dest / "existing")])
        self.assertIn("old/../escape", preview.skipped_paths)
        self.assertEqual((self.dest / "existing").read_bytes(), b"old")
        self.assertFalse((self.dest / "new").exists())
        report = restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual((report.restored, report.skipped), (2, 3))

    def test_legacy_ambiguity_and_invalid_manifest_fallback(self):
        first = self.root / "one" / "mods"
        second = self.root / "two" / "mods"
        self.config.pnach_path, self.config.cheats_path = str(first), str(second)
        self.write_archive(["mods/a", "renamed/b"], _BACKUP_MANIFEST_COMMENT + b"{bad")
        preview = preview_restore(self.entry, self.config)
        self.assertEqual((preview.mapped, preview.skipped), (1, 1))
        report = restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual((report.restored, report.skipped), (1, 1))
        self.assertTrue((self.dest / "b").is_file())

    def test_restore_rechecks_symlink_after_preview(self):
        self.write_archive(["renamed/link/file"])
        preview = preview_restore(self.entry, self.config)
        self.assertEqual(preview.mapped, 1)
        outside = self.root / "outside"
        outside.mkdir()
        (self.dest / "link").symlink_to(outside, target_is_directory=True)
        report = restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual((report.restored, report.skipped), (0, 1))
        self.assertFalse((outside / "file").exists())

    def test_corrupt_archive_is_rejected_before_any_destination_is_changed(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"keep original")
        self.write_archive(["renamed/existing", "renamed/new"], comment=b"")
        with zipfile.ZipFile(self.archive, "r") as archive:
            corrupt_name = "renamed/new"
            info = archive.getinfo(corrupt_name)
            data_offset = info.header_offset + 30 + len(info.filename.encode("utf-8")) + len(info.extra)
        with self.archive.open("r+b") as archive:
            archive.seek(data_offset)
            byte = archive.read(1)
            archive.seek(data_offset)
            archive.write(bytes([byte[0] ^ 0xFF]))

        with self.assertRaises(zipfile.BadZipFile):
            restore_backup(self.entry, self.config)
        self.assertEqual(existing.read_bytes(), b"keep original")
        self.assertFalse((self.dest / "new").exists())

    def test_duplicate_destinations_block_restore_before_any_write(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"keep")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            self.write_archive(["renamed/new", "renamed/existing", "renamed/existing"])
        preview = preview_restore(self.entry, self.config)
        self.assertEqual(preview.duplicate_destinations, 1)
        self.assertEqual(preview.duplicate_destination_paths, [os.path.normcase(str(existing))])
        with self.assertRaisesRegex(ValueError, "multiple entries targeting"):
            restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual(existing.read_bytes(), b"keep")
        self.assertFalse((self.dest / "new").exists())

    def test_alias_paths_colliding_at_destination_block_restore(self):
        self.write_archive(["renamed/a", "renamed/sub/../a"])
        preview = preview_restore(self.entry, self.config)
        self.assertEqual(preview.duplicate_destinations, 1)
        with self.assertRaisesRegex(ValueError, "multiple entries targeting"):
            restore_backup(self.entry, self.config)
        self.assertFalse((self.dest / "a").exists())

    def test_case_insensitive_aliases_block_restore_with_windows_path_semantics(self):
        self.write_archive(["renamed/A", "renamed/a"])
        with patch("src.core.backup_manager.os.path.normcase", side_effect=str.casefold):
            preview = preview_restore(self.entry, self.config)
            self.assertEqual(preview.duplicate_destinations, 1)
            with self.assertRaisesRegex(ValueError, "multiple entries targeting"):
                restore_backup(self.entry, self.config)
        self.assertFalse((self.dest / "A").exists())
        self.assertFalse((self.dest / "a").exists())

    def test_changed_archive_is_rechecked_for_duplicates_after_preview(self):
        self.write_archive(["renamed/existing"])
        self.assertEqual(preview_restore(self.entry, self.config).duplicate_destinations, 0)
        existing = self.dest / "existing"
        existing.write_bytes(b"keep")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            self.write_archive(["renamed/existing", "renamed/existing"])
        with self.assertRaisesRegex(ValueError, "multiple entries targeting"):
            restore_backup(self.entry, self.config)
        self.assertEqual(existing.read_bytes(), b"keep")

    def test_destination_change_after_duplicate_check_is_skipped(self):
        self.write_archive(["renamed/a"])
        original = self.dest / "a"
        changed = self.dest / "b"
        with zipfile.ZipFile(self.archive) as archive:
            info = archive.infolist()[0]
        mappings = MagicMock(side_effect=[iter([(info, original)]), iter([(info, changed)])])
        with patch.dict(restore_backup.__globals__, {"_restore_mappings": mappings}):
            report = restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual((report.restored, report.skipped), (0, 1))
        self.assertFalse(original.exists())
        self.assertFalse(changed.exists())

    def test_later_write_failure_rolls_back_previous_overwrite(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing", "renamed/new"])
        original_replace = __import__("os").replace

        def fail_second(source, destination, *args, **kwargs):
            if _replace_destination(destination, kwargs, self.dest) == self.dest / "new":
                raise OSError("disk full")
            return original_replace(source, destination, *args, **kwargs)

        with patch.dict(restore_backup.__globals__, {
            "get_backup_dir": lambda config: self.root,
        }), patch("os.replace", side_effect=fail_second):
            report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
        self.assertEqual((report.restored, report.failed, report.rolled_back), (0, 1, 1))
        self.assertEqual(report.rollback_failures, [])
        snapshot = Path(report.recovery_path)
        manifest = json.loads((snapshot / "manifest.json").read_text())
        first, second = manifest["files"]
        self.assertEqual(first["destination"], str(existing))
        self.assertEqual((snapshot / first["recovery_file"]).read_bytes(), b"old")
        self.assertEqual(second["state"], "absent")
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertFalse((self.dest / "new").exists())

    def test_later_write_failure_removes_files_that_were_absent_before_restore(self):
        self.write_archive(["renamed/new", "renamed/later"])
        later = self.dest / "later"
        original_replace = os.replace

        def fail_later(source, destination, *args, **kwargs):
            if _replace_destination(destination, kwargs, self.dest) == later:
                raise OSError("disk full")
            return original_replace(source, destination, *args, **kwargs)

        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch("os.replace", side_effect=fail_later):
            report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
        self.assertEqual((report.restored, report.failed, report.rolled_back), (0, 1, 1))
        self.assertFalse((self.dest / "new").exists())

    def test_archive_source_change_after_validation_rolls_back_prior_writes(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing", "renamed/later"])
        original_open = zipfile.ZipFile.open
        open_counts = {}

        class ChangedSource(io.BytesIO):
            def __init__(self):
                super().__init__(b"changed archive payload")
                self.read_count = 0

            def read(self, size=-1):
                self.read_count += 1
                if self.read_count > 1:
                    raise zipfile.BadZipFile("archive source changed during restore")
                return super().read(size)

        def open_member(archive, name, mode="r"):
            info = name if isinstance(name, zipfile.ZipInfo) else archive.getinfo(name)
            open_counts[info.filename] = open_counts.get(info.filename, 0) + 1
            if info.filename == "renamed/later" and open_counts[info.filename] == 2:
                return ChangedSource()
            return original_open(archive, name, mode)

        with patch.dict(restore_backup.__globals__, {
            "get_backup_dir": lambda config: self.root,
        }), patch.object(zipfile.ZipFile, "open", new=open_member):
            report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
        self.assertEqual((report.restored, report.failed, report.rolled_back), (0, 1, 1))
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertFalse((self.dest / "later").exists())
        self.assertEqual(open_counts["renamed/later"], 2)

    @unittest.skipUnless(os.name == "posix", "POSIX file modes are required")
    def test_rollback_restores_original_mode_and_modification_time(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        existing.chmod(0o640)
        os.utime(existing, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
        before = existing.stat()
        self.write_archive(["renamed/existing", "renamed/new"])
        original_replace = os.replace

        def fail_second(source, destination, *args, **kwargs):
            if _replace_destination(destination, kwargs, self.dest) == self.dest / "new":
                raise OSError("disk full")
            return original_replace(source, destination, *args, **kwargs)

        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch("os.replace", side_effect=fail_second):
            report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
        self.assertEqual((report.rolled_back, report.rollback_failures), (1, []))
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertEqual(existing.stat().st_mode & 0o777, before.st_mode & 0o777)
        self.assertEqual(existing.stat().st_mtime_ns, before.st_mtime_ns)

    def test_rollback_metadata_failure_preserves_snapshot_and_reports_error(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing", "renamed/new"])
        original_replace = os.replace
        def fail_second(source, destination, *args, **kwargs):
            if _replace_destination(destination, kwargs, self.dest) == self.dest / "new":
                raise OSError("disk full")
            return original_replace(source, destination, *args, **kwargs)

        original_fchmod = getattr(os, "fchmod", None)
        fchmod_calls = 0

        def fail_rollback_metadata(fd, mode):
            nonlocal fchmod_calls
            fchmod_calls += 1
            if fchmod_calls == 2:
                raise OSError("metadata unavailable")
            if original_fchmod is not None:
                return original_fchmod(fd, mode)

        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch("os.replace", side_effect=fail_second), \
             patch("os.fchmod", side_effect=fail_rollback_metadata, create=True):
            report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
        self.assertEqual((report.restored, report.failed, report.rolled_back), (1, 1, 0))
        self.assertTrue(any("metadata unavailable" in item for item in report.rollback_failures))
        self.assertEqual(existing.read_bytes(), b"data")
        self.assertTrue(Path(report.recovery_path, "manifest.json").is_file())
        self.assertEqual(sorted(path.name for path in self.dest.iterdir()), ["existing"])

    def test_rollback_failure_is_reported_and_snapshot_retained(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing", "renamed/new"])
        original_replace = os.replace
        existing_replacements = 0

        def fail_during_restore_and_rollback(source, destination, *args, **kwargs):
            nonlocal existing_replacements
            resolved_destination = _replace_destination(destination, kwargs, self.dest)
            if resolved_destination == existing:
                existing_replacements += 1
                if existing_replacements == 2:
                    raise OSError("rollback locked")
            elif resolved_destination == self.dest / "new":
                raise OSError("disk full")
            return original_replace(source, destination, *args, **kwargs)

        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch("os.replace", side_effect=fail_during_restore_and_rollback):
            report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
        self.assertEqual((report.restored, report.failed, report.rolled_back), (1, 1, 0))
        self.assertEqual(len(report.rollback_failures), 1)
        self.assertIn("rollback locked", report.rollback_failures[0])
        self.assertTrue(Path(report.recovery_path, "manifest.json").is_file())
        self.assertEqual(existing.read_bytes(), b"data")

    def test_rollback_does_not_replace_destination_changed_concurrently(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing", "renamed/new"])
        original_replace = os.replace

        def mutate_and_fail(source, destination, *args, **kwargs):
            if _replace_destination(destination, kwargs, self.dest) == self.dest / "new":
                existing.write_bytes(b"external update")
                raise OSError("disk full")
            return original_replace(source, destination, *args, **kwargs)

        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch("os.replace", side_effect=mutate_and_fail):
            report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
        self.assertEqual((report.restored, report.failed, report.rolled_back), (1, 1, 0))
        self.assertEqual(existing.read_bytes(), b"external update")
        self.assertTrue(any("changed after restore" in item for item in report.rollback_failures))

    def test_partial_staging_failure_preserves_destination_and_allows_retry(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])

        original_copy = shutil.copyfileobj

        def partial_copy(source, destination):
            if not isinstance(source, zipfile.ZipExtFile):
                return original_copy(source, destination)
            destination.write(b"partial")
            raise OSError("disk full")

        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}):
            with patch("shutil.copyfileobj", side_effect=partial_copy):
                report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
            self.assertEqual((report.restored, report.failed), (0, 1))
            self.assertEqual(existing.read_bytes(), b"old")
            self.assertEqual(list(self.dest.iterdir()), [existing])
            self.assertTrue(Path(report.recovery_path, "manifest.json").is_file())
            retry = restore_backup(self.entry, self.config, detailed=True, recovery=True)
        self.assertEqual((retry.restored, retry.failed), (1, 0))
        self.assertEqual(existing.read_bytes(), b"data")

    def test_staged_file_sync_failure_does_not_replace_destination(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        with patch("os.fsync", side_effect=OSError("writeback failed")), \
             patch("os.replace") as replace:
            report = restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual((report.restored, report.failed), (0, 1))
        replace.assert_not_called()
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertEqual(list(self.dest.iterdir()), [existing])

    def test_staged_file_is_flushed_before_sync_and_replace(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        events = []
        original_replace = os.replace

        def sync(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                position = os.lseek(fd, 0, os.SEEK_CUR)
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    self.assertEqual(os.read(fd, 100), b"data")
                finally:
                    os.lseek(fd, position, os.SEEK_SET)
                events.append("sync")
                self.assertEqual(existing.read_bytes(), b"old")
            else:
                events.append("dirsync")

        def replace(source, destination, *args, **kwargs):
            events.append(("replace", _replace_destination(destination, kwargs, self.dest)))
            return original_replace(source, destination, *args, **kwargs)

        with patch("os.fsync", side_effect=sync), patch("os.replace", side_effect=replace):
            report = restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual((report.restored, report.failed), (1, 0))
        self.assertEqual(events[:2], ["sync", ("replace", existing)])
        if os.name == "posix" and os.open in os.supports_dir_fd and os.mkdir in os.supports_dir_fd:
            self.assertEqual(events[2:], ["dirsync"])
        else:
            self.assertEqual(events[2:], [])

    def test_snapshot_failure_aborts_before_destination_writes(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/new", "renamed/existing"])
        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch("src.core.backup_manager._copy_destination_to_snapshot",
                   side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                restore_backup(self.entry, self.config, recovery=True)
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertFalse((self.dest / "new").exists())
        self.assertFalse(list(self.root.glob("restore-recovery-*")))

    def test_insufficient_snapshot_space_aborts_before_destination_writes(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing", "renamed/new"])
        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch("src.core.backup_manager.shutil.disk_usage",
                   return_value=SimpleNamespace(free=0, total=0, used=0)):
            with self.assertRaisesRegex(OSError, "recovery snapshot"):
                restore_backup(self.entry, self.config, recovery=True)
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertFalse((self.dest / "new").exists())
        self.assertFalse(list(self.root.glob("restore-recovery-*")))

    def test_insufficient_destination_space_aborts_before_snapshot_or_writes(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        backup_dir = self.root / "backups"
        backup_dir.mkdir()
        calls = []

        def usage(path):
            calls.append(Path(path))
            free = 10**9 if Path(path) == backup_dir else 0
            return SimpleNamespace(free=free, total=free, used=0)

        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: backup_dir}), \
             patch("src.core.backup_manager.shutil.disk_usage", side_effect=usage):
            with self.assertRaisesRegex(OSError, "stage a restore file"):
                restore_backup(self.entry, self.config, recovery=True)
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertFalse(list(backup_dir.glob("restore-recovery-*")))
        self.assertEqual(len(calls), 2)

    def test_snapshot_verification_failure_aborts_before_writes(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch("src.core.backup_manager._copy_destination_to_snapshot",
                   side_effect=OSError("Could not verify recovery copy")):
            with self.assertRaisesRegex(OSError, "verify recovery copy"):
                restore_backup(self.entry, self.config, recovery=True)
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertFalse(list(self.root.glob("restore-recovery-*")))

    def test_snapshot_sync_failure_aborts_before_writes(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/new", "renamed/existing"])
        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch("os.fsync", side_effect=OSError("sync failed")):
            with self.assertRaisesRegex(OSError, "sync failed"):
                restore_backup(self.entry, self.config, recovery=True)
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertFalse((self.dest / "new").exists())
        self.assertFalse(list(self.root.glob("restore-recovery-*")))

    def test_snapshot_syncs_only_writable_file_descriptors(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        original_fsync = os.fsync
        synced_files = 0

        def verify_writable(fd):
            nonlocal synced_files
            if stat.S_ISREG(os.fstat(fd).st_mode):
                os.write(fd, b"")
                synced_files += 1
            return original_fsync(fd)

        with patch("src.core.backup_manager.get_backup_dir", return_value=self.root), \
             patch("os.fsync", side_effect=verify_writable):
            report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
        self.assertEqual((report.restored, report.failed), (1, 0))
        self.assertGreaterEqual(synced_files, 3)
        manifest = json.loads(Path(report.recovery_path, "manifest.json").read_text())
        self.assertEqual(
            Path(report.recovery_path, manifest["files"][0]["recovery_file"]).read_bytes(),
            b"old",
        )

    def test_manifest_sync_failure_aborts_before_writes(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch("os.fsync", side_effect=[None, OSError("manifest sync failed")]):
            with self.assertRaisesRegex(OSError, "manifest sync failed"):
                restore_backup(self.entry, self.config, recovery=True)
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertFalse(list(self.root.glob("restore-recovery-*")))

    @unittest.skipUnless(os.name == "posix", "directory sync is POSIX-specific")
    def test_directory_sync_handles_only_unsupported_errors(self):
        sync_directory = restore_backup.__globals__["_sync_directory"]
        with patch("os.open", side_effect=OSError(errno.EINVAL, "unsupported")):
            sync_directory(self.root)
        with patch("os.open", side_effect=OSError(errno.EIO, "I/O error")):
            with self.assertRaises(OSError):
                sync_directory(self.root)

    def test_snapshot_directories_are_synced_before_restore_writes(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        events = []
        original_replace = __import__("os").replace

        def replace(source, destination, *args, **kwargs):
            events.append(("replace", _replace_destination(destination, kwargs, self.dest)))
            return original_replace(source, destination, *args, **kwargs)

        with patch.dict(restore_backup.__globals__, {
            "get_backup_dir": lambda config: self.root,
            "_sync_directory": lambda path: events.append(("sync", path)),
        }), patch("os.replace", side_effect=replace):
            report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
        self.assertEqual(events, [
            ("sync", Path(report.recovery_path)), ("sync", self.root),
            ("replace", existing),
        ])

    def test_snapshot_directory_sync_failure_aborts_before_writes(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        with patch.dict(restore_backup.__globals__, {
            "get_backup_dir": lambda config: self.root,
            "_sync_directory": MagicMock(side_effect=OSError("directory sync failed")),
        }):
            with self.assertRaisesRegex(OSError, "directory sync failed"):
                restore_backup(self.entry, self.config, recovery=True)
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertFalse(list(self.root.glob("restore-recovery-*")))

    def test_destination_changed_after_snapshot_is_not_overwritten(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        snapshot = restore_backup.__globals__["_create_restore_snapshot"]

        def mutate(mappings, config, restore_digests):
            result = snapshot(mappings, config, restore_digests)
            existing.write_bytes(b"new external data")
            return result

        with patch.dict(restore_backup.__globals__, {
            "get_backup_dir": lambda config: self.root,
            "_create_restore_snapshot": mutate,
        }):
            report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
        self.assertEqual((report.restored, report.failed), (0, 1))
        self.assertEqual(existing.read_bytes(), b"new external data")
        self.assertTrue(Path(report.recovery_path, "manifest.json").is_file())

    def test_interrupted_restore_can_be_safely_rolled_back_from_snapshot(self):
        from src.core.backup_manager import recover_restore_snapshot

        if not self.assert_interrupted_recovery_supported_or_preserves_snapshot():
            return
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        new_file = self.dest / "new"
        self.write_archive(["renamed/existing", "renamed/new"])
        original_stage = restore_backup.__globals__["_stage_restore_file"]
        staged = 0

        def interrupt_after_commit(*args, **kwargs):
            nonlocal staged
            result = original_stage(*args, **kwargs)
            staged += 1
            if staged == 2:
                raise KeyboardInterrupt
            return result

        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch.dict(recover_restore_snapshot.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch.dict(restore_backup.__globals__, {"_stage_restore_file": interrupt_after_commit}):
            with self.assertRaises(KeyboardInterrupt):
                restore_backup(self.entry, self.config, recovery=True)
            snapshots = list(self.root.glob("restore-recovery-*"))
            self.assertEqual(len(snapshots), 1)
            self.assertEqual((existing.read_bytes(), new_file.read_bytes()), (b"data", b"data"))
            self.assertEqual(
                recover_restore_snapshot(snapshots[0], self.entry, self.config),
                2,
            )
            self.assertEqual(
                recover_restore_snapshot(snapshots[0], self.entry, self.config),
                0,
            )

        self.assertEqual(existing.read_bytes(), b"old")
        self.assertFalse(new_file.exists())
        self.assertTrue((snapshots[0] / "manifest.json").is_file())

    def test_interrupted_restore_recovery_preserves_unexpected_external_edits(self):
        from src.core.backup_manager import recover_restore_snapshot

        if not self.assert_interrupted_recovery_supported_or_preserves_snapshot():
            return
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        original_stage = restore_backup.__globals__["_stage_restore_file"]
        interrupted = False

        def interrupt_after_commit(*args, **kwargs):
            nonlocal interrupted
            original_stage(*args, **kwargs)
            if not interrupted:
                interrupted = True
                raise KeyboardInterrupt

        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch.dict(recover_restore_snapshot.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch.dict(restore_backup.__globals__, {"_stage_restore_file": interrupt_after_commit}):
            with self.assertRaises(KeyboardInterrupt):
                restore_backup(self.entry, self.config, recovery=True)
            snapshot = next(self.root.glob("restore-recovery-*"))

        replacement = self.root / "replacement"
        replacement.write_bytes(b"data")
        os.replace(replacement, existing)
        with patch.dict(recover_restore_snapshot.__globals__, {"get_backup_dir": lambda config: self.root}):
            with self.assertRaisesRegex(OSError, "not overwritten"):
                recover_restore_snapshot(snapshot, self.entry, self.config)
        self.assertEqual(existing.read_bytes(), b"data")

    def test_interrupted_restore_does_not_remove_identical_post_crash_file(self):
        from src.core.backup_manager import recover_restore_snapshot

        if not self.assert_interrupted_recovery_supported_or_preserves_snapshot():
            return
        new_file = self.dest / "new"
        self.write_archive(["renamed/new"])
        original_stage = restore_backup.__globals__["_stage_restore_file"]

        def interrupt_after_commit(*args, **kwargs):
            original_stage(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch.dict(recover_restore_snapshot.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch.dict(restore_backup.__globals__, {"_stage_restore_file": interrupt_after_commit}):
            with self.assertRaises(KeyboardInterrupt):
                restore_backup(self.entry, self.config, recovery=True)
            snapshot = next(self.root.glob("restore-recovery-*"))

        replacement = self.root / "replacement"
        replacement.write_bytes(b"data")
        os.replace(replacement, new_file)
        with patch.dict(recover_restore_snapshot.__globals__, {"get_backup_dir": lambda config: self.root}):
            with self.assertRaisesRegex(OSError, "not removed"):
                recover_restore_snapshot(snapshot, self.entry, self.config)
        self.assertEqual(new_file.read_bytes(), b"data")

    @unittest.skipUnless(os.name == "posix", "POSIX file metadata is required")
    def test_interrupted_restore_restores_metadata_when_contents_were_identical(self):
        from src.core.backup_manager import recover_restore_snapshot

        if not self.assert_interrupted_recovery_supported_or_preserves_snapshot():
            return
        existing = self.dest / "existing"
        existing.write_bytes(b"data")
        existing.chmod(0o640)
        original_mtime = 1_600_000_000_000_000_000
        os.utime(existing, ns=(original_mtime, original_mtime))
        original_stat = existing.stat()
        self.write_archive(["renamed/existing"])
        original_stage = restore_backup.__globals__["_stage_restore_file"]
        interrupted = False

        def interrupt_after_commit(*args, **kwargs):
            nonlocal interrupted
            original_stage(*args, **kwargs)
            if not interrupted:
                interrupted = True
                raise KeyboardInterrupt

        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch.dict(recover_restore_snapshot.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch.dict(restore_backup.__globals__, {"_stage_restore_file": interrupt_after_commit}):
            with self.assertRaises(KeyboardInterrupt):
                restore_backup(self.entry, self.config, recovery=True)
            snapshot = next(self.root.glob("restore-recovery-*"))
            self.assertEqual(existing.read_bytes(), b"data")
            self.assertEqual(existing.stat().st_mode & 0o777, 0o600)
            self.assertNotEqual(existing.stat().st_mtime_ns, original_stat.st_mtime_ns)
            self.assertEqual(
                recover_restore_snapshot(snapshot, self.entry, self.config),
                1,
            )

        recovered = existing.stat()
        self.assertEqual(existing.read_bytes(), b"data")
        self.assertEqual(recovered.st_mode & 0o777, original_stat.st_mode & 0o777)
        self.assertEqual(recovered.st_mtime_ns, original_stat.st_mtime_ns)

    def test_interrupted_recovery_refuses_filesystem_without_stable_inode(self):
        from src.core.backup_manager import recover_restore_snapshot

        if not self.assert_interrupted_recovery_supported_or_preserves_snapshot():
            return
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        with patch.dict(restore_backup.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch.dict(recover_restore_snapshot.__globals__, {"get_backup_dir": lambda config: self.root}), \
             patch("src.core.backup_manager._recovery_file_identity", return_value=None):
            report = restore_backup(self.entry, self.config, detailed=True, recovery=True)
            self.assertEqual((report.restored, report.failed), (1, 0))
            with self.assertRaisesRegex(OSError, "not overwritten"):
                recover_restore_snapshot(report.recovery_path, self.entry, self.config)
        self.assertEqual(existing.read_bytes(), b"data")

    def test_unsupported_platform_keeps_manual_snapshot(self):
        with patch("src.core.backup_manager._supports_interrupted_restore_recovery", return_value=False):
            self.assertFalse(self.assert_interrupted_recovery_supported_or_preserves_snapshot())

    def test_non_recovery_restore_does_not_hash_or_create_recovery_journal(self):
        self.write_archive(["renamed/new"])
        with patch("src.core.backup_manager.hashlib.sha256",
                   side_effect=AssertionError("non-recovery restore must not hash payloads")):
            report = restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual((report.restored, report.failed), (1, 0))
        self.assertFalse(list(self.root.glob("restore-recovery-*")))

    @unittest.skipUnless(os.name == "posix", "POSIX directory descriptors are required")
    def test_restore_parent_swapped_to_symlink_during_staging_is_not_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "new").write_bytes(b"external")
        self.write_archive(["renamed/new"])
        original_copy = shutil.copyfileobj
        moved = self.root / "moved-destination"

        def swap_parent(source, destination):
            original_copy(source, destination)
            self.dest.rename(moved)
            self.dest.symlink_to(outside, target_is_directory=True)

        with patch("shutil.copyfileobj", side_effect=swap_parent):
            report = restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual((report.restored, report.failed), (0, 1))
        self.assertEqual((outside / "new").read_bytes(), b"external")
        self.assertFalse((moved / "new").exists())

    def test_path_based_destination_race_is_detected_before_replace(self):
        existing = self.dest / "existing"
        existing.write_bytes(b"old")
        self.write_archive(["renamed/existing"])
        original_copy = shutil.copyfileobj

        def mutate_after_staging(source, staged):
            original_copy(source, staged)
            existing.write_bytes(b"concurrent external update")

        # Windows does not provide the POSIX dir_fd path; exercise its
        # path-based identity-check fallback without changing pathlib behavior.
        with patch.object(os, "supports_dir_fd", set()), \
             patch("shutil.copyfileobj", side_effect=mutate_after_staging):
            report = restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual((report.restored, report.failed), (0, 1))
        self.assertEqual(existing.read_bytes(), b"concurrent external update")

    def test_duplicates_in_unmapped_roots_do_not_block_safe_files(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            self.write_archive(["unknown/a", "unknown/a", "renamed/a"])
        self.assertEqual(preview_restore(self.entry, self.config).duplicate_destinations, 0)
        report = restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual((report.restored, report.skipped), (1, 2))

    def test_manifest_categories_and_changed_archive_are_rechecked(self):
        first = self.root / "one" / "mods"
        second = self.root / "two" / "mods"
        self.config.pnach_path, self.config.cheats_path = str(first), str(second)
        manifest = _BACKUP_MANIFEST_COMMENT + json.dumps({
            "version": 1, "roots": {"first": "pnach_path", "second": "cheats_path"},
        }).encode("ascii")
        self.write_archive(["first/a", "second/b"], manifest)
        preview = preview_restore(self.entry, self.config)
        self.assertEqual((preview.mapped, preview.skipped), (2, 0))
        self.write_archive(["first/../escape", "second/c"], manifest)
        report = restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual((report.restored, report.skipped), (1, 1))
        self.assertEqual((second / "c").read_bytes(), b"data")
        self.assertFalse((self.root / "one" / "escape").exists())

    def test_samples_are_bounded_and_invalid_archive_raises(self):
        self.write_archive([f"renamed/{i}" for i in range(8)] + [f"unknown/{i}" for i in range(8)])
        preview = preview_restore(self.entry, self.config)
        self.assertEqual((preview.mapped, preview.skipped), (8, 8))
        self.assertEqual((len(preview.mapped_paths), len(preview.skipped_paths)), (5, 5))
        self.archive.write_bytes(b"not a zip")
        with self.assertRaises(zipfile.BadZipFile):
            preview_restore(self.entry, self.config)

    def test_existing_directory_destinations_are_counted_and_sampled(self):
        names = [f"renamed/dir-{i}" for i in range(7)]
        for i in range(7):
            (self.dest / f"dir-{i}").mkdir()
        (self.dest / "existing").write_bytes(b"old")
        self.write_archive(names + ["renamed/existing", "renamed/new"])
        preview = preview_restore(self.entry, self.config)
        self.assertEqual((preview.mapped, preview.overwrites, preview.skipped), (9, 1, 0))
        self.assertEqual(preview.destination_conflicts, 7)
        self.assertEqual(len(preview.destination_conflict_paths), 5)
        self.assertIn(str(self.dest / "dir-0"), preview.destination_conflict_paths)
        self.assertTrue((self.dest / "dir-0").is_dir())
        report = restore_backup(self.entry, self.config, detailed=True)
        self.assertEqual((report.restored, report.failed), (2, 7))
        self.assertEqual(len(report.failed_paths), 5)
        self.assertTrue(all(path.startswith("renamed/dir-") for path in report.failed_paths))
        self.assertTrue((self.dest / "dir-0").is_dir())


@unittest.skipUnless(importlib.util.find_spec("PyQt6"), "PyQt6 is not installed")
class RestorePreviewUiTests(unittest.TestCase):
    def test_restore_result_shows_recovery_location(self):
        from src.ui.widgets import BackupManagerDialog

        dialog = BackupManagerDialog.__new__(BackupManagerDialog)
        dialog._set_result = MagicMock()
        dialog._update_actions = MagicMock()
        dialog._refresh_list = MagicMock()
        dialog._operation_details = ""
        dialog._operation_finished(
            "restore", RestoreReport(1, 1, 0, [], "/backups/restore-recovery-test"), "",
        )
        text = dialog._set_result.call_args.args[0]
        self.assertIn("/backups/restore-recovery-test", text)
        self.assertIn("manifest.json", text)
        self.assertIn("Keep this snapshot", text)

    def test_restore_result_surfaces_rollback_failures(self):
        from src.ui.widgets import BackupManagerDialog

        dialog = BackupManagerDialog.__new__(BackupManagerDialog)
        dialog._set_result = MagicMock()
        dialog._update_actions = MagicMock()
        dialog._refresh_list = MagicMock()
        dialog._operation_details = ""
        dialog._operation_finished(
            "restore",
            RestoreReport(
                1, 1, 0, [], "/backups/restore-recovery-test", 0,
                ["/pcsx2/textures/a.png: destination locked"],
            ),
            "",
        )
        text = dialog._set_result.call_args.args[0]
        self.assertIn("Rollback failures (manual recovery required)", text)
        self.assertIn("destination locked", text)

    def test_duplicate_destination_preview_blocks_confirmation(self):
        from src.ui.widgets import BackupManagerDialog

        dialog = BackupManagerDialog.__new__(BackupManagerDialog)
        dialog._preview_context = (BackupEntry("/a", "a", "", 0), object(), "")
        dialog._status_label = MagicMock()
        dialog._set_result = MagicMock()
        dialog._update_actions = MagicMock()
        dialog._confirm_action = MagicMock()
        dialog._start_operation = MagicMock()
        preview = RestorePreview(
            duplicate_destinations=1, duplicate_destination_paths=["/dest/a"],
        )
        dialog._operation_finished("preview", preview, "")
        dialog._confirm_action.assert_not_called()
        dialog._start_operation.assert_not_called()
        self.assertIn("/dest/a", dialog._set_result.call_args.args[0])

    def test_worker_precedes_confirmation_and_uses_frozen_context(self):
        from src.ui.widgets import BackupManagerDialog

        dialog = BackupManagerDialog.__new__(BackupManagerDialog)
        entry = BackupEntry("/archive.zip", "archive.zip", "", 0, file_count=1)
        dialog._selected_entry = MagicMock(return_value=entry)
        dialog._busy = dialog._load_error = ""
        dialog._confirming = False
        dialog._config = SimpleNamespace(textures_path="/original")
        dialog._start_operation = MagicMock()
        dialog._confirm_action = MagicMock(return_value=True)
        dialog._status_label = MagicMock()
        dialog._update_actions = MagicMock()
        with patch("src.core.backup_manager.preview_restore", return_value=RestorePreview(
            1, 1, 1, ["old/a → /original/a"], ["/original/a"], ["bad/a"],
            destination_conflicts=1, destination_conflict_paths=["/original/dir"],
        )) as preview:
            dialog._on_restore()
            kind, work = dialog._start_operation.call_args.args
            self.assertEqual(kind, "preview")
            dialog._confirm_action.assert_not_called()
            dialog._config.textures_path = "/changed"
            result = work()
        self.assertEqual(preview.call_args.args[1].textures_path, "/original")
        with patch("src.core.backup_manager.restore_backup") as restore:
            dialog._operation_finished("preview", result, "")
            text, details = dialog._confirm_action.call_args.args[1:]
            self.assertIn("mapped: 1", text)
            self.assertIn("existing files: 1", text)
            self.assertIn("existing non-file destinations: 1", text)
            self.assertIn("unsafe): 1", text)
            self.assertIn("advisory", text)
            self.assertIn("bad/a", details)
            self.assertIn("/original/dir", details)
            kind, work, _ = dialog._start_operation.call_args.args
            self.assertEqual(kind, "restore")
            work()
        self.assertIs(restore.call_args.args[0], entry)
        self.assertEqual(restore.call_args.args[1].textures_path, "/original")
        self.assertTrue(restore.call_args.kwargs["recovery"])

    def test_preview_failure_or_decline_never_restores(self):
        from src.ui.widgets import BackupManagerDialog

        for error in ("unreadable", ""):
            with self.subTest(error=error):
                dialog = BackupManagerDialog.__new__(BackupManagerDialog)
                dialog._preview_context = (BackupEntry("/a", "a", "", 0), object(), "")
                dialog._status_label = MagicMock()
                dialog._set_result = MagicMock()
                dialog._update_actions = MagicMock()
                dialog._confirm_action = MagicMock(return_value=False)
                dialog._start_operation = MagicMock()
                dialog._operation_finished("preview", RestorePreview(), error)
                dialog._start_operation.assert_not_called()
                if error:
                    dialog._confirm_action.assert_not_called()
                    self.assertIn("No files were changed", dialog._set_result.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

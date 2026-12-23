"""Regression tests for installed PNACH duplicate-CRC merging."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core import conflict_resolver
from src.core.conflict_resolver import auto_fix_conflict, resolve_pnach_conflicts


class TestPnachConflictMerge(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.cheats = root / "cheats"
        self.widescreen = root / "cheats_ws"
        self.cheats.mkdir()
        self.widescreen.mkdir()
        self.keep = self.cheats / "ABCDEF12.pnach"
        self.source = self.widescreen / "ABCDEF12.pnach"

    def conflict(self):
        conflicts = resolve_pnach_conflicts(str(self.cheats), str(self.widescreen))
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].conflict_type, "pnach_duplicate_crc")
        return conflicts[0]

    def test_merge_preserves_all_source_bytes_and_repeated_lines_in_order(self):
        keep = b"// heading\r\npatch=1,EE,00100000,word,11111111"
        source = (
            b"// heading\r\npatch=1,EE,00200000,extended,22222222\r\n"
            b"patch=1,EE,00200000,extended,22222222\r\n"
            b"unrecognized=\xff\r\n"
        )
        self.keep.write_bytes(keep)
        self.source.write_bytes(source)

        ok, message = auto_fix_conflict(self.conflict())

        self.assertTrue(ok, message)
        self.assertEqual(self.keep.read_bytes(), keep + b"\n" + source)
        self.assertFalse(self.source.exists())

    def test_write_failure_leaves_both_files_unchanged(self):
        keep = b"patch=1,EE,00100000,word,11111111\n"
        source = b"patch=1,EE,00200000,word,22222222\n"
        self.keep.write_bytes(keep)
        self.source.write_bytes(source)
        conflict = self.conflict()

        with patch("src.core.conflict_resolver.os.replace", side_effect=OSError("disk full")):
            ok, _ = auto_fix_conflict(conflict)

        self.assertFalse(ok)
        self.assertEqual(self.keep.read_bytes(), keep)
        self.assertEqual(self.source.read_bytes(), source)
        self.assertEqual(list(self.cheats.iterdir()), [self.keep])

    def test_delete_failure_rolls_back_so_retry_does_not_duplicate_source(self):
        keep = b"patch=1,EE,00100000,word,11111111\n"
        source = b"patch=1,EE,00200000,word,22222222\n"
        self.keep.write_bytes(keep)
        self.source.write_bytes(source)
        conflict = self.conflict()

        with patch.object(Path, "unlink", side_effect=OSError("permission denied")):
            ok, message = auto_fix_conflict(conflict)

        self.assertFalse(ok)
        self.assertIn("rolled back", message)
        self.assertEqual(self.keep.read_bytes(), keep)
        self.assertEqual(self.source.read_bytes(), source)
        ok, message = auto_fix_conflict(conflict)
        self.assertTrue(ok, message)
        self.assertEqual(self.keep.read_bytes(), keep + source)

    def test_initial_links_and_special_files_are_rejected(self):
        for target in (self.keep, self.source):
            for kind in ("symlink", "hardlink", "fifo"):
                with self.subTest(target=target, kind=kind):
                    self.keep.write_bytes(b"keep")
                    self.source.write_bytes(b"source")
                    other = target.parent / "other"
                    other.write_bytes(b"other")
                    target.unlink()
                    if kind == "symlink":
                        target.symlink_to(other)
                    elif kind == "hardlink":
                        os.link(other, target)
                    elif hasattr(os, "mkfifo"):
                        os.mkfifo(target)
                    else:
                        other.unlink()
                        continue
                    ok, _ = conflict_resolver._merge_pnach_files(self.keep, self.source)
                    self.assertFalse(ok)
                    self.assertEqual(other.read_bytes(), b"other")
                    target.unlink()
                    other.unlink()

    def test_windows_reparse_points_are_rejected_at_each_snapshot_stage(self):
        class ReparseInfo:
            def __init__(self, info):
                self.info = info
                self.st_file_attributes = getattr(info, "st_file_attributes", 0) | 0x400

            def __getattr__(self, name):
                return getattr(self.info, name)

        for stage in ("before", "opened", "after", "current"):
            with self.subTest(stage=stage):
                self.keep.write_bytes(b"keep")
                self.source.write_bytes(b"source")
                real_lstat = Path.lstat
                real_fstat = os.fstat
                lstat_calls = 0
                fstat_calls = 0

                def lstat(path, *args, **kwargs):
                    nonlocal lstat_calls
                    info = real_lstat(path, *args, **kwargs)
                    lstat_calls += 1
                    if (stage == "before" and lstat_calls == 1
                            or stage == "current" and lstat_calls == 2):
                        return ReparseInfo(info)
                    return info

                def fstat(fd):
                    nonlocal fstat_calls
                    info = real_fstat(fd)
                    fstat_calls += 1
                    if (stage == "opened" and fstat_calls == 1
                            or stage == "after" and fstat_calls == 2):
                        return ReparseInfo(info)
                    return info

                with patch.object(Path, "lstat", autospec=True, side_effect=lstat), \
                        patch.object(conflict_resolver.os, "fstat", side_effect=fstat):
                    ok, _ = conflict_resolver._merge_pnach_files(self.keep, self.source)
                self.assertFalse(ok)
                self.assertEqual(self.keep.read_bytes(), b"keep")
                self.assertEqual(self.source.read_bytes(), b"source")

    def test_merge_same_file_is_rejected_without_writing_or_deleting(self):
        self.keep.write_bytes(b"keep")
        ok, message = conflict_resolver._merge_pnach_files(self.keep, self.keep)
        self.assertFalse(ok)
        self.assertIn("same file", message)
        self.assertEqual(self.keep.read_bytes(), b"keep")

    def test_changes_before_replace_leave_both_files_untouched(self):
        for target in (self.keep, self.source):
            for change in ("bytes", "identity", "symlink"):
                with self.subTest(target=target, change=change):
                    self.keep.write_bytes(b"keep")
                    self.source.write_bytes(b"source")
                    original = target.read_bytes()
                    other = target.parent / "other"
                    real_fsync = os.fsync

                    def mutate(fd):
                        real_fsync(fd)
                        if change == "bytes":
                            target.write_bytes(b"new")
                        else:
                            other.write_bytes(original if change == "identity" else b"new")
                            target.unlink()
                            if change == "identity":
                                other.replace(target)
                            else:
                                target.symlink_to(other)

                    with patch.object(conflict_resolver.os, "fsync", side_effect=mutate):
                        ok, _ = conflict_resolver._merge_pnach_files(self.keep, self.source)
                    self.assertFalse(ok)
                    self.assertEqual(target.read_bytes(), original if change == "identity" else b"new")
                    untouched = self.source if target == self.keep else self.keep
                    self.assertEqual(untouched.read_bytes(), b"source" if target == self.keep else b"keep")
                    target.unlink()
                    if other.exists():
                        other.unlink()

    def test_source_change_after_replace_preserves_source_and_rolls_back(self):
        for change in ("bytes", "identity", "symlink"):
            with self.subTest(change=change):
                self.keep.write_bytes(b"keep")
                self.source.write_bytes(b"source")
                other = self.source.parent / "other"
                real_replace = os.replace
                calls = 0

                def replace(src, dst):
                    nonlocal calls
                    real_replace(src, dst)
                    calls += 1
                    if calls == 1:
                        if change == "bytes":
                            self.source.write_bytes(b"new source")
                        else:
                            other.write_bytes(b"source" if change == "identity" else b"new source")
                            self.source.unlink()
                            if change == "identity":
                                real_replace(other, self.source)
                            else:
                                self.source.symlink_to(other)

                with patch.object(conflict_resolver.os, "replace", side_effect=replace):
                    ok, message = conflict_resolver._merge_pnach_files(self.keep, self.source)
                self.assertFalse(ok)
                self.assertIn("rolled back", message)
                self.assertEqual(self.keep.read_bytes(), b"keep")
                self.assertEqual(self.source.read_bytes(), b"source" if change == "identity" else b"new source")
                self.source.unlink()
                if other.exists():
                    other.unlink()

    def test_keep_change_during_failed_unlink_is_not_rolled_back(self):
        for change in ("bytes", "identity", "symlink"):
            with self.subTest(change=change):
                self.keep.write_bytes(b"keep")
                self.source.write_bytes(b"source")
                other = self.keep.parent / "other"

                def fail_unlink(path):
                    if change == "bytes":
                        self.keep.write_bytes(b"new keep")
                    else:
                        other.write_bytes(b"keep\nsource" if change == "identity" else b"new keep")
                        os.unlink(self.keep)
                        if change == "identity":
                            os.replace(other, self.keep)
                        else:
                            self.keep.symlink_to(other)
                    raise OSError("permission denied")

                with patch.object(Path, "unlink", autospec=True, side_effect=fail_unlink):
                    ok, message = conflict_resolver._merge_pnach_files(self.keep, self.source)
                self.assertFalse(ok)
                self.assertIn("review both files", message)
                self.assertEqual(self.keep.read_bytes(), b"keep\nsource" if change == "identity" else b"new keep")
                self.assertEqual(self.source.read_bytes(), b"source")
                self.keep.unlink()
                if other.exists():
                    other.unlink()

    def test_both_files_changed_after_merge_are_preserved(self):
        self.keep.write_bytes(b"keep")
        self.source.write_bytes(b"source")
        real_replace = os.replace

        def replace_and_change(src, dst):
            real_replace(src, dst)
            self.keep.write_bytes(b"new keep")
            self.source.write_bytes(b"new source")

        with patch.object(conflict_resolver.os, "replace", side_effect=replace_and_change):
            ok, message = conflict_resolver._merge_pnach_files(self.keep, self.source)
        self.assertFalse(ok)
        self.assertIn("review both files", message)
        self.assertEqual(self.keep.read_bytes(), b"new keep")
        self.assertEqual(self.source.read_bytes(), b"new source")

    def test_source_change_during_failed_unlink_is_preserved(self):
        self.keep.write_bytes(b"keep")
        self.source.write_bytes(b"source")

        def fail_unlink(path):
            self.source.write_bytes(b"new source")
            raise OSError("permission denied")

        with patch.object(Path, "unlink", autospec=True, side_effect=fail_unlink):
            ok, message = conflict_resolver._merge_pnach_files(self.keep, self.source)
        self.assertFalse(ok)
        self.assertIn("rolled back", message)
        self.assertEqual(self.keep.read_bytes(), b"keep")
        self.assertEqual(self.source.read_bytes(), b"new source")

    def test_keep_change_before_rollback_replace_is_not_overwritten(self):
        self.keep.write_bytes(b"keep")
        self.source.write_bytes(b"source")
        real_fsync = os.fsync
        calls = 0

        def mutate_on_rollback(fd):
            nonlocal calls
            real_fsync(fd)
            calls += 1
            if calls == 2:
                self.keep.write_bytes(b"new keep")

        with patch.object(Path, "unlink", side_effect=OSError("permission denied")), \
                patch.object(conflict_resolver.os, "fsync", side_effect=mutate_on_rollback):
            ok, message = conflict_resolver._merge_pnach_files(self.keep, self.source)
        self.assertFalse(ok)
        self.assertIn("review both files", message)
        self.assertEqual(self.keep.read_bytes(), b"new keep")
        self.assertEqual(self.source.read_bytes(), b"source")


if __name__ == "__main__":
    unittest.main()

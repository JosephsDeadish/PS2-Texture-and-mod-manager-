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

    def symlink_or_skip(self, link, target):
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Symlink creation unavailable; enable symlink privileges: {exc}")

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

    def test_change_before_replace_preserves_both_files(self):
        for changed in ("keep", "source", "replace_keep", "replace_source"):
            with self.subTest(changed=changed):
                self.keep.write_bytes(b"keep")
                self.source.write_bytes(b"source")
                target = self.keep if "keep" in changed else self.source
                original_fsync = os.fsync

                def mutate(fd):
                    original_fsync(fd)
                    if changed.startswith("replace"):
                        replacement = target.with_suffix(".replacement")
                        replacement.write_bytes(target.read_bytes())
                        os.replace(replacement, target)
                    else:
                        target.write_bytes(b"new user bytes")

                with patch.object(conflict_resolver.os, "fsync", side_effect=mutate):
                    ok, _ = conflict_resolver._merge_pnach_files(self.keep, self.source)
                self.assertFalse(ok)
                self.assertEqual(target.read_bytes(), b"keep" if changed == "replace_keep"
                                 else b"source" if changed == "replace_source"
                                 else b"new user bytes")
                other = self.source if target == self.keep else self.keep
                self.assertEqual(other.read_bytes(), b"source" if other == self.source else b"keep")

    def test_changed_source_after_replace_is_preserved_and_merge_rolled_back(self):
        for change in ("edit", "replace", "symlink"):
            with self.subTest(change=change):
                self.keep.write_bytes(b"keep")
                self.source.write_bytes(b"source")
                target = self.source.with_suffix(".target")
                link = self.source.with_suffix(".link")
                if change == "symlink":
                    target.write_bytes(b"target")
                    self.symlink_or_skip(link, target)
                original_replace = os.replace

                def mutate(src, dst):
                    original_replace(src, dst)
                    if change == "edit":
                        self.source.write_bytes(b"new source")
                    else:
                        self.source.unlink()
                        if change == "replace":
                            self.source.write_bytes(b"source")
                        else:
                            original_replace(link, self.source)

                # Only mutate after the merge, not after its rollback.
                calls = []

                def replace_once(src, dst):
                    if not calls:
                        calls.append(True)
                        mutate(src, dst)
                    else:
                        original_replace(src, dst)

                with patch.object(conflict_resolver.os, "replace", side_effect=replace_once):
                    ok, message = conflict_resolver._merge_pnach_files(self.keep, self.source)
                self.assertFalse(ok)
                self.assertIn("rolled back", message)
                self.assertEqual(self.keep.read_bytes(), b"keep")
                self.assertEqual(self.source.read_bytes(), b"new source" if change == "edit"
                                 else b"source" if change == "replace" else b"target")
                if change == "symlink":
                    self.assertTrue(self.source.is_symlink())
                    self.source.unlink()
                    target.unlink()

    def test_keep_changed_after_replace_is_preserved_and_source_not_deleted(self):
        for change in ("edit", "replace"):
            with self.subTest(change=change):
                self.keep.write_bytes(b"keep")
                self.source.write_bytes(b"source")
                original_replace = os.replace

                def mutate(src, dst):
                    original_replace(src, dst)
                    if change == "edit":
                        self.keep.write_bytes(b"new keep")
                    else:
                        replacement = self.keep.with_suffix(".replacement")
                        replacement.write_bytes(b"keep\nsource")
                        original_replace(replacement, self.keep)

                with patch.object(conflict_resolver.os, "replace", side_effect=mutate):
                    ok, message = conflict_resolver._merge_pnach_files(self.keep, self.source)
                self.assertFalse(ok)
                self.assertIn("manual review", message)
                self.assertEqual(self.keep.read_bytes(), b"new keep" if change == "edit"
                                 else b"keep\nsource")
                self.assertEqual(self.source.read_bytes(), b"source")

    def test_keep_changed_during_unlink_or_rollback_is_preserved(self):
        for change in ("unlink", "rollback"):
            with self.subTest(change=change):
                self.keep.write_bytes(b"keep")
                self.source.write_bytes(b"source")
                original_fsync = os.fsync
                calls = []

                def fsync(fd):
                    original_fsync(fd)
                    calls.append(True)
                    if change == "rollback" and len(calls) == 2:
                        self.keep.write_bytes(b"new keep")

                def unlink(_path):
                    if change == "unlink":
                        self.keep.write_bytes(b"new keep")
                        self.source.write_bytes(b"new source")
                    raise OSError("permission denied")

                with patch.object(conflict_resolver.os, "fsync", side_effect=fsync), \
                     patch.object(Path, "unlink", autospec=True, side_effect=unlink):
                    ok, message = conflict_resolver._merge_pnach_files(self.keep, self.source)
                self.assertFalse(ok)
                self.assertIn("manual review", message)
                self.assertEqual(self.keep.read_bytes(), b"new keep")
                self.assertEqual(self.source.read_bytes(), b"new source" if change == "unlink"
                                 else b"source")

    def test_links_and_special_files_are_rejected(self):
        for which in ("keep", "source"):
            for kind in ("symlink", "fifo"):
                with self.subTest(which=which, kind=kind):
                    if kind == "fifo" and not hasattr(os, "mkfifo"):
                        continue
                    self.keep.write_bytes(b"keep")
                    self.source.write_bytes(b"source")
                    path = self.keep if which == "keep" else self.source
                    target = path.with_suffix(".target")
                    path.unlink()
                    if kind == "symlink":
                        target.write_bytes(b"target")
                        self.symlink_or_skip(path, target)
                    else:
                        os.mkfifo(path)
                    ok, _ = conflict_resolver._merge_pnach_files(self.keep, self.source)
                    self.assertFalse(ok)
                    if kind == "symlink":
                        self.assertEqual(target.read_bytes(), b"target")
                    path.unlink()
                    if target.exists():
                        target.unlink()

    def test_hardlinked_inputs_are_rejected(self):
        self.keep.write_bytes(b"keep")
        try:
            os.link(self.keep, self.source)
        except (OSError, NotImplementedError, AttributeError) as exc:
            self.skipTest(f"Hard links unavailable on this filesystem: {exc}")
        ok, _ = conflict_resolver._merge_pnach_files(self.keep, self.source)
        self.assertFalse(ok)
        self.assertEqual(self.keep.read_bytes(), b"keep")
        self.assertEqual(self.source.read_bytes(), b"keep")

    def test_regular_mode_reparse_metadata_is_rejected_at_each_snapshot_check(self):
        self.keep.write_bytes(b"keep")
        real_lstat = Path.lstat
        real_fstat = os.fstat

        class ReparseInfo:
            st_file_attributes = 0x400

            def __init__(self, info):
                self.info = info

            def __getattr__(self, name):
                return getattr(self.info, name)

        for phase in ("initial", "opened", "after_read", "current"):
            with self.subTest(phase=phase):
                lstats = []
                fstats = []

                def lstat(path, *args, **kwargs):
                    info = real_lstat(path, *args, **kwargs)
                    lstats.append(True)
                    return ReparseInfo(info) if (
                        (phase == "initial" and len(lstats) == 1)
                        or (phase == "current" and len(lstats) == 2)
                    ) else info

                def fstat(fd):
                    info = real_fstat(fd)
                    fstats.append(True)
                    return ReparseInfo(info) if (
                        (phase == "opened" and len(fstats) == 1)
                        or (phase == "after_read" and len(fstats) == 2)
                    ) else info

                with patch.object(Path, "lstat", autospec=True, side_effect=lstat), \
                     patch.object(conflict_resolver.os, "fstat", side_effect=fstat):
                    with self.assertRaises(OSError):
                        conflict_resolver._pnach_snapshot(self.keep)
                self.assertEqual(self.keep.read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()

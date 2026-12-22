"""Recovery and retry behavior for managed patch deployments."""

import shutil
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.core.mod_manager import ModManager
from src.models.mod import ModInfo, ModType


class PatchDeploymentRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.target = self.root / "target"
        self.mods = []
        db = MagicMock()
        db.all.side_effect = lambda: list(self.mods)
        db.by_type.side_effect = lambda kind: [m for m in self.mods if m.mod_type == kind]
        self.manager = ModManager(db)

    def add_patch(self, name, contents, kind=ModType.PNACH, priority=0):
        source = self.root / f"source{len(self.mods)}"
        source.mkdir()
        (source / name).write_bytes(contents)
        mod = ModInfo(str(len(self.mods)), "Patch", kind, str(source), enabled=True, priority=priority)
        self.mods.append(mod)
        return mod, source / name

    def deploy(self, kind=ModType.PNACH):
        return self.manager.deploy(kind, str(self.target))

    def test_partial_copy_and_replace_failures_preserve_outputs_and_retry(self):
        for kind in (ModType.PNACH, ModType.CHEAT):
            for name in ("ABCDEF12.pnach", "custom.pnach"):
                for failure in ("copy", "replace"):
                    with self.subTest(kind=kind, name=name, failure=failure):
                        with tempfile.TemporaryDirectory() as root:
                            self.root = Path(root)
                            self.target = self.root / "target"
                            self.mods.clear()
                            mod, source = self.add_patch(name, b"old", kind)
                            self.deploy(kind)
                            destination = self.target / name
                            record = mod.deployed_files[str(destination.resolve())].copy()
                            source.write_bytes(b"updated content")

                            def partial_copy(src, dst, *args, **kwargs):
                                Path(dst).write_bytes(b"partial")
                                raise OSError("disk full")

                            operation = "shutil.copy2" if failure == "copy" else "os.replace"
                            error = partial_copy if failure == "copy" else OSError("locked")
                            with patch(f"src.core.mod_manager.{operation}", side_effect=error):
                                with self.assertRaises(OSError):
                                    self.deploy(kind)
                            self.assertEqual(destination.read_bytes(), b"old")
                            self.assertEqual(mod.deployed_files[str(destination.resolve())], record)
                            self.assertEqual(list(self.target.glob("*.tmp")), [])
                            self.assertEqual(self.deploy(kind), (1, []))
                            self.assertEqual(destination.read_bytes(), b"updated content")

    def test_partial_copy_to_new_destination_leaves_no_file(self):
        self.add_patch("custom.pnach", b"new")

        def partial_copy(src, dst, *args, **kwargs):
            Path(dst).write_bytes(b"partial")
            raise OSError("disk full")

        with patch("src.core.mod_manager.shutil.copy2", side_effect=partial_copy):
            with self.assertRaises(OSError):
                self.deploy()
        self.assertFalse((self.target / "custom.pnach").exists())
        self.assertEqual(list(self.target.glob("*.tmp")), [])
        self.assertEqual(self.deploy(), (1, []))

    def test_insufficient_space_preserves_existing_patch_and_allows_retry(self):
        _, source = self.add_patch("custom.pnach", b"old")
        self.deploy()
        destination = self.target / "custom.pnach"
        source.write_bytes(b"updated content")
        with patch("src.core.mod_manager.shutil.disk_usage",
                   return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(OSError, "Insufficient disk space"):
                self.deploy()
        self.assertEqual(destination.read_bytes(), b"old")
        self.assertEqual(list(self.target.glob("*.tmp")), [])
        self.assertEqual(self.deploy(), (1, []))
        self.assertEqual(destination.read_bytes(), b"updated content")

    def test_merged_output_write_failure_does_not_fall_back(self):
        self.add_patch("ABCDEF12.pnach", b"first", priority=1)
        self.add_patch("ABCDEF12.pnach", b"second")

        def merge(paths, tmp, game_crc, *, strict):
            merged = Path(tmp) / "merged"
            merged.write_bytes(b"merged")
            return str(merged)

        with patch("src.core.pnach.merge_pnach_files", side_effect=merge) as merger, \
             patch("src.core.mod_manager.os.replace", side_effect=OSError("locked")):
            with self.assertRaisesRegex(OSError, "locked"):
                self.deploy()
        self.assertEqual(merger.call_count, 1)
        self.assertFalse((self.target / "ABCDEF12.pnach").exists())
        self.assertEqual(list(self.target.iterdir()), [])
        with patch("src.core.pnach.merge_pnach_files", side_effect=merge):
            self.assertEqual(self.deploy(), (1, []))
        self.assertEqual((self.target / "ABCDEF12.pnach").read_bytes(), b"merged")

    def test_merge_fallback_is_retried_when_sources_are_unchanged(self):
        self.add_patch("ABCDEF12.pnach", b"first", priority=1)
        self.add_patch("ABCDEF12.pnach", b"second")
        with patch("src.core.pnach.merge_pnach_files", side_effect=ValueError("bad merge")):
            count, warnings = self.deploy()
        self.assertEqual(count, 1)
        self.assertTrue(warnings)
        self.assertEqual((self.target / "ABCDEF12.pnach").read_bytes(), b"first")

        def merge(paths, tmp, game_crc, *, strict):
            merged = Path(tmp) / "merged"
            merged.write_bytes(b"merged")
            return str(merged)

        with patch("src.core.pnach.merge_pnach_files", side_effect=merge):
            self.assertEqual(self.deploy(), (1, []))
        self.assertEqual((self.target / "ABCDEF12.pnach").read_bytes(), b"merged")

    def test_unsupported_merge_input_falls_back_without_silent_data_loss(self):
        first = b"patch=1,EE,00000001,word,11111111\n"
        second = b"patch=1,EE,00000002,word,22222222\n"
        for invalid in (b"patch=1,EE,not-an-address,word,22222222\n",
                        b"unsupported=directive\n", b"// invalid utf8: \xff\n"):
            for invalid_first in (True, False):
                with self.subTest(invalid=invalid, invalid_first=invalid_first), \
                     tempfile.TemporaryDirectory() as root:
                    self.root = Path(root)
                    self.target = self.root / "target"
                    self.mods.clear()
                    _, source = self.add_patch(
                        "ABCDEF12.pnach", invalid if invalid_first else first, priority=1,
                    )
                    _, other = self.add_patch(
                        "ABCDEF12.pnach", second if invalid_first else invalid,
                    )
                    count, warnings = self.deploy()
                    self.assertEqual(count, 1)
                    self.assertTrue(any("Failed to merge" in warning for warning in warnings))
                    self.assertEqual(
                        (self.target / "ABCDEF12.pnach").read_bytes(),
                        invalid if invalid_first else first,
                    )
                    source.write_bytes(first)
                    other.write_bytes(second)
                    self.assertEqual(self.deploy(), (1, []))
                    output = (self.target / "ABCDEF12.pnach").read_bytes()
                    self.assertIn(first.strip(), output)
                    self.assertIn(second.strip(), output)

    def test_merge_fallback_partial_copy_preserves_previous_output(self):
        self.add_patch("ABCDEF12.pnach", b"first", priority=1)
        self.add_patch("ABCDEF12.pnach", b"second")
        with patch("src.core.pnach.merge_pnach_files", side_effect=ValueError("bad merge")):
            self.deploy()
        destination = self.target / "ABCDEF12.pnach"

        def partial_copy(src, dst, *args, **kwargs):
            Path(dst).write_bytes(b"partial")
            raise OSError("disk full")

        with patch("src.core.pnach.merge_pnach_files", side_effect=ValueError("bad merge")), \
             patch("src.core.mod_manager.shutil.copy2", side_effect=partial_copy):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.deploy()
        self.assertEqual(destination.read_bytes(), b"first")
        self.assertEqual(list(self.target.glob("*.tmp")), [])

    def test_later_write_failure_allows_retry_and_preserves_detected_file(self):
        first, first_source = self.add_patch("ABCDEF12.pnach", b"first")
        second, second_source = self.add_patch("12345678.pnach", b"second")
        self.deploy()
        external = self.target / "external.pnach"
        external.write_bytes(b"external")
        self.mods.append(ModInfo(
            "detected", "Detected", ModType.PNACH, str(external),
            enabled=True, discovered=True,
        ))
        first_source.write_bytes(b"first updated")
        second_source.write_bytes(b"second updated")
        original_replace = __import__("os").replace

        def replace(src, dst):
            if Path(dst) == self.target / "12345678.pnach":
                raise OSError("destination locked")
            return original_replace(src, dst)

        with patch("src.core.mod_manager.os.replace", side_effect=replace):
            with self.assertRaisesRegex(OSError, "destination locked"):
                self.deploy()
        self.assertEqual((self.target / "ABCDEF12.pnach").read_bytes(), b"first updated")
        self.assertEqual((self.target / "12345678.pnach").read_bytes(), b"second")
        self.assertEqual(external.read_bytes(), b"external")
        self.assertTrue(self.manager._owner(self.target / "ABCDEF12.pnach")[0] is first)
        self.assertTrue(self.manager._owner(self.target / "12345678.pnach")[0] is second)
        self.assertEqual(self.deploy(), (1, []))
        self.assertEqual((self.target / "12345678.pnach").read_bytes(), b"second updated")
        self.assertEqual(external.read_bytes(), b"external")

    def test_external_replacement_is_never_overwritten(self):
        _, source = self.add_patch("custom.pnach", b"old")
        self.deploy()
        destination = self.target / "custom.pnach"
        destination.write_bytes(b"external content")
        source.write_bytes(b"new")
        count, warnings = self.deploy()
        self.assertEqual(count, 0)
        self.assertTrue(any("unowned or modified" in warning for warning in warnings))
        self.assertEqual(destination.read_bytes(), b"external content")

    def test_source_changed_during_copy_is_retried(self):
        for kind, name in ((ModType.PNACH, "ABCDEF12.pnach"),
                           (ModType.PNACH, "custom.pnach"),
                           (ModType.TEXTURE_PACK, "texture.png")):
            with self.subTest(kind=kind, name=name), tempfile.TemporaryDirectory() as root:
                self.root = Path(root)
                self.target = self.root / "target"
                self.mods.clear()
                mod, source = self.add_patch(name, b"old", kind)
                original_copy = shutil.copy2

                def copy_then_change(src, dst, *args, **kwargs):
                    result = original_copy(src, dst, *args, **kwargs)
                    source.write_bytes(b"new content")
                    return result

                with patch("src.core.mod_manager.shutil.copy2", side_effect=copy_then_change):
                    self.assertEqual(self.deploy(kind), (1, []))
                destination = self.target / name
                self.assertEqual(destination.read_bytes(), b"old")
                self.assertIs(self.manager._owner(destination)[0], mod)
                self.assertEqual(self.deploy(kind), (1, []))
                self.assertEqual(destination.read_bytes(), b"new content")

    def test_source_removed_after_copy_does_not_lose_ownership(self):
        mod, source = self.add_patch("custom.pnach", b"old")
        original_copy = shutil.copy2

        def copy_then_remove(src, dst, *args, **kwargs):
            result = original_copy(src, dst, *args, **kwargs)
            source.unlink()
            return result

        with patch("src.core.mod_manager.shutil.copy2", side_effect=copy_then_remove):
            self.assertEqual(self.deploy(), (1, []))
        destination = self.target / "custom.pnach"
        self.assertEqual(destination.read_bytes(), b"old")
        self.assertIs(self.manager._owner(destination)[0], mod)
        self.manager.db.save.assert_called()
        source.write_bytes(b"new content")
        self.assertEqual(self.deploy(), (1, []))
        self.assertEqual(destination.read_bytes(), b"new content")

    def test_source_changed_during_merge_is_retried(self):
        _, first = self.add_patch("ABCDEF12.pnach", b"first", priority=1)
        _, second = self.add_patch("ABCDEF12.pnach", b"second")

        def merge_then_change(paths, tmp, game_crc, *, strict):
            merged = Path(tmp) / "merged"
            merged.write_bytes(first.read_bytes() + second.read_bytes())
            second.write_bytes(b"updated second")
            return str(merged)

        with patch("src.core.pnach.merge_pnach_files", side_effect=merge_then_change):
            self.assertEqual(self.deploy(), (1, []))
        destination = self.target / "ABCDEF12.pnach"
        self.assertEqual(destination.read_bytes(), b"firstsecond")

        def merge(paths, tmp, game_crc, *, strict):
            merged = Path(tmp) / "merged"
            merged.write_bytes(first.read_bytes() + second.read_bytes())
            return str(merged)

        with patch("src.core.pnach.merge_pnach_files", side_effect=merge):
            self.assertEqual(self.deploy(), (1, []))
        self.assertEqual(destination.read_bytes(), b"firstupdated second")

    def test_cover_source_changed_during_copy_is_retried(self):
        def image(color):
            def chunk(kind, data):
                return (struct.pack(">I", len(data)) + kind + data
                        + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff))
            return (b"\x89PNG\r\n\x1a\n"
                    + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
                    + chunk(b"IDAT", zlib.compress(b"\x00" + color))
                    + chunk(b"IEND", b""))

        for serial in ("", "SLUS-20062"):
            with self.subTest(serial=serial), tempfile.TemporaryDirectory() as root:
                self.root = Path(root)
                self.target = self.root / "target"
                self.mods.clear()
                old, new = image(b"\xff\xff\xff"), image(b"\x00\x00\x00")
                mod, source = self.add_patch("cover.png", old, ModType.COVER_ART)
                mod.path = str(source)
                mod.game_id = serial
                original_copy = shutil.copy2

                def copy_then_change(src, dst, *args, **kwargs):
                    result = original_copy(src, dst, *args, **kwargs)
                    source.write_bytes(new)
                    return result

                with patch("src.core.mod_manager.shutil.copy2", side_effect=copy_then_change):
                    count, _ = self.deploy(ModType.COVER_ART)
                self.assertEqual(count, 1)
                destination = self.target / (f"{serial}.png" if serial else "cover.png")
                self.assertEqual(destination.read_bytes(), old)
                count, _ = self.deploy(ModType.COVER_ART)
                self.assertEqual(count, 1)
                self.assertEqual(destination.read_bytes(), new)


if __name__ == "__main__":
    unittest.main()

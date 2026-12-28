"""Focused tests for manual installed-content scan diagnostics."""

import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.installed_scanner import ScanDiagnostics, scan_all
from src.models.mod import AppConfig


class InstalledScanDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()

    def test_empty_success_and_legacy_api(self):
        diagnostics = ScanDiagnostics()
        config = AppConfig(pnach_path=str(self.root))
        self.assertEqual(scan_all(config), [])
        self.assertEqual(scan_all(config, set(), lightweight=True, diagnostics=diagnostics), [])
        self.assertEqual(diagnostics.total_errors, 0)
        self.assertEqual(diagnostics.errors, [])

    def test_configured_missing_invalid_and_inaccessible_sources(self):
        bad_file = self.root / "file"
        bad_file.write_text("not a directory")
        denied = self.root / "denied"
        denied.mkdir()
        config = AppConfig(textures_path=str(self.root / "missing"),
                           pnach_path=str(bad_file), cheats_path=str(denied))
        diagnostics = ScanDiagnostics()
        original = Path.iterdir

        def iterdir(path):
            if path == denied:
                raise OSError(errno.EACCES, "denied", str(path))
            return original(path)

        with patch.object(Path, "iterdir", iterdir):
            self.assertEqual(scan_all(config, diagnostics=diagnostics), [])
        self.assertEqual(diagnostics.total_errors, 3)
        details = dict(diagnostics.errors)
        self.assertIn("does not exist", details["texture packs"])
        self.assertIn("not a directory", details["PNACH files"])
        self.assertIn("denied", details["cheats"])
        self.assertNotIn("cover art", details)

    def test_nested_walk_failure_keeps_other_results_and_owned_exclusions(self):
        textures = self.root / "textures"
        replacements = textures / "SLUS-00001" / "replacements"
        replacements.mkdir(parents=True)
        good = textures / "SLUS-00002" / "replacements"
        good.mkdir(parents=True)
        (good / "new.png").write_bytes(b"new")
        patches = self.root / "patches"
        patches.mkdir()
        owned = patches / "AAAAAAAA.pnach"
        owned.write_bytes(b"owned")
        (patches / "BBBBBBBB.pnach").write_bytes(b"new")
        real_walk = os.walk

        def walk(path, *args, **kwargs):
            if Path(path) == replacements:
                yield str(replacements), ["nested"], []
                kwargs["onerror"](PermissionError(errno.EACCES, "denied", str(replacements / "nested")))
            else:
                yield from real_walk(path, *args, **kwargs)

        config = AppConfig(textures_path=str(textures), pnach_path=str(patches))
        for lightweight in (True, False):
            with self.subTest(lightweight=lightweight):
                diagnostics = ScanDiagnostics()
                with patch("src.core.texture_scanner.os.walk", side_effect=walk):
                    items = scan_all(config, {str(owned)}, lightweight=lightweight,
                                     diagnostics=diagnostics)
                self.assertEqual({item.name for item in items},
                                 {"SLUS-00002 Texture Pack", "BBBBBBBB.pnach"})
                self.assertEqual(diagnostics.total_errors, 1)
                self.assertEqual(diagnostics.errors[0][0], "texture packs")
                self.assertIn("nested", diagnostics.errors[0][1])
        self.assertEqual(owned.read_bytes(), b"owned")

    def test_item_error_does_not_discard_previously_found_items(self):
        for name in ("AAAAAAAA.pnach", "BBBBBBBB.pnach", "CCCCCCCC.pnach"):
            (self.root / name).write_bytes(b"x")
        failed = self.root / "BBBBBBBB.pnach"
        original = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == failed:
                raise OSError("resolve failed")
            return original(path, *args, **kwargs)

        diagnostics = ScanDiagnostics()
        with patch.object(Path, "resolve", resolve):
            items = scan_all(AppConfig(pnach_path=str(self.root)), diagnostics=diagnostics)
        self.assertEqual([item.name for item in items], ["AAAAAAAA.pnach", "CCCCCCCC.pnach"])
        self.assertEqual(diagnostics.total_errors, 1)
        self.assertIn("BBBBBBBB.pnach", diagnostics.errors[0][1])

    def test_root_stat_failure_and_other_source_survives(self):
        patches = self.root / "patches"
        patches.mkdir()
        (patches / "AAAAAAAA.pnach").write_bytes(b"keep")
        denied = self.root / "denied"
        denied.mkdir()
        original = Path.stat

        def stat_path(path, *args, **kwargs):
            if path == denied:
                raise PermissionError("stat denied")
            return original(path, *args, **kwargs)

        diagnostics = ScanDiagnostics()
        with patch.object(Path, "stat", stat_path):
            items = scan_all(AppConfig(textures_path=str(denied), pnach_path=str(patches)),
                             diagnostics=diagnostics)
        self.assertEqual([item.name for item in items], ["AAAAAAAA.pnach"])
        self.assertEqual(diagnostics.total_errors, 1)
        self.assertIn("stat denied", diagnostics.errors[0][1])

    def test_failing_source_is_reported_after_many_other_errors(self):
        diagnostics = ScanDiagnostics()
        for _ in range(10):
            diagnostics.add("texture packs", "unreadable")
        diagnostics.add("cover art", "unreadable")
        self.assertEqual(diagnostics.sources, {"texture packs": 10, "cover art": 1})
        self.assertEqual(len(diagnostics.errors), 5)

    def test_error_sample_is_bounded(self):
        diagnostics = ScanDiagnostics()
        for _ in range(1000):
            diagnostics.add("x" * 1000, "y" * 1000)
        self.assertEqual(diagnostics.total_errors, 1000)
        self.assertLessEqual(len(diagnostics.errors), 5)
        self.assertLessEqual(len(diagnostics.errors[0][0]), 80)
        self.assertLessEqual(len(diagnostics.errors[0][1]), 200)
        for i in range(100):
            diagnostics.add(str(i), "failure")
        self.assertLessEqual(len(diagnostics.sources), 5)

    def test_full_texture_scan_continues_after_resolve_runtime_error(self):
        from src.core import texture_scanner

        replacements = self.root / "SLUS-00001" / "replacements"
        replacements.mkdir(parents=True)
        bad = replacements / "bad.png"
        good = replacements / "good.png"
        bad.write_bytes(b"bad")
        good.write_bytes(b"good")
        original = texture_scanner._resolved_path

        def resolve(path, parents):
            if path == bad:
                raise RuntimeError("symlink loop")
            return original(path, parents)

        diagnostics = ScanDiagnostics()
        with patch.object(texture_scanner, "_resolved_path", resolve):
            items = scan_all(AppConfig(textures_path=str(self.root)), {str(self.root / "owned")},
                             diagnostics=diagnostics)
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0].file_count, items[0].size_bytes), (1, 4))
        self.assertEqual(diagnostics.total_errors, 1)
        self.assertIn("symlink loop", diagnostics.errors[0][1])

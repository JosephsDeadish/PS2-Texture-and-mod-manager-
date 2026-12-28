"""Reproducible installed-texture benchmark; opt in with --benchmark."""

import argparse
import cProfile
import io
import json
import os
import platform
import pstats
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.installed_scanner import ScanDiagnostics, scan_all
from src.core import texture_scanner
from src.core.scan_diagnostics import ScanCancelled
from src.models.mod import AppConfig


class TextureResolutionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix=".texture-test-", dir=".")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.pack = self.root / "textures" / "SLUS-00001" / "replacements"
        self.pack.mkdir(parents=True)
        self.config = AppConfig(textures_path=str(self.pack.parent.parent))

    def _symlink(self, link, target, **kwargs):
        try:
            link.symlink_to(target, **kwargs)
        except OSError as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")

    def test_sibling_resolution_is_shared(self):
        siblings = [self.pack / name for name in ("one.dds", "two.dds")]
        for path in siblings:
            path.write_bytes(b"texture")
        original = Path.resolve
        calls = []

        def resolve(path, *args, **kwargs):
            calls.append(path)
            return original(path, *args, **kwargs)

        with patch.object(Path, "resolve", resolve):
            parents = {}
            for path in siblings:
                self.assertEqual(texture_scanner._resolved_path(path, parents), str(path))
        self.assertEqual(calls, siblings if os.name == "nt" else [self.pack])

    def test_file_symlink_targets_are_not_cached(self):
        owned = self.pack / "owned.dds"
        owned.write_bytes(b"owned")
        alias = self.pack / "alias.dds"
        self._symlink(alias, owned.name)
        new = self.pack / "new.dds"
        new.write_bytes(b"new")
        parents = {}
        original = Path.resolve
        calls = []

        def resolve(path, *args, **kwargs):
            calls.append(path)
            return original(path, *args, **kwargs)

        with patch.object(Path, "resolve", resolve):
            self.assertEqual(texture_scanner._resolved_path(owned, parents), str(owned))
            self.assertEqual(texture_scanner._resolved_path(new, parents), str(new))
            self.assertEqual(texture_scanner._resolved_path(alias, parents), str(owned))
            alias.unlink()
            self._symlink(alias, new.name)
            self.assertEqual(texture_scanner._resolved_path(alias, parents), str(new))
        self.assertEqual(calls.count(alias), 2)

    def test_windows_uses_full_resolution_for_canonical_leaf_casing(self):
        path = self.pack / "UPPER.dds"
        path.write_bytes(b"texture")
        canonical = self.pack / "upper.dds"
        with patch.object(texture_scanner.os, "name", "nt"), \
             patch.object(Path, "resolve", return_value=canonical) as resolve:
            self.assertEqual(texture_scanner._resolved_path(path, {}), str(canonical))
        resolve.assert_called_once_with()

    def test_symlink_aliases_owned_files_and_detected_content_remain_safe(self):
        owned = self.pack / "owned.dds"
        owned.write_bytes(b"owned")
        self._symlink(self.pack / "owned-alias.dds", owned.name)
        unmanaged = self.pack / "new.dds"
        unmanaged.write_bytes(b"new")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "ignored.dds").write_bytes(b"not traversed")
        self._symlink(self.pack / "directory-link", outside, target_is_directory=True)
        root_alias = self.root / "texture-alias"
        self._symlink(root_alias, self.pack.parent.parent, target_is_directory=True)
        managed_alias = self.root / "managed-alias"
        self._symlink(managed_alias, self.pack, target_is_directory=True)
        tracked = {str(managed_alias / owned.name)}
        before = {p: p.read_bytes() for p in (owned, unmanaged, outside / "ignored.dds")}
        for root in (self.pack.parent.parent, root_alias):
            for lightweight in (True, False):
                with self.subTest(root=root, lightweight=lightweight):
                    diagnostics = ScanDiagnostics()
                    items = scan_all(AppConfig(textures_path=str(root)), tracked,
                                     lightweight=lightweight, diagnostics=diagnostics)
                    self.assertEqual(len(items), 1)
                    self.assertEqual(items[0].file_count, 1)
                    self.assertEqual(items[0].size_bytes, 0 if lightweight else 3)
                    if lightweight:
                        self.assertEqual(items[0].unmanaged_file.resolve(), unmanaged)
                    self.assertEqual(diagnostics.total_errors, 0)
                    self.assertEqual(scan_all(AppConfig(textures_path=str(root)),
                                              {str(managed_alias)}), [])
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertTrue((self.pack / "owned-alias.dds").is_symlink())
        self.assertTrue((self.pack / "directory-link").is_symlink())
        self.assertFalse(any(self.root.rglob("*.json")))

    def test_all_owned_files_and_missing_paths_stay_excluded(self):
        owned = self.pack / "owned.dds"
        owned.write_bytes(b"owned")
        tracked = {str(owned), str(self.pack / "missing.dds")}
        for lightweight in (True, False):
            self.assertEqual(scan_all(self.config, tracked, lightweight=lightweight), [])
        # A scan-local cache cannot hide a new unmanaged file on the next scan.
        new = self.pack / "new.dds"
        new.write_bytes(b"new")
        for lightweight in (True, False):
            items = scan_all(self.config, tracked, lightweight=lightweight)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].file_count, 1)
            if lightweight:
                self.assertEqual(items[0].unmanaged_file, new)
        for path in (self.pack / "..", self.pack / "missing.dds", Path(".")):
            self.assertEqual(texture_scanner._resolved_path(path, {}), str(path.resolve()))

    def test_real_symlink_loop_warns_without_losing_other_packs(self):
        loop = self.pack / "loop.dds"
        self._symlink(loop, loop.name)
        other = self.pack.parent.parent / "SLUS-00002" / "replacements"
        other.mkdir(parents=True)
        (other / "good.dds").write_bytes(b"good")
        for lightweight in (True, False):
            diagnostics = ScanDiagnostics()
            items = scan_all(self.config, {str(self.root / "missing")},
                             lightweight=lightweight, diagnostics=diagnostics)
            self.assertEqual([item.serial for item in items], ["SLUS-00002"])
            self.assertEqual(diagnostics.total_errors, 1)
            self.assertEqual(diagnostics.errors[0][0], "texture packs")
            self.assertIn("loop.dds", diagnostics.errors[0][1])

    def test_parent_access_error_reports_warning_and_keeps_other_content(self):
        denied = self.pack / "denied"
        denied.mkdir()
        (denied / "bad.dds").write_bytes(b"bad")
        (self.pack / "good.dds").write_bytes(b"good")
        original = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == (denied / "bad.dds" if os.name == "nt" else denied):
                raise PermissionError("parent access denied")
            return original(path, *args, **kwargs)

        for lightweight in (True, False):
            diagnostics = ScanDiagnostics()
            # Use a second pack so lightweight discovery also visits the denied parent.
            second = self.pack.parent.parent / "SLUS-00002" / "replacements"
            second.mkdir(parents=True, exist_ok=True)
            (second / "other.dds").write_bytes(b"other")
            with patch.object(Path, "resolve", resolve):
                items = scan_all(self.config, {str(self.pack / "good.dds")},
                                 lightweight=lightweight, diagnostics=diagnostics)
            self.assertEqual([item.serial for item in items], ["SLUS-00002"])
            self.assertEqual(diagnostics.total_errors, 1)
            self.assertIn("parent access denied", diagnostics.errors[0][1])

    def test_cancellation_during_managed_normalization_is_not_a_warning(self):
        paths = []
        for name in ("one.dds", "two.dds"):
            path = self.pack / name
            path.write_bytes(b"texture")
            paths.append(str(path))
        cancel = threading.Event()
        original = texture_scanner._resolved_path
        calls = []

        def resolve(path, parents):
            result = original(path, parents)
            calls.append(path)
            cancel.set()
            return result

        diagnostics = ScanDiagnostics()
        with patch.object(texture_scanner, "_resolved_path", resolve):
            with self.assertRaises(ScanCancelled):
                scan_all(self.config, set(paths), lightweight=True,
                         diagnostics=diagnostics, cancel_event=cancel)
        self.assertEqual(len(calls), 1)
        self.assertEqual(diagnostics.total_errors, 0)


def benchmark(repeats=5, profile=False, compare=False):
    versions = {"working-tree": texture_scanner.scan_unmanaged_texture_packs}
    if compare:
        # Read the committed scanner into memory; never change the working tree.
        source = subprocess.check_output(
            ["git", "show", "HEAD:src/core/texture_scanner.py"], text=True,
        )
        baseline = types.ModuleType("_texture_scanner_baseline")
        sys.modules[baseline.__name__] = baseline
        exec(compile(source, "HEAD:src/core/texture_scanner.py", "exec"), baseline.__dict__)
        versions = {"HEAD": baseline.scan_unmanaged_texture_packs, **versions}
    # All data is disposable and kept inside the checkout, never in PCSX2.
    with tempfile.TemporaryDirectory(prefix=".texture-benchmark-", dir=".") as directory:
        root = Path(directory).resolve()
        textures = root / "textures"
        managed = set()
        payload = b"DDS " + bytes(4092)
        for game in range(1000):
            pack = textures / f"SLUS-{game:05d}" / "replacements"
            for group in range(4):
                folder = pack / f"mod-{group}"
                folder.mkdir(parents=True)
                for number in range(25):
                    file = folder / f"{group * 25 + number:016x}.dds"
                    file.write_bytes(payload)
                    if game < 800 or (game < 900 and number < 12):
                        managed.add(str(file))
        config = AppConfig(textures_path=str(textures))

        def scan(lightweight):
            diagnostics = ScanDiagnostics()
            items = scan_all(config, managed, lightweight=lightweight,
                             diagnostics=diagnostics)
            assert diagnostics.total_errors == 0
            assert len(items) == 200
            assert [item.serial for item in items] == [
                f"SLUS-{game:05d}" for game in range(800, 1000)
            ]
            if lightweight:
                assert all(item.unmanaged_file is not None
                           and str(item.unmanaged_file.resolve()) not in managed
                           for item in items)
            else:
                assert sum(item.file_count for item in items) == 15200
                assert sum(item.size_bytes for item in items) == 62259200

        print(json.dumps({
            "python": platform.python_version(), "platform": platform.platform(),
            "files": 100000, "bytes_per_file": len(payload),
            "serial_folders": 1000, "nested_folders_per_pack": 4,
            "game_folders_with_managed_files": 900, "managed_files": len(managed),
            "mod_database_records": 0,
            "returned_packs": 200, "repeats": repeats,
            "head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        }), flush=True)
        # Warm imports, registry and filesystem metadata before measured runs.
        cases = [(version, lightweight) for version in versions for lightweight in (True, False)]
        for version, lightweight in cases:
            with patch.object(texture_scanner, "scan_unmanaged_texture_packs", versions[version]):
                scan(lightweight)
        samples = {case: [] for case in cases}
        for repeat in range(repeats):
            # Alternate order to reduce systematic version/mode-order bias.
            for version, lightweight in (cases if repeat % 2 == 0 else cases[::-1]):
                with patch.object(texture_scanner, "scan_unmanaged_texture_packs", versions[version]):
                    start = time.perf_counter()
                    scan(lightweight)
                    samples[version, lightweight].append(time.perf_counter() - start)
        for (version, lightweight), timings in samples.items():
            print(json.dumps({"version": version, "lightweight": lightweight, "seconds": timings,
                              "median_seconds": statistics.median(timings)}), flush=True)
        if profile:
            for version in versions:
                with patch.object(texture_scanner, "scan_unmanaged_texture_packs", versions[version]):
                    profiler = cProfile.Profile()
                    profiler.runcall(scan, True)
                output = io.StringIO()
                stats = pstats.Stats(profiler, stream=output).sort_stats("cumulative")
                stats.print_stats(18)
                stats.print_stats("pathlib.py.*resolve")
                print(version, output.getvalue(), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", action="store_true", required=True)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--profile", action="store_true")
    parser.add_argument("--compare", action="store_true", help="Compare HEAD and working tree on one fixture")
    args = parser.parse_args()
    benchmark(args.repeats, args.profile, args.compare)

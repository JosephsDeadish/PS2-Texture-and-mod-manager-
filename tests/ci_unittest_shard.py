"""Run the unittest suite in deterministic class-balanced CI shards."""

from __future__ import annotations

import argparse
import faulthandler
import hashlib
import subprocess
import sys
import time
import unittest
from collections import defaultdict
from pathlib import Path


_ISOLATED_MODULES = {
    "tests.test_memcard_creation_safety",
    "tests.test_memcard_qt_lifecycle",
    "tests.test_memcard_folder_backup_qt",
    "tests.test_memcard_folder_create_qt",
    "tests.test_memcard_folder_workspace_ui",
    "tests.test_memcard_save_restore_ui",
    "tests.test_memcard_psu_ui",
    "tests.test_memcard_batch_move_ui",
    "tests.test_memcard_batch_new_ui",
    "tests.test_memcard_xps_ui",
    "tests.test_memcard_copy_ui",
    "tests.test_memcard_batch_ui",
    "tests.test_memcard_psu_conversion_ui",
    "tests.test_conflict_offline_metadata_ui",
    "tests.test_setup_progress_ui",
    "tests.test_installed_scanner_lightweight",
    "tests.test_navigation_focus_ui",
    "tests.test_main_navigation_ui",
    "tests.test_texture_export_safety",
    "tests.test_restore_preview",
    "tests.test_installed_discovery_ui",
    "tests.test_mod_notes_ui",
}
_STRICT_ISOLATED_MODULES = {
    "tests.test_setup_progress_ui",
    "tests.test_installed_scanner_lightweight",
    "tests.test_navigation_focus_ui",
}
_TEST_TIMEOUT_SECONDS = 120
_ISOLATED_MODULE_TIMEOUT_SECONDS = 600


def _flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten(item)
        else:
            yield item


def _group_key(test):
    module = test.__class__.__module__
    if (module == "tests.test_memcard_restore"
            or (module == "tests.test_core"
                and test.__class__.__qualname__ == "TestMemoryCardPanelStatePersistence")):
        return "memcard-restore-coupled",
    if module in _ISOLATED_MODULES:
        return "module", module
    return "class", module, test.__class__.__qualname__


class _TimedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._started = {}
        self.timings = []

    def startTest(self, test):
        super().startTest(test)
        self._started[test] = time.monotonic()
        faulthandler.dump_traceback_later(
            _TEST_TIMEOUT_SECONDS, file=sys.stderr, repeat=False,
        )

    def stopTest(self, test):
        faulthandler.cancel_dump_traceback_later()
        started = self._started.pop(test, None)
        if started is not None:
            elapsed = time.monotonic() - started
            self.timings.append((elapsed, test.id()))
            self.stream.writeln(f"\n[test timing] {elapsed:.3f}s {test.id()}")
            self.stream.flush()
        super().stopTest(test)


def _run(suite, label, *, reject_skips=False):
    tests = tuple(_flatten(suite))
    print(f"{label}: running {len(tests)} test(s)", flush=True)
    result = unittest.TextTestRunner(verbosity=2, resultclass=_TimedResult).run(suite)
    for elapsed, test_id in sorted(result.timings, reverse=True)[:10]:
        print(f"[slow test] {elapsed:.3f}s {test_id}", flush=True)
    if reject_skips and result.skipped:
        print(
            f"{label} skipped {len(result.skipped)} test(s); the UI smoke tests "
            "must execute without skips.",
            file=sys.stderr, flush=True,
        )
        return False
    return result.wasSuccessful() and bool(result.testsRun)


def _discover():
    return unittest.defaultTestLoader.discover(
        start_dir=str(Path(__file__).resolve().parent),
        pattern="test*.py",
        top_level_dir=str(Path(__file__).resolve().parents[1]),
    )


def _run_module(module):
    suite = unittest.defaultTestLoader.loadTestsFromName(module)
    return _run(
        suite, f"Isolated module {module}",
        reject_skips=module in _STRICT_ISOLATED_MODULES,
    )


def _run_classes(class_names):
    suite = unittest.TestSuite(
        unittest.defaultTestLoader.loadTestsFromName(name)
        for name in class_names
    )
    return _run(suite, "Isolated test-core classes")


def _run_memcard_restore_coupled():
    suite = unittest.TestSuite([
        unittest.defaultTestLoader.loadTestsFromName(
            "tests.test_core.TestMemoryCardPanelStatePersistence"
        ),
        unittest.defaultTestLoader.loadTestsFromName("tests.test_memcard_restore"),
    ])
    return _run(suite, "Coupled memory-card UI tests")


def _run_shard(shard_index, shard_count):
    if shard_count < 1 or not 0 <= shard_index < shard_count:
        raise ValueError("shard index must be in range [0, shard count)")
    tests = tuple(_flatten(_discover()))
    ids = [test.id() for test in tests]
    if len(ids) != len(set(ids)):
        raise RuntimeError("The discovered unittest suite contains duplicate test IDs.")

    groups = defaultdict(list)
    for test in tests:
        groups[_group_key(test)].append(test)

    assignments = [set() for _ in range(shard_count)]
    loads = [0] * shard_count
    for key, cases in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])):
        target = min(range(shard_count), key=lambda index: (loads[index], index))
        assignments[target].add(key)
        loads[target] += len(cases)

    assigned = assignments[shard_index]
    digest = hashlib.sha256("\n".join(sorted(ids)).encode("utf-8")).hexdigest()
    print(
        f"Shard {shard_index + 1}/{shard_count}: "
        f"{loads[shard_index]}/{len(tests)} test(s); suite SHA-256 {digest}",
        flush=True,
    )

    ordinary = [
        case for case in tests
        if _group_key(case) in assigned
        and case.__class__.__module__ not in _ISOLATED_MODULES
        and case.__class__.__module__ != "tests.test_core"
        and _group_key(case)[0] != "memcard-restore-coupled"
    ]
    successful = _run(unittest.TestSuite(ordinary), "Class-balanced shard")

    isolated_modules = sorted(
        key[1] for key in assigned if key[0] == "module"
    )
    for module in isolated_modules:
        command = [
            sys.executable, "-m", "tests.ci_unittest_shard",
            "--isolated-module", module,
        ]
        print(f"Starting isolated test module: {module}", flush=True)
        try:
            completed = subprocess.run(
                command, check=False, timeout=_ISOLATED_MODULE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            print(
                f"Isolated test module exceeded "
                f"{_ISOLATED_MODULE_TIMEOUT_SECONDS}s: {module}",
                file=sys.stderr, flush=True,
            )
            successful = False
        else:
            successful = successful and completed.returncode == 0
    core_classes = sorted(
        key[2] for key in assigned
        if key[0] == "class" and key[1] == "tests.test_core"
    )
    if core_classes:
        command = [
            sys.executable, "-m", "tests.ci_unittest_shard",
            "--isolated-classes",
            *(f"tests.test_core.{name}" for name in core_classes),
        ]
        print(
            f"Starting isolated tests.test_core classes: {len(core_classes)}",
            flush=True,
        )
        try:
            completed = subprocess.run(
                command, check=False, timeout=_ISOLATED_MODULE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            print(
                f"Isolated test-core classes exceeded "
                f"{_ISOLATED_MODULE_TIMEOUT_SECONDS}s",
                file=sys.stderr, flush=True,
            )
            successful = False
        else:
            successful = successful and completed.returncode == 0
    if ("memcard-restore-coupled",) in assigned:
        command = [
            sys.executable, "-m", "tests.ci_unittest_shard",
            "--memcard-restore-coupled",
        ]
        print("Starting coupled memory-card UI tests", flush=True)
        try:
            completed = subprocess.run(
                command, check=False, timeout=_ISOLATED_MODULE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            print(
                f"Coupled memory-card UI tests exceeded "
                f"{_ISOLATED_MODULE_TIMEOUT_SECONDS}s",
                file=sys.stderr, flush=True,
            )
            successful = False
        else:
            successful = successful and completed.returncode == 0
    return successful


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--shard-index", type=int)
    mode.add_argument("--isolated-module")
    mode.add_argument("--isolated-classes", nargs="+")
    mode.add_argument("--memcard-restore-coupled", action="store_true")
    parser.add_argument("--shard-count", type=int)
    args = parser.parse_args()

    if args.isolated_module:
        successful = _run_module(args.isolated_module)
    elif args.isolated_classes:
        successful = _run_classes(args.isolated_classes)
    elif args.memcard_restore_coupled:
        successful = _run_memcard_restore_coupled()
    else:
        if args.shard_count is None:
            parser.error("--shard-count is required with --shard-index")
        successful = _run_shard(args.shard_index, args.shard_count)
    return 0 if successful else 1


if __name__ == "__main__":
    raise SystemExit(main())

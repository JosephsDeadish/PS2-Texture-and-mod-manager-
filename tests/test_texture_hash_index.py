import argparse
from collections import Counter
import gc
import hashlib
import json
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core.texture_hash_db import MIN_TEXTURE_BYTES, TextureHashDB, TextureEntry
from src.models.mod import ModInfo, ModType


def _load_baseline(ref):
    source = subprocess.check_output(
        ["git", "show", f"{ref}:src/core/texture_hash_db.py"], text=True
    )
    baseline = types.ModuleType("_texture_hash_db_baseline")
    baseline.__file__ = f"{ref}:src/core/texture_hash_db.py"
    sys.modules[baseline.__name__] = baseline
    exec(compile(source, baseline.__file__, "exec"), baseline.__dict__)
    return baseline.TextureHashDB


class TextureHashIndexTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix=".texture-hash-index-test-", dir=".")
        self.root = Path(self.temp_dir.name).resolve()
        self.db_path = self.root / "texture_hash.json"

    def tearDown(self):
        self.temp_dir.cleanup()

    def _write(self, name, contents):
        path = self.root / name
        path.write_bytes(contents)
        return path

    def _assert_indexes_consistent(self, db):
        entries = db.all_entries()
        expected_textures = {}
        expected_hashes = {}
        expected_packs = {}
        for entry in entries:
            expected_textures.setdefault(entry.texture_id, []).append(entry)
            if db._has_verified_hash(entry):
                expected_hashes.setdefault(entry.content_hash, []).append(entry)
            expected_packs.setdefault(entry.pack_id, []).append(entry)

        def memberships(index):
            return {
                key: Counter(id(entry) for entry in bucket)
                for key, bucket in index.items()
            }

        self.assertEqual(memberships(db._by_texture_id), memberships(expected_textures))
        self.assertEqual(memberships(db._by_hash), memberships(expected_hashes))
        self.assertEqual(memberships(db._by_pack), memberships(expected_packs))

    def test_benchmark_baseline_ref_is_passed_as_git_argument(self):
        ref = "b118e72248691fc9b2a9a4382f9759f2895508a8"
        with patch("subprocess.check_output", return_value="class TextureHashDB: pass") as show:
            baseline = _load_baseline(ref)
        show.assert_called_once_with(
            ["git", "show", f"{ref}:src/core/texture_hash_db.py"], text=True
        )
        self.assertEqual(baseline.__name__, "TextureHashDB")

    def test_pack_index_tracks_register_load_remove_and_clear(self):
        db = TextureHashDB(str(self.db_path))
        first = db.register_file("z.png", "pack-a", str(self._write("z.png", b"z" * 100)))
        second = db.register_file("a.png", "pack-a", str(self._write("a.png", b"a" * 100)))
        third = db.register_file("z.png", "pack-b", str(self._write("other.png", b"b" * 100)))
        self.assertEqual(db.entries_for_pack("pack-a"), [first, second])
        self._assert_indexes_consistent(db)

        db.save()
        loaded = TextureHashDB(str(self.db_path))
        self.assertEqual([e.texture_id for e in loaded.entries_for_pack("pack-a")], ["z.png", "a.png"])
        self._assert_indexes_consistent(loaded)

        self.assertEqual(loaded.remove_pack("pack-a"), 2)
        self.assertEqual(loaded.entries_for_pack("pack-a"), [])
        remaining = loaded.entries_for_pack("pack-b")
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].texture_id, third.texture_id)
        self._assert_indexes_consistent(loaded)

        loaded.clear()
        self.assertEqual(loaded.entries_for_pack("pack-b"), [])
        self.assertEqual(loaded._by_pack, {})
        self._assert_indexes_consistent(loaded)

    def test_entries_for_pack_returns_independent_list_snapshot(self):
        db = TextureHashDB(str(self.db_path))
        entry = db.register_file("one.png", "pack", str(self._write("one.png", b"contents")))
        snapshot = db.entries_for_pack("pack")
        snapshot.clear()
        self.assertEqual(db.entries_for_pack("pack"), [entry])

    def test_indexing_appends_to_large_buckets_and_preserves_public_pack_order(self):
        class NoSortList(list):
            def sort(self, *args, **kwargs):
                raise AssertionError("indexing must not sort a growing bucket")

        db = TextureHashDB(str(self.db_path))
        content_hash = "a" * 64
        db._by_hash[content_hash] = NoSortList()
        db._by_pack["other"] = NoSortList()
        db._by_pack["pack"] = NoSortList()

        def add(texture_id, pack_id):
            entry = TextureEntry(
                texture_id=texture_id,
                pack_id=pack_id,
                file_path=f"/{pack_id}/{texture_id}",
                content_hash=content_hash,
                size_bytes=MIN_TEXTURE_BYTES,
                hash_verified=True,
            )
            db._index(entry)
            return entry

        first = add("a.png", "other")
        z_entry = add("z.png", "pack")
        a_entry = add("a.png", "pack")

        self.assertEqual(db.entries_for_pack("pack"), [a_entry, z_entry])
        self.assertEqual(db._by_hash[content_hash], [first, z_entry, a_entry])
        self._assert_indexes_consistent(db)

    def test_small_readable_files_are_hashed_from_their_actual_bytes(self):
        db = TextureHashDB(str(self.db_path))
        small = b"small"
        other = b"other"
        first = db.register_file("first.png", "pack-a", str(self._write("first.png", small)))
        second = db.register_file("second.png", "pack-b", str(self._write("second.png", small)))
        third = db.register_file("third.png", "pack-c", str(self._write("third.png", other)))

        self.assertTrue(first.broken)
        self.assertEqual(first.content_hash, hashlib.sha256(small).hexdigest())
        self.assertNotEqual(first.content_hash, hashlib.sha256(b"").hexdigest())
        self.assertEqual(db.find_duplicates(), [[first, second]])
        self.assertNotIn(third, db.find_duplicates()[0])
        db.save()
        reloaded = TextureHashDB(str(self.db_path))
        self.assertEqual(len(reloaded.find_duplicates()), 1)
        self.assertEqual(reloaded.entries_for_pack("pack-a")[0].content_hash, first.content_hash)
        self._assert_indexes_consistent(reloaded)

    def test_missing_and_unreadable_files_have_unknown_hashes_not_duplicates(self):
        db = TextureHashDB(str(self.db_path))
        with self.assertLogs("src.core.texture_hash_db", level="WARNING"):
            missing_a = db.register_file("shared.png", "missing-a", str(self.root / "missing-a.png"))
        with self.assertLogs("src.core.texture_hash_db", level="WARNING"):
            missing_b = db.register_file("shared.png", "missing-b", str(self.root / "missing-b.png"))

        readable_paths = [
            self._write("unreadable-a.png", b"x" * 100),
            self._write("unreadable-b.png", b"y" * 100),
        ]
        with patch.object(TextureHashDB, "_hash_file", side_effect=OSError("denied")):
            with self.assertLogs("src.core.texture_hash_db", level="WARNING"):
                unreadable_a = db.register_file("other.png", "unreadable-a", str(readable_paths[0]))
            with self.assertLogs("src.core.texture_hash_db", level="WARNING"):
                unreadable_b = db.register_file("other.png", "unreadable-b", str(readable_paths[1]))

        for entry in (missing_a, missing_b, unreadable_a, unreadable_b):
            self.assertTrue(entry.broken)
            self.assertEqual(entry.content_hash, "")
        self.assertEqual(db.find_duplicates(), [])
        self.assertEqual(db.find_cross_pack_duplicates(), [])
        conflicts = db.find_overwrite_conflicts()
        self.assertEqual(len(conflicts), 2)
        self.assertTrue(all(not conflict.is_duplicate_content for conflict in conflicts))
        self._assert_indexes_consistent(db)

    def test_legacy_empty_fallback_hashes_load_as_unknown(self):
        legacy_empty_hash = hashlib.sha256(b"").hexdigest()
        legacy_entry = TextureEntry(
            texture_id="broken.png",
            pack_id="legacy",
            file_path="/missing/broken.png",
            content_hash=legacy_empty_hash,
            size_bytes=0,
            broken=True,
        )
        self.db_path.write_text(json.dumps({
            "version": 1,
            "entries": [legacy_entry.to_dict(), {
                **legacy_entry.to_dict(),
                "pack_id": "legacy-copy",
                "file_path": "/missing/copy.png",
            }],
        }), encoding="utf-8")

        db = TextureHashDB(str(self.db_path))
        self.assertEqual([entry.content_hash for entry in db.all_entries()], ["", ""])
        self.assertEqual(db.find_duplicates(), [])
        self.assertEqual(db.find_cross_pack_duplicates(), [])
        self.assertFalse(db.find_overwrite_conflicts()[0].is_duplicate_content)
        self._assert_indexes_consistent(db)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Texture hash DB tests and opt-in metadata benchmark.")
    parser.add_argument("--benchmark", action="store_true", required=True)
    parser.add_argument("--compare", action="store_true", help="Compare a Git ref with the working tree.")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--repeats3", dest="repeats", action="store_const", const=3,
                        help=argparse.SUPPRESS)
    parser.add_argument("--baseline-ref", default="HEAD",
                        help="Git ref for --compare (default: HEAD).")
    args = parser.parse_args()

    def benchmark(repeats, compare, baseline_ref):
        versions = {"working-tree": TextureHashDB}
        if compare:
            versions = {baseline_ref: _load_baseline(baseline_ref), **versions}

        with tempfile.TemporaryDirectory(prefix=".texture-hash-benchmark-", dir=".") as directory:
            fixture = Path(directory) / "texture_hash.json"
            output_path = Path(directory) / "saved.json"
            with fixture.open("w", encoding="utf-8") as output:
                output.write('{"version":1,"entries":[')
                first = True
                for pack_number in range(1000):
                    pack_id = f"pack-{pack_number:04d}"
                    for item_number in range(100):
                        number = pack_number * 100 + item_number
                        texture_id = (
                            f"cross-pack-{pack_number % 100:03d}.png"
                            if item_number == 0 else f"tex-{number:06d}.png"
                        )
                        content_hash = (
                            f"{pack_number % 10:064x}"
                            if item_number == 0 else f"{number + 1:064x}"
                        )
                        record = {
                            "texture_id": texture_id,
                            "pack_id": pack_id,
                            "file_path": f"/synthetic/{pack_id}/{texture_id}",
                            "content_hash": content_hash,
                            "size_bytes": 4096,
                            "broken": False,
                        }
                        if not first:
                            output.write(",")
                        json.dump(record, output, separators=(",", ":"))
                        first = False
                output.write("]}")

            mods = [
                ModInfo(
                    id=f"mod-{i:04d}", name=f"Synthetic mod {i}",
                    mod_type=ModType.TEXTURE_PACK, path=f"/synthetic/mod-{i:04d}",
                    deployed_files={
                        f"/pcsx2/textures/mod-{i:04d}/texture-{j}.png": {
                            "stat": [1, i * 10 + j, 4096, 1700000000000000000,
                                     1700000000000000000],
                            "sources": [[
                                f"/synthetic/mod-{i:04d}/texture-{j}.png",
                                [1, i * 10 + j, 4096, 1700000000000000000,
                                 1700000000000000000],
                            ]],
                        }
                        for j in range(5)
                    },
                )
                for i in range(1000)
            ]
            samples = {}

            def process_rss_mib():
                try:
                    for line in Path("/proc/self/status").read_text().splitlines():
                        if line.startswith("VmRSS:"):
                            return int(line.split()[1]) / 1024
                except OSError:
                    pass
                try:
                    import resource
                    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                    return peak / (1024 if sys.platform != "darwin" else 1048576)
                except (ImportError, OSError):
                    return None

            for name, database_type in versions.items():
                timings = []
                rss_before = process_rss_mib()
                gc.collect()
                tracemalloc.start()
                memory_db = database_type(str(fixture))
                current, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                del memory_db
                gc.collect()
                rss_after = process_rss_mib()
                for _ in range(repeats):
                    gc.collect()
                    start = time.perf_counter()
                    db = database_type(str(fixture))
                    load = time.perf_counter() - start
                    assert len(db.all_entries()) == 100_000
                    start = time.perf_counter()
                    packs = [db.entries_for_pack(f"pack-{i:04d}") for i in range(1000)]
                    query = time.perf_counter() - start
                    assert all(len(pack) == 100 for pack in packs)
                    start = time.perf_counter()
                    conflicts = db.find_overwrite_conflicts()
                    conflict = time.perf_counter() - start
                    assert len(conflicts) == 100 and all(
                        item.is_duplicate_content for item in conflicts
                    )
                    start = time.perf_counter()
                    removed = db.remove_pack("pack-0500")
                    remove = time.perf_counter() - start
                    assert removed == 100 and len(db.all_entries()) == 99_900
                    db._db_path = output_path
                    start = time.perf_counter()
                    db.save()
                    save = time.perf_counter() - start
                    timings.append((load, query, conflict, remove, save))
                medians = [statistics.median(column) for column in zip(*timings)]
                samples[name] = {
                    "seconds_load_query_conflicts_remove_save": timings,
                    "median_seconds_load_query_conflicts_remove_save": medians,
                    "tracemalloc_load_current_mib": current / 1048576,
                    "tracemalloc_load_peak_mib": peak / 1048576,
                    "process_rss_before_mib": rss_before,
                    "process_rss_after_mib": rss_after,
                }
            print(json.dumps({
                "python": platform.python_version(),
                "platform": platform.platform(),
                "fixture": "100000 synthetic entries, 1000 packs, 100 cross-pack texture IDs",
                "mod_records": len(mods),
                "deployment_records": sum(len(mod.deployed_files) for mod in mods),
                "real_texture_files_scanned": 0,
                "repeats": repeats,
                "assertions": "100 entries per pack; 100 conflicts; remove count=100",
                "results": samples,
            }, indent=2))

    benchmark(args.repeats, args.compare, args.baseline_ref)

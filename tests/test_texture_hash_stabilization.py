"""Hash database regressions and opt-in pack-query benchmark.

Run the benchmark with: python -m tests.test_texture_hash_stabilization --benchmark
"""

import hashlib
import json
import statistics
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.texture_hash_db import TextureEntry, TextureHashDB


EMPTY_HASH = hashlib.sha256(b"").hexdigest()


class TextureHashStabilizationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix=".texture-hash-test-", dir=".")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.path = self.root / "db.json"
        self.db = TextureHashDB(str(self.path))

    def register(self, name, data, pack, texture="shared.png"):
        path = self.root / name
        path.write_bytes(data)
        return self.db.register_file(texture, pack, str(path))

    def test_small_and_empty_files_have_real_hashes_and_duplicate_results(self):
        one = self.register("one.png", b"a", "one")
        two = self.register("two.png", b"b", "two")
        copy = self.register("copy.png", b"a", "three", "other.png")
        empty1 = self.register("empty1.png", b"", "four", "empty.png")
        empty2 = self.register("empty2.png", b"", "five", "empty.png")
        self.assertEqual(one.content_hash, hashlib.sha256(b"a").hexdigest())
        self.assertNotEqual(one.content_hash, two.content_hash)
        self.assertEqual(empty1.content_hash, EMPTY_HASH)
        self.assertTrue(all(e.broken for e in (one, two, copy, empty1, empty2)))
        self.assertEqual(self.db.find_duplicates(), [[one, copy], [empty1, empty2]])
        self.assertEqual(self.db.find_cross_pack_duplicates(), [[one, copy], [empty1, empty2]])
        conflicts = {c.texture_id: c for c in self.db.find_overwrite_conflicts()}
        self.assertFalse(conflicts["shared.png"].is_duplicate_content)
        self.assertTrue(conflicts["empty.png"].is_duplicate_content)
        self.db.save()
        reloaded = TextureHashDB(str(self.path))
        self.assertEqual(reloaded.find_duplicates(), [[one, copy], [empty1, empty2]])

    def test_missing_and_unreadable_files_never_match_empty_or_each_other(self):
        empty = self.register("empty.png", b"", "empty")
        with self.assertLogs("src.core.texture_hash_db", level="WARNING"):
            missing = self.db.register_file("shared.png", "missing", str(self.root / "missing"))
            with patch.object(TextureHashDB, "_hash_file", side_effect=PermissionError("denied")):
                denied = self.db.register_file("shared.png", "denied", empty.file_path)
        self.assertTrue(missing.broken and denied.broken)
        self.assertEqual(self.db.find_duplicates(), [])
        self.assertEqual(self.db.find_cross_pack_duplicates(), [])
        self.assertFalse(self.db.find_overwrite_conflicts()[0].is_duplicate_content)
        self.db.save()
        reloaded = TextureHashDB(str(self.path))
        self.assertEqual(reloaded.find_duplicates(), [])
        self.assertFalse(reloaded.find_overwrite_conflicts()[0].is_duplicate_content)

    def test_legacy_broken_placeholder_is_unknown_after_save_and_reload(self):
        legacy = [
            dict(texture_id="shared.png", pack_id=str(i), file_path="/missing",
                 content_hash=EMPTY_HASH, size_bytes=size, broken=True)
            for i, size in enumerate((0, 3, 100))
        ]
        legacy.append(dict(texture_id="shared.png", pack_id="blank", file_path="/missing",
                           content_hash="", size_bytes=0, broken=True))
        self.path.write_text(json.dumps({"version": 1, "entries": legacy}), encoding="utf-8")
        db = TextureHashDB(str(self.path))
        self.assertEqual(len(db.all_entries()), 4)
        self.assertEqual(db.find_duplicates(), [])
        self.assertEqual(db.find_cross_pack_duplicates(), [])
        self.assertFalse(db.find_overwrite_conflicts()[0].is_duplicate_content)
        db.save()
        again = TextureHashDB(str(self.path))
        self.assertEqual(again.find_duplicates(), [])
        self.assertFalse(again.find_overwrite_conflicts()[0].is_duplicate_content)
        self.assertEqual(json.loads(self.path.read_text())["version"], 2)

    def test_missing_version_is_loaded_as_legacy_v1(self):
        self.path.write_text(json.dumps({
            "entries": [{
                "texture_id": "broken.png",
                "pack_id": "legacy",
                "file_path": "/missing/broken.png",
                "content_hash": EMPTY_HASH,
                "size_bytes": 0,
                "broken": True,
            }],
        }), encoding="utf-8")

        db = TextureHashDB(str(self.path))

        self.assertEqual(db.all_entries()[0].content_hash, "")

    def test_unsupported_versions_are_not_overwritten(self):
        for version in (3, True, "2", -1):
            with self.subTest(version=version):
                original = json.dumps({"version": version, "entries": []}).encode("utf-8")
                self.path.write_bytes(original)
                with self.assertLogs("src.core.texture_hash_db", level="WARNING"):
                    db = TextureHashDB(str(self.path))

                with self.assertRaises(RuntimeError):
                    db.save()

                self.assertEqual(self.path.read_bytes(), original)

    def test_unreadable_store_is_not_overwritten(self):
        self.path.write_text("original", encoding="utf-8")
        with patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            with self.assertLogs("src.core.texture_hash_db", level="WARNING"):
                db = TextureHashDB(str(self.path))
        with self.assertRaises(RuntimeError):
            db.save()
        self.assertEqual(self.path.read_text(encoding="utf-8"), "original")

    def test_inaccessible_or_dangling_store_is_not_treated_as_missing(self):
        with patch.object(Path, "read_text", side_effect=FileNotFoundError()), \
             patch.object(Path, "lstat", side_effect=PermissionError("denied")):
            with self.assertLogs("src.core.texture_hash_db", level="WARNING"):
                db = TextureHashDB(str(self.path))
        with self.assertRaises(RuntimeError):
            db.save()
        try:
            self.path.symlink_to(self.root / "missing")
        except OSError as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")
        with self.assertLogs("src.core.texture_hash_db", level="WARNING"):
            db = TextureHashDB(str(self.path))
        with self.assertRaises(RuntimeError):
            db.save()
        self.assertTrue(self.path.is_symlink())

    def test_pack_query_order_and_index_lifecycle(self):
        a = self.register("a", b"a", "other", "first")
        b = self.register("b", b"b", "target", "second")
        c = self.register("c", b"c", "target", "first")
        d = self.register("d", b"d", "target", "first")
        self.assertEqual(self.db.entries_for_pack("target"), [c, d, b])
        result = self.db.entries_for_pack("target")
        result.clear()
        self.assertEqual(self.db.entries_for_pack("target"), [c, d, b])
        self.assertEqual(self.db.remove_pack("target"), 3)
        self.assertEqual(self.db.entries_for_pack("target"), [])
        self.assertEqual(self.db.entries_for_pack("other"), [a])
        self.db.save()
        db = TextureHashDB(str(self.path))
        self.assertEqual(db.entries_for_pack("other"), [a])
        db.clear()
        self.assertEqual(db.entries_for_pack("other"), [])
        self.assertEqual(db.remove_pack("other"), 0)

    def test_pack_index_matches_flat_order_after_removals_and_reload(self):
        for i in range(60):
            self.register(str(i), bytes([i]), f"p{i % 4}", f"t{i % 7}")
        for removed in ("p1", "p3"):
            self.db.remove_pack(removed)
        for i in range(12):
            self.register(f"new{i}", bytes([i]), f"p{i % 4}", f"t{i % 9}")
        self.db.save()
        for db in (self.db, TextureHashDB(str(self.path))):
            for pack in ("p0", "p1", "p2", "p3", "missing"):
                self.assertEqual(db.entries_for_pack(pack),
                                 [entry for entry in db.all_entries() if entry.pack_id == pack])


def benchmark():
    with tempfile.TemporaryDirectory(prefix=".texture-hash-bench-", dir=".") as root:
        db = TextureHashDB(str(Path(root) / "db.json"))
        # 100 entries per pack, 20 shared IDs create cross-pack conflicts.
        for pack in range(1000):
            for item in range(100):
                texture = f"shared-{item}" if item < 20 else f"{pack}-{item}"
                db._index(TextureEntry(texture, str(pack), "/unused", f"{item:064x}", 100))
        samples = []
        checksum = 0
        for _ in range(3):
            start = time.perf_counter()
            for pack in range(1000):
                checksum += len(db.entries_for_pack(str(pack)))
            samples.append(time.perf_counter() - start)
        print(f"entries=100000 packs=1000 conflicts={len(db.find_overwrite_conflicts())} "
              f"queries/sample=1000 seconds={samples} median={statistics.median(samples):.6f} "
              f"checksum={checksum}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--benchmark"]:
        benchmark()
    else:
        unittest.main()

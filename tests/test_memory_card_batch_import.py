import os
import tempfile
import unittest
from pathlib import Path

from mymc_py.builder import build_card
from mymc_py.ps2mc_dir import pack_dirent

from src.core.memory_card import create_formatted_memcard
from src.core.memory_card_backend import inspect_memory_card
from src.core.memory_card_batch_import import (
    import_batch_package_saves,
    preview_batch_package_import,
)


def _package(directory_id, payload):
    timestamp = [1, 2, 3, 4, 5, 2020]

    def entry(name, size, mode):
        return pack_dirent((
            mode, 0, size, timestamp, 0, 0, timestamp, 3, name.encode("latin-1"),
        ))

    data = bytearray(entry(directory_id, 3, 0x8427))
    data.extend(entry(".", 0, 0x8427))
    data.extend(entry("..", 0, 0x8427))
    data.extend(entry("DATA.BIN", len(payload), 0x8497))
    data.extend(payload)
    data.extend(bytes(-len(payload) % 1024))
    return bytes(data)


class BatchPackageImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.card = self.root / "synthetic-card.ps2"
        create_formatted_memcard(str(self.card), 8)
        self.sources = []
        for directory_id, content in (
            ("BESLES-BATCH0001", b"first payload"),
            ("BESLES-BATCH0002", b"second payload"),
        ):
            package = self.root / f"{directory_id}.psu"
            package.write_bytes(_package(directory_id, content))
            self.sources.append(package)

    def _preview(self, sources=None):
        return preview_batch_package_import(
            [str(path) for path in (sources or self.sources)], str(self.card),
        )

    def test_imports_ordered_items_and_returns_verified_backups(self):
        original = self.card.read_bytes()
        preview = self._preview()
        self.assertEqual(
            [item.directory_id for item in preview.items],
            ["BESLES-BATCH0001", "BESLES-BATCH0002"],
        )
        self.assertFalse(preview.capacity_is_cumulative)
        self.assertIn("revalidates capacity", preview.capacity_notice)

        after_first = []

        def capture_after_first(item, completed, total):
            if completed == 1:
                after_first.append(self.card.read_bytes())

        result = import_batch_package_saves(preview, progress=capture_after_first)

        self.assertEqual(result.outcome, "completed")
        self.assertEqual([item.status for item in result.items], ["succeeded", "succeeded"])
        self.assertEqual(Path(result.items[0].backup_path).read_bytes(), original)
        self.assertEqual(Path(result.items[1].backup_path).read_bytes(), after_first[0])
        saves = inspect_memory_card(str(self.card)).saves
        self.assertEqual(
            [save.dir_name for save in saves],
            ["BESLES-BATCH0001", "BESLES-BATCH0002"],
        )

    def test_conflict_defaults_to_skip_and_requires_item_authorization(self):
        first = self._preview([self.sources[0]])
        import_batch_package_saves(first)
        before = self.card.read_bytes()

        preview = self._preview([self.sources[0]])
        self.assertIn("Save already exists on the card.", preview.items[0].conflicts)
        skipped = import_batch_package_saves(preview)
        self.assertEqual(skipped.items[0].status, "skipped")
        self.assertEqual(self.card.read_bytes(), before)

        replaced = import_batch_package_saves(preview, replace_items=(0,))
        self.assertEqual(replaced.items[0].status, "succeeded")
        self.assertEqual(Path(replaced.items[0].backup_path).read_bytes(), before)

    def test_approved_replacement_can_reclaim_space_without_guessing(self):
        save_id = "BESLES-CAPACITY01"
        saves = self.root / "crowded-saves" / save_id
        saves.mkdir(parents=True)
        (saves / "DATA.BIN").write_bytes(b"x" * (7 * 1024 * 1024))
        crowded_card = self.root / "crowded-card.ps2"
        build_card(str(saves.parent), str(crowded_card), size_mb=8)

        incoming = self.root / "larger-replacement.psu"
        incoming.write_bytes(_package(save_id, b"y" * (1024 * 1024)))
        preview = preview_batch_package_import((str(incoming),), str(crowded_card))
        self.assertGreater(
            preview.items[0].import_preview.estimated_size_bytes,
            preview.items[0].import_preview.free_bytes,
        )

        result = import_batch_package_saves(preview, replace_items=(0,))

        self.assertEqual(result.outcome, "completed", result.error)
        self.assertEqual(result.items[0].status, "succeeded", result.items[0].error)
        save, = inspect_memory_card(str(crowded_card)).saves
        self.assertEqual(save.size_bytes, 1024 * 1024)

    def test_duplicate_batch_conflict_is_reported_and_can_be_skipped(self):
        preview = self._preview([self.sources[0], self.sources[0]])
        self.assertIn(
            "An earlier batch item has the same save directory ID.",
            preview.items[1].conflicts,
        )
        result = import_batch_package_saves(preview, skip_items=(1,))
        self.assertEqual([item.status for item in result.items], ["succeeded", "skipped"])
        self.assertEqual(len(inspect_memory_card(str(self.card)).saves), 1)

    def test_cancellation_between_items_reports_partial_work(self):
        progress = []
        preview = self._preview()
        result = import_batch_package_saves(
            preview,
            progress=lambda item, completed, total: progress.append((item.status, completed, total)),
            is_cancelled=lambda: len(progress) > 0,
        )
        self.assertEqual(result.outcome, "cancelled")
        self.assertEqual([item.status for item in result.items], ["succeeded", "cancelled"])
        self.assertEqual(progress, [("succeeded", 1, 2)])

    def test_external_change_between_items_stops_without_retrying(self):
        preview = self._preview()

        def mutate_after_first(result, completed, total):
            if completed == 1:
                current = self.card.stat()
                os.utime(self.card, ns=(current.st_atime_ns, current.st_mtime_ns + 1_000_000))

        result = import_batch_package_saves(preview, progress=mutate_after_first)
        self.assertEqual(result.outcome, "uncertain")
        self.assertEqual([item.status for item in result.items], ["succeeded", "uncertain"])
        self.assertIn("changed outside this batch", result.items[1].error)
        self.assertEqual(len(inspect_memory_card(str(self.card)).saves), 1)


if __name__ == "__main__":
    unittest.main()

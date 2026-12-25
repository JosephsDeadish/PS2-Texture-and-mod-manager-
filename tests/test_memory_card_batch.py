"""Batch package previews and non-destructive conversion execution."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.memory_card import MemoryCardError
from src.core.memory_card_batch import convert_batch, preview_batch_conversion
from src.core.memory_card_packages import convert_save_package, inspect_save_package
from tests.test_memory_card_xps import _xps


class BatchConversionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.dest = self.root / "output"
        self.dest.mkdir()

    def source(self, name, directory_id="BESLES-TEST", payload=b"payload"):
        path = self.root / name
        path.write_bytes(_xps([("DATA.BIN", payload)]).replace(
            b"BESLES-TEST", directory_id.encode("ascii"),
        ))
        return path

    def test_preview_content_conflicts_errors_and_no_writes(self):
        first = self.source("first.psu")
        second = self.source("second.dat")
        invalid = self.root / "bad.xps"
        invalid.write_bytes(b"not a package")
        existing = self.dest / "besles-test.PSU"
        existing.write_bytes(b"keep")
        preview = preview_batch_conversion([first, second, invalid], "PSU", self.dest)
        self.assertEqual(preview.items[0].source_format, "xps")
        self.assertEqual(len(preview.items[0].conflicts), 2)
        self.assertEqual(len(preview.items[1].conflicts), 2)
        self.assertTrue(preview.items[2].error)
        result = convert_batch(preview, allow_metadata_loss=True)
        self.assertEqual([item.status for item in result.items], ["skipped", "skipped", "failed"])
        self.assertEqual(existing.read_bytes(), b"keep")
        self.assertEqual(len(list(self.dest.iterdir())), 1)

    def test_partial_success_source_change_and_progress(self):
        first = self.source("first.dat")
        second = self.source("second.dat", "BESLES-ALT1")
        preview = preview_batch_conversion([first, second], "psu", self.dest)
        second.write_bytes(_xps([("DATA.BIN", b"changed")]).replace(
            b"BESLES-TEST", b"BESLES-ALT1",
        ))
        events = []
        result = convert_batch(
            preview, allow_metadata_loss=True,
            progress=lambda item, done, total: events.append((item.status, done, total)),
        )
        self.assertEqual(events, [("succeeded", 1, 2), ("failed", 2, 2)])
        self.assertEqual(inspect_save_package(result.items[0].output_path)[0], "psu")
        self.assertIn("changed", result.items[1].error.lower())
        self.assertFalse((self.dest / "BESLES-ALT1.psu").exists())

    def test_loss_opt_in_and_cbs_attributes(self):
        source = self.source("source.bin")
        extracted = Path(convert_save_package(source, "directory", self.root / "extracted"))
        metadata = extracted / ".ps2mm-save-metadata.json"
        manifest = json.loads(metadata.read_text())
        manifest["files"][0]["attributes"] = 7
        metadata.write_text(json.dumps(manifest))
        preview = preview_batch_conversion([extracted], "cbs", self.dest)
        self.assertTrue(preview.requires_metadata_loss_opt_in)
        self.assertTrue(preview.items[0].metadata_warnings)
        self.assertEqual(convert_batch(preview).items[0].status, "skipped")
        self.assertFalse(list(self.dest.iterdir()))
        result = convert_batch(preview, allow_metadata_loss=True)
        self.assertEqual(result.items[0].status, "succeeded", result.items[0].error)
        self.assertEqual(inspect_save_package(result.items[0].output_path)[0], "cbs")

    def test_extract_and_sps_round_trip_with_consent(self):
        source = self.source("source.psu")
        preview = preview_batch_conversion([source], "directory", self.dest)
        self.assertTrue(preview.items[0].requires_metadata_loss_opt_in)
        self.assertEqual(convert_batch(preview).items[0].status, "skipped")
        result = convert_batch(preview, allow_metadata_loss=True)
        extracted = Path(result.items[0].output_path)
        self.assertEqual((extracted / "DATA.BIN").read_bytes(), b"payload")
        other = self.root / "other"
        other.mkdir()
        preview = preview_batch_conversion([extracted], "sps", other)
        result = convert_batch(preview, allow_metadata_loss=True)
        self.assertEqual(result.items[0].status, "succeeded", result.items[0].error)
        self.assertEqual(Path(result.items[0].output_path).suffix, ".sps")
        self.assertEqual(inspect_save_package(result.items[0].output_path)[0], "xps")

    def test_source_directory_change_is_rejected(self):
        source = self.source("source.bin")
        extracted = Path(convert_save_package(source, "directory", self.root / "extracted"))
        preview = preview_batch_conversion([extracted], "psu", self.dest)
        (extracted / "DATA.BIN").write_bytes(b"changed")
        result = convert_batch(preview, allow_metadata_loss=True)
        self.assertEqual(result.items[0].status, "failed")
        self.assertFalse(list(self.dest.iterdir()))

    def test_new_conflict_after_preview_never_overwrites(self):
        source = self.source("source.bin")
        preview = preview_batch_conversion([source], "psu", self.dest)
        output = self.dest / "BESLES-TEST.psu"
        output.write_bytes(b"do not replace")
        result = convert_batch(preview, allow_metadata_loss=True)
        self.assertEqual(result.items[0].status, "failed")
        self.assertEqual(output.read_bytes(), b"do not replace")

    def test_cancellation_and_callback_errors_preserve_partial_results(self):
        sources = [self.source("a", "BESLES-TEST"), self.source("b", "BESLES-ALT1")]
        preview = preview_batch_conversion(sources, "psu", self.dest)
        checks = iter((False, True))
        progress = []
        result = convert_batch(
            preview, allow_metadata_loss=True,
            is_cancelled=lambda: next(checks),
            progress=lambda item, done, total: progress.append(done),
        )
        self.assertTrue(result.cancelled)
        self.assertEqual([item.status for item in result.items], ["succeeded", "cancelled"])
        self.assertEqual(progress, [1])

        other = self.root / "other"
        other.mkdir()
        preview = preview_batch_conversion(sources, "psu", other)
        def broken(*args):
            raise RuntimeError("UI failed")
        result = convert_batch(preview, allow_metadata_loss=True, progress=broken)
        self.assertEqual([item.status for item in result.items], ["succeeded", "skipped"])
        self.assertIn("UI failed", result.error)
        self.assertTrue(Path(result.items[0].output_path).exists())

    def test_cancellation_callback_failure_reports_unattempted_items(self):
        source = self.source("source")
        preview = preview_batch_conversion([source], "psu", self.dest)
        def broken():
            raise RuntimeError("cancel check failed")
        result = convert_batch(preview, allow_metadata_loss=True, is_cancelled=broken)
        self.assertFalse(result.cancelled)
        self.assertEqual(result.items[0].status, "skipped")
        self.assertIn("cancel check failed", result.error)
        self.assertFalse(list(self.dest.iterdir()))

    def test_destination_replaced_and_symlink_source_rejected(self):
        source = self.source("source.bin")
        link = self.root / "link"
        link.symlink_to(source)
        preview = preview_batch_conversion([source, link], "psu", self.dest)
        self.assertTrue(preview.items[1].error)
        self.dest.rename(self.root / "old-output")
        self.dest.mkdir()
        result = convert_batch(preview, allow_metadata_loss=True)
        self.assertEqual(result.items[0].status, "failed")
        self.assertIn("Destination changed", result.items[0].error)
        self.assertFalse(list(self.dest.iterdir()))

    def test_race_at_publication_is_reported_without_replacement(self):
        source = self.source("source.bin")
        preview = preview_batch_conversion([source], "psu", self.dest)
        output = self.dest / "BESLES-TEST.psu"
        from src.core import memory_card_batch
        original = memory_card_batch.convert_save_package

        def competing_writer(*args, **kwargs):
            output.write_bytes(b"other writer")
            return original(*args, **kwargs)

        with patch.object(memory_card_batch, "convert_save_package", competing_writer):
            result = convert_batch(preview, allow_metadata_loss=True)
        self.assertEqual(result.items[0].status, "failed")
        self.assertEqual(output.read_bytes(), b"other writer")

    def test_invalid_destination_and_options(self):
        source = self.source("source.bin")
        with self.assertRaises(MemoryCardError):
            preview_batch_conversion([source], "max", self.dest)
        with self.assertRaises(TypeError):
            preview_batch_conversion(source, "psu", self.dest)
        with self.assertRaises(MemoryCardError):
            preview_batch_conversion([source], "psu", self.root / "missing")


if __name__ == "__main__":
    unittest.main()

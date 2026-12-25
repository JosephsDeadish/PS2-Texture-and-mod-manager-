import hashlib
import importlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mymc_py.builder import build_card

from src.core.memory_card_backend import (
    MemoryCardBackendError,
    inspect_memory_card,
)
from src.core.memory_card import MemoryCardError, export_save_directory


class MemoryCardBackendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.saves = self.root / "saves"
        save = self.saves / "BESLES-TEST00001"
        save.mkdir(parents=True)
        (save / "icon.sys").write_bytes(b"PS2D" + b"\0" * 1020)
        (save / "SAVEDATA.BIN").write_bytes(bytes(range(256)) * 20)
        self.card = self.root / "card.ps2"
        build_card(str(self.saves), str(self.card), size_mb=8)

    def test_inspects_synthetic_ecc_card_and_preserves_internal_metadata(self):
        original_hash = hashlib.sha256(self.card.read_bytes()).digest()

        inspection = inspect_memory_card(self.card)

        self.assertTrue(inspection.filesystem_valid)
        self.assertEqual(inspection.format_name, "PS2 raw image (512-byte pages + ECC spare)")
        self.assertEqual(inspection.physical_capacity_bytes, 8 * 1024 * 1024)
        self.assertEqual(inspection.ecc_pages_checked, 16384)
        self.assertEqual(inspection.ecc_corrected_pages, 0)
        self.assertGreater(inspection.allocatable_capacity_bytes, 0)
        self.assertGreater(inspection.free_bytes, 0)
        self.assertGreater(inspection.used_bytes, 0)
        save, = inspection.saves
        self.assertEqual(save.dir_name, "BESLES-TEST00001")
        self.assertEqual(
            {file.name for file in save.files},
            {"icon.sys", "SAVEDATA.BIN"},
        )
        self.assertEqual(
            hashlib.sha256(self.card.read_bytes()).digest(), original_hash,
        )

    def test_rejects_truncated_card_image(self):
        self.card.write_bytes(self.card.read_bytes()[:-512])

        with self.assertRaisesRegex(
            MemoryCardBackendError, "not a standard",
        ):
            inspect_memory_card(self.card)

    def test_rejects_allocation_geometry_before_filesystem_scan(self):
        ps2mc_module = importlib.import_module("mymc_py.ps2mc")
        original_factory = ps2mc_module.ps2mc

        def malformed_card(*args, **kwargs):
            card = original_factory(*args, **kwargs)
            card.allocatable_cluster_end = 0xFFFFFFFF
            return card

        with patch("mymc_py.ps2mc.ps2mc", side_effect=malformed_card):
            with self.assertRaisesRegex(
                MemoryCardBackendError, "allocation geometry",
            ):
                inspect_memory_card(self.card)

    def test_rejects_nonstandard_image_length_before_filesystem_scan(self):
        with self.card.open("ab") as stream:
            stream.write(b"\0")

        with self.assertRaisesRegex(
            MemoryCardBackendError, "not a standard",
        ):
            inspect_memory_card(self.card)

    def test_rejects_uncorrectable_ecc_damage_without_repair(self):
        data = bytearray(self.card.read_bytes())
        page_size, spare_size, page = 512, 16, 100
        offset = page * (page_size + spare_size)
        data[offset] ^= 0x01
        data[offset + 1] ^= 0x02
        self.card.write_bytes(data)
        corrupted_hash = hashlib.sha256(self.card.read_bytes()).digest()

        with self.assertRaisesRegex(MemoryCardBackendError, "ECC error"):
            inspect_memory_card(self.card)

        self.assertEqual(hashlib.sha256(self.card.read_bytes()).digest(), corrupted_hash)

    def test_refuses_correctable_ecc_damage_instead_of_silently_repairing(self):
        data = bytearray(self.card.read_bytes())
        page_size, spare_size, page = 512, 16, 100
        data[page * (page_size + spare_size)] ^= 0x01
        self.card.write_bytes(data)

        with self.assertRaisesRegex(MemoryCardBackendError, "correctable ECC damage"):
            inspect_memory_card(self.card)

    def test_inspects_synthetic_no_ecc_card_as_a_distinct_format(self):
        card = self.root / "no-ecc.ps2"
        raw = self.card.read_bytes()
        card.write_bytes(b"".join(
            raw[offset:offset + 512]
            for offset in range(0, len(raw), 528)
        ))

        inspection = inspect_memory_card(card)

        self.assertTrue(inspection.filesystem_valid)
        self.assertEqual(inspection.format_name, "PS2 raw image (no spare/ECC)")
        self.assertEqual(inspection.physical_capacity_bytes, 8 * 1024 * 1024)
        self.assertEqual(inspection.ecc_pages_checked, 0)
        save, = inspection.saves
        self.assertEqual(save.dir_name, "BESLES-TEST00001")

    def test_extracts_validated_save_files_and_preserves_metadata_without_card_writes(self):
        save_dir = self.saves / "BESLES-TEST00001"
        self.card.unlink()
        build_card(str(self.saves), str(self.card), size_mb=8)
        from mymc_py.ps2mc import ps2mc
        with self.card.open("r+b") as stream:
            filesystem = ps2mc(stream, ignore_ecc=False)
            filesystem.mkdir(b"/BESLES-TEST00001/nested")
            nested_file = filesystem.open(
                b"/BESLES-TEST00001/nested/EXTRA.DAT", "wb",
            )
            nested_file.write(b"nested save contents")
            nested_file.close()
            filesystem.close()
        original_hash = hashlib.sha256(self.card.read_bytes()).digest()
        output_root = self.root / "exports"

        exported = Path(export_save_directory(
            str(self.card), "BESLES-TEST00001", str(output_root),
        ))

        self.assertEqual(
            (exported / "SAVEDATA.BIN").read_bytes(),
            (save_dir / "SAVEDATA.BIN").read_bytes(),
        )
        self.assertEqual(
            (exported / "nested" / "EXTRA.DAT").read_bytes(),
            b"nested save contents",
        )
        manifest = json.loads((exported / ".ps2mm-save-metadata.json").read_text())
        self.assertEqual(manifest["save_directory"], "BESLES-TEST00001")
        self.assertEqual(
            {item["path"] for item in manifest["files"]},
            {"icon.sys", "SAVEDATA.BIN", "nested/EXTRA.DAT"},
        )
        self.assertTrue(all(item["sha256"] for item in manifest["files"]))
        self.assertEqual(manifest["directories"][0]["path"], "nested")
        self.assertEqual(hashlib.sha256(self.card.read_bytes()).digest(), original_hash)

    def test_extraction_never_overwrites_an_existing_save_folder(self):
        existing = self.root / "exports" / "BESLES-TEST00001"
        existing.mkdir(parents=True)
        marker = existing / "keep.txt"
        marker.write_text("preserve")

        with self.assertRaisesRegex(MemoryCardError, "File exists|already exists"):
            export_save_directory(
                str(self.card), "BESLES-TEST00001", str(existing.parent),
            )

        self.assertEqual(marker.read_text(), "preserve")

    def test_extraction_rejects_host_unsafe_names_and_cleans_partial_output(self):
        from mymc_py.ps2mc import ps2mc

        with self.card.open("r+b") as stream:
            filesystem = ps2mc(stream, ignore_ecc=False)
            unsafe = filesystem.open(
                b"/BESLES-TEST00001/bad\\name.dat", "wb",
            )
            unsafe.write(b"unsafe path")
            unsafe.close()
            filesystem.close()

        output_root = self.root / "unsafe-exports"
        with self.assertRaisesRegex(MemoryCardError, "cannot be safely exported"):
            export_save_directory(
                str(self.card), "BESLES-TEST00001", str(output_root),
            )
        self.assertEqual(list(output_root.iterdir()), [])

    def test_inspects_pcsx2_32_and_64_mib_cards(self):
        from mymc_py.ps2mc import ps2mc

        for size_mb in (32, 64):
            with self.subTest(size_mb=size_mb):
                card = self.root / f"card-{size_mb}.ps2"
                pages = size_mb * 1024 * 1024 // 512
                with card.open("w+b") as stream:
                    filesystem = ps2mc(
                        stream, ignore_ecc=True,
                        params=(True, 512, 16, pages),
                    )
                    filesystem.close()

                inspection = inspect_memory_card(card)

                self.assertEqual(
                    inspection.physical_capacity_bytes,
                    size_mb * 1024 * 1024,
                )
                self.assertEqual(
                    inspection.clusters_per_card,
                    size_mb * 1024,
                )
                self.assertTrue(inspection.filesystem_valid)
                self.assertEqual(inspection.saves, ())


if __name__ == "__main__":
    unittest.main()

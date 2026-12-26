import hashlib
import importlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mymc_py.builder import build_card

from src.core.memory_card_backend import (
    MemoryCardBackendError,
    inspect_memory_card,
)
from src.core.memory_card import (
    MemoryCardError,
    create_formatted_memcard,
    export_save_directory,
    import_extracted_save_directory,
    preview_extracted_save_import,
)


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

    def test_imports_extracted_save_transactionally_and_preserves_metadata(self):
        nested = self.root / "exports-source"
        with self.card.open("r+b") as stream:
            from mymc_py.ps2mc import ps2mc
            filesystem = ps2mc(stream, ignore_ecc=False)
            filesystem.mkdir(b"/BESLES-TEST00001/nested")
            target = filesystem.open(
                b"/BESLES-TEST00001/nested/EXTRA.DAT", "wb",
            )
            target.write(b"nested save contents")
            target.close()
            filesystem.close()
        source_inspection = inspect_memory_card(self.card)
        exported = Path(export_save_directory(
            str(self.card), "BESLES-TEST00001", str(nested),
        ))
        target_card = self.root / "import-target.ps2"
        create_formatted_memcard(str(target_card), 8)
        original = target_card.read_bytes()

        preview = preview_extracted_save_import(str(exported), str(target_card))
        self.assertEqual(preview.directory_id, "BESLES-TEST00001")
        self.assertEqual(preview.file_count, 3)
        self.assertFalse(preview.replaces_existing)
        backup = Path(import_extracted_save_directory(str(exported), str(target_card)))

        imported = inspect_memory_card(target_card)
        source_save, = source_inspection.saves
        imported_save, = imported.saves
        self.assertEqual(imported_save.dir_name, source_save.dir_name)
        self.assertEqual(imported_save.mode, source_save.mode)
        self.assertEqual(imported_save.attributes, source_save.attributes)
        self.assertEqual(imported_save.created_at, source_save.created_at)
        self.assertEqual(imported_save.modified_at, source_save.modified_at)
        self.assertEqual(
            {
                (item.relative_path.split("/", 1)[1], item.size_bytes, item.mode,
                 item.attributes, item.created_at, item.modified_at)
                for item in imported_save.files
            },
            {
                (item.relative_path.split("/", 1)[1], item.size_bytes, item.mode,
                 item.attributes, item.created_at, item.modified_at)
                for item in source_save.files
            },
        )
        self.assertEqual(
            (exported / "nested" / "EXTRA.DAT").read_bytes(),
            b"nested save contents",
        )
        self.assertTrue(imported.filesystem_valid)
        self.assertEqual(backup.read_bytes(), original)

    def test_import_inspects_and_backs_up_with_the_exclusive_destination_handle(self):
        exported = Path(export_save_directory(
            str(self.card), "BESLES-TEST00001", str(self.root / "locked-handle-export"),
        ))
        target_card = self.root / "locked-handle-target.ps2"
        create_formatted_memcard(str(target_card), 8)
        original = target_card.read_bytes()

        backup = Path(import_extracted_save_directory(str(exported), str(target_card)))

        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_bytes(), original)
        imported, = inspect_memory_card(target_card).saves
        self.assertEqual(imported.dir_name, "BESLES-TEST00001")

    def test_export_reuses_exclusive_source_handle_and_rejects_another_card(self):
        from src.core.memory_card import (
            _close_exclusive_card_access,
            _open_exclusive_card_access,
        )

        other = self.root / "other.ps2"
        create_formatted_memcard(str(other), 8)
        descriptor = _open_exclusive_card_access(self.card)
        try:
            exported = Path(export_save_directory(
                str(self.card), "BESLES-TEST00001", str(self.root / "locked-export"),
                source_descriptor=descriptor,
            ))
            self.assertEqual(
                (exported / "SAVEDATA.BIN").read_bytes(), bytes(range(256)) * 20,
            )
            with self.assertRaises(MemoryCardError):
                export_save_directory(
                    str(other), "BESLES-TEST00001", str(self.root / "wrong-export"),
                    source_descriptor=descriptor,
                )
        finally:
            _close_exclusive_card_access(descriptor)

    def test_duplicate_save_requires_explicit_replacement_review(self):
        target_card = self.root / "duplicate-target.ps2"
        target_card.write_bytes(self.card.read_bytes())
        output_root = self.root / "duplicate-export"
        exported = Path(export_save_directory(
            str(self.card), "BESLES-TEST00001", str(output_root),
        ))
        original = target_card.read_bytes()
        preview = preview_extracted_save_import(str(exported), str(target_card))

        self.assertTrue(preview.replaces_existing)
        with self.assertRaisesRegex(MemoryCardError, "already exists"):
            import_extracted_save_directory(str(exported), str(target_card))
        self.assertEqual(target_card.read_bytes(), original)

        backup = Path(import_extracted_save_directory(
            str(exported), str(target_card), replace_existing=True,
        ))
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(
            [save.dir_name for save in inspect_memory_card(target_card).saves],
            ["BESLES-TEST00001"],
        )

    def test_import_rejects_manifest_path_and_content_tampering(self):
        target_card = self.root / "tamper-target.ps2"
        create_formatted_memcard(str(target_card), 8)
        original = target_card.read_bytes()
        output_root = self.root / "tamper-export"
        exported = Path(export_save_directory(
            str(self.card), "BESLES-TEST00001", str(output_root),
        ))
        metadata = exported / ".ps2mm-save-metadata.json"
        manifest = json.loads(metadata.read_text(encoding="utf-8"))
        original_path = manifest["files"][0]["path"]
        manifest["files"][0]["path"] = "../escape"
        metadata.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(MemoryCardError, "unsafe relative path"):
            import_extracted_save_directory(str(exported), str(target_card))
        self.assertEqual(target_card.read_bytes(), original)

        manifest["files"][0]["path"] = original_path
        metadata.write_text(json.dumps(manifest), encoding="utf-8")
        file_path = exported.joinpath(*original_path.split("/"))
        file_path.write_bytes(b"x" * manifest["files"][0]["size_bytes"])
        with self.assertRaisesRegex(MemoryCardError, "size or hash validation"):
            import_extracted_save_directory(str(exported), str(target_card))
        self.assertEqual(target_card.read_bytes(), original)

    def test_import_refuses_an_existing_exclusive_card_lock(self):
        from src.core.memory_card import (
            _close_exclusive_card_access,
            _open_exclusive_card_access,
        )

        target_card = self.root / "locked-target.ps2"
        create_formatted_memcard(str(target_card), 8)
        exported = Path(export_save_directory(
            str(self.card), "BESLES-TEST00001", str(self.root / "locked-export"),
        ))
        original = target_card.read_bytes()
        lock = _open_exclusive_card_access(target_card)
        try:
            with self.assertRaisesRegex(MemoryCardError, "exclusive access"):
                import_extracted_save_directory(str(exported), str(target_card))
        finally:
            _close_exclusive_card_access(lock)
        self.assertEqual(target_card.read_bytes(), original)

    def test_import_does_not_replace_card_when_verified_backup_fails(self):
        from src.core import memory_card

        target_card = self.root / "backup-failure-target.ps2"
        create_formatted_memcard(str(target_card), 8)
        original = target_card.read_bytes()
        exported = Path(export_save_directory(
            str(self.card), "BESLES-TEST00001", str(self.root / "backup-failure-export"),
        ))
        with patch.object(
            memory_card, "backup_memcard", side_effect=OSError("backup disk full"),
        ):
            with self.assertRaisesRegex(MemoryCardError, "backup disk full"):
                import_extracted_save_directory(str(exported), str(target_card))
        self.assertEqual(target_card.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".backup-failure-target.ps2.save-import-*.tmp")), [])

    def test_import_does_not_replace_card_when_atomic_commit_fails(self):
        from src.core import memory_card

        target_card = self.root / "commit-failure-target.ps2"
        create_formatted_memcard(str(target_card), 8)
        original = target_card.read_bytes()
        exported = Path(export_save_directory(
            str(self.card), "BESLES-TEST00001", str(self.root / "commit-failure-export"),
        ))
        if os.name == "nt":
            publish_failure = patch.object(
                memory_card, "_replace_card_path_windows",
                side_effect=OSError("commit failed"),
            )
        else:
            publish_failure = patch.object(
                memory_card, "_exchange_card_paths", return_value=False,
            )
        with publish_failure:
            with patch.object(memory_card.os, "replace", side_effect=OSError("commit failed")):
                with self.assertRaisesRegex(MemoryCardError, "commit failed"):
                    import_extracted_save_directory(str(exported), str(target_card))
        self.assertEqual(target_card.read_bytes(), original)
        self.assertEqual(list(self.root.glob(".commit-failure-target.ps2.save-import-*.tmp")), [])

    def test_import_rolls_back_replacement_when_directory_sync_fails(self):
        from src.core import memory_card

        target_card = self.root / "sync-failure-target.ps2"
        create_formatted_memcard(str(target_card), 8)
        original = target_card.read_bytes()
        exported = Path(export_save_directory(
            str(self.card), "BESLES-TEST00001", str(self.root / "sync-failure-export"),
        ))
        sync_directory = memory_card._sync_directory
        initial_file_identity = (
            target_card.stat().st_dev, target_card.stat().st_ino,
        )
        failure_injected = False

        def fail_commit_sync(path):
            nonlocal failure_injected
            current_info = target_card.stat()
            current_file_identity = (current_info.st_dev, current_info.st_ino)
            if not failure_injected and current_file_identity != initial_file_identity:
                failure_injected = True
                raise OSError("commit directory sync failed")
            return sync_directory(path)

        with patch.object(memory_card, "_sync_directory", side_effect=fail_commit_sync):
            with self.assertRaisesRegex(
                MemoryCardError, r"original card (?:was )?restored",
            ):
                import_extracted_save_directory(str(exported), str(target_card))

        self.assertTrue(failure_injected)
        self.assertEqual(target_card.read_bytes(), original)

    def test_import_detects_card_change_after_backup_without_overwriting_it(self):
        from src.core import memory_card

        target_card = self.root / "external-change-target.ps2"
        create_formatted_memcard(str(target_card), 8)
        original = target_card.read_bytes()
        changed = bytearray(original)
        changed[1000] ^= 1
        exported = Path(export_save_directory(
            str(self.card), "BESLES-TEST00001", str(self.root / "external-change-export"),
        ))
        real_backup = memory_card.backup_memcard
        backup_paths = []

        def backup_then_modify(card, backup_dir, *, source_descriptor=None):
            backup_path = real_backup(
                card, backup_dir, source_descriptor=source_descriptor,
            )
            backup_paths.append(Path(backup_path))
            os.lseek(source_descriptor, 1000, os.SEEK_SET)
            os.write(source_descriptor, bytes(changed[1000:1001]))
            return backup_path

        with patch.object(memory_card, "backup_memcard", side_effect=backup_then_modify):
            with self.assertRaisesRegex(MemoryCardError, "changed or backup verification failed"):
                import_extracted_save_directory(str(exported), str(target_card))
        self.assertEqual(target_card.read_bytes(), bytes(changed))
        self.assertEqual(backup_paths[0].read_bytes(), original)
        self.assertEqual(list(self.root.glob(".external-change-target.ps2.save-import-*.tmp")), [])

    def test_imports_on_all_supported_ecc_card_capacities(self):
        exported = Path(export_save_directory(
            str(self.card), "BESLES-TEST00001", str(self.root / "capacity-export"),
        ))
        for size_mb in (8, 16, 32, 64):
            with self.subTest(size_mb=size_mb):
                target_card = self.root / f"capacity-{size_mb}.ps2"
                create_formatted_memcard(str(target_card), size_mb)
                import_extracted_save_directory(str(exported), str(target_card))
                inspection = inspect_memory_card(target_card)
                self.assertEqual(
                    inspection.physical_capacity_bytes,
                    size_mb * 1024 * 1024,
                )
                self.assertEqual(
                    [save.dir_name for save in inspection.saves],
                    ["BESLES-TEST00001"],
                )
                self.assertTrue(inspection.filesystem_valid)

    def test_imports_into_supported_data_only_card_image(self):
        from src.core.memory_card import create_formatted_memcard

        ecc_card = self.root / "data-only-source.ps2"
        create_formatted_memcard(str(ecc_card), 8)
        raw = ecc_card.read_bytes()
        data_only = self.root / "data-only-target.ps2"
        data_only.write_bytes(b"".join(
            raw[offset:offset + 512]
            for offset in range(0, len(raw), 528)
        ))
        exported = Path(export_save_directory(
            str(self.card), "BESLES-TEST00001", str(self.root / "data-only-export"),
        ))

        import_extracted_save_directory(str(exported), str(data_only))

        inspection = inspect_memory_card(data_only)
        self.assertEqual(inspection.spare_size, 0)
        self.assertEqual(
            [save.dir_name for save in inspection.saves],
            ["BESLES-TEST00001"],
        )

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

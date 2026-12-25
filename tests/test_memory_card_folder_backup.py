import errno
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from src.core.memory_card_folder_backup import (
    FolderCardBackupError,
    FolderCardBackupCancelled,
    backup_folder_card,
    preview_folder_card_backup,
    preview_folder_card_restore,
    restore_folder_card_backup,
)
import src.core.memory_card_folder_backup as backup_module


def _formatted_superblock():
    clusters = 8 * 1024
    offset = clusters // 0x100 + 9
    end = clusters - 0x10 - offset
    blocks = clusters // 8
    raw = bytearray(b"\xff" * 8192)
    raw[0x16] = 0x6F
    struct.pack_into("<HHH", raw, 0x28, 512, 2, 16)
    struct.pack_into(
        "<6I", raw, 0x30, clusters, offset, end, 2, blocks - 1, blocks - 2,
    )
    return bytes(raw)


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux backup backend tests")
class FolderCardBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parent,
            prefix=".folder-card-backup-test-",
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.card = self.root / "Native.ps2"
        self.card.mkdir()
        (self.card / "_pcsx2_superblock").write_bytes(_formatted_superblock())
        (self.card / "_pcsx2_unknown_native_state").write_bytes(b"opaque native bytes")
        (self.card / "future-pcsx2-file").write_bytes(b"not interpreted")
        nested = self.card / "save" / "nested"
        nested.mkdir(parents=True)
        (nested / "DATA.BIN").write_bytes(bytes(range(251)) * 37)
        os.chmod(self.card / "_pcsx2_unknown_native_state", 0o640)
        os.chmod(nested, 0o750)
        os.utime(nested / "DATA.BIN", ns=(1_600_000_000_123_456_789,) * 2)
        os.utime(nested, ns=(1_600_000_001_123_456_789,) * 2)
        os.utime(nested.parent, ns=(1_600_000_002_123_456_789,) * 2)
        os.utime(self.card, ns=(1_600_000_003_123_456_789,) * 2)

    def _backup(self, dest_name="backup.bundle"):
        snapshot = preview_folder_card_backup(self.card)
        return backup_folder_card(
            self.card, self.root / dest_name, expected_snapshot=snapshot
        )

    def test_whole_tree_backup_and_restore_to_new_preserve_raw_entries_and_metadata(self):
        original_file = self.card / "save" / "nested" / "DATA.BIN"
        source_data = original_file.read_bytes()
        source_mode = original_file.stat().st_mode & 0o7777
        source_mtime = original_file.stat().st_mtime_ns
        source_root_mtime = self.card.stat().st_mtime_ns

        result = self._backup()

        copied = Path(result.card_path)
        self.assertEqual((copied / "_pcsx2_unknown_native_state").read_bytes(), b"opaque native bytes")
        self.assertEqual((copied / "future-pcsx2-file").read_bytes(), b"not interpreted")
        self.assertEqual((copied / "save/nested/DATA.BIN").read_bytes(), source_data)
        self.assertEqual(
            (copied / "save/nested/DATA.BIN").stat().st_mode & 0o7777, source_mode
        )
        self.assertEqual((copied / "save/nested/DATA.BIN").stat().st_mtime_ns, source_mtime)
        self.assertEqual(copied.stat().st_mtime_ns, source_root_mtime)
        manifest = json.loads(Path(result.manifest_path).read_text("ascii"))
        self.assertEqual(manifest["format"], "ps2-folder-card-backup")
        self.assertTrue(any(
            item["path"] for item in manifest["entries"]
            if item["type"] == "file" and item["sha256"]
        ))

        restore_snapshot = preview_folder_card_restore(result.bundle_path)
        restored = self.root / "restored-new-card"
        restored_result = restore_folder_card_backup(
            result.bundle_path, restored, expected_snapshot=restore_snapshot
        )
        self.assertEqual(Path(restored_result.destination_path), restored)
        self.assertEqual((restored / "_pcsx2_unknown_native_state").read_bytes(), b"opaque native bytes")
        self.assertEqual((restored / "save/nested/DATA.BIN").read_bytes(), source_data)
        self.assertEqual(restored.stat().st_mtime_ns, source_root_mtime)

    def test_unformatted_marker_only_card_is_accepted(self):
        empty = self.root / "unformatted.ps2"
        empty.mkdir()
        (empty / "_pcsx2_superblock").write_bytes(b"")
        result = backup_folder_card(
            empty, self.root / "empty-backup",
            expected_snapshot=preview_folder_card_backup(empty),
        )
        self.assertEqual(
            (Path(result.card_path) / "_pcsx2_superblock").read_bytes(), b""
        )

    def test_snapshot_mismatch_stops_before_staging(self):
        snapshot = preview_folder_card_backup(self.card)
        (self.card / "future-pcsx2-file").write_bytes(b"changed after preview")
        destination = self.root / "stale-backup"

        with self.assertRaisesRegex(FolderCardBackupError, "changed since preview"):
            backup_folder_card(self.card, destination, expected_snapshot=snapshot)

        self.assertFalse(destination.exists())
        self.assertFalse(list(self.root.glob(".stale-backup.staging-*")))

    def test_existing_destination_is_never_replaced(self):
        destination = self.root / "keep"
        destination.mkdir()
        marker = destination / "user-data"
        marker.write_bytes(b"keep")

        with self.assertRaisesRegex(FolderCardBackupError, "already exists"):
            backup_folder_card(
                self.card, destination,
                expected_snapshot=preview_folder_card_backup(self.card),
            )

        self.assertEqual(marker.read_bytes(), b"keep")

    def test_destination_inside_source_is_rejected(self):
        with self.assertRaisesRegex(FolderCardBackupError, "inside the source"):
            backup_folder_card(
                self.card, self.card / "nested-backup",
                expected_snapshot=preview_folder_card_backup(self.card),
            )

    def test_unrecognized_directory_is_rejected(self):
        other = self.root / "not-a-card"
        other.mkdir()
        (other / "arbitrary").write_bytes(b"data")
        with self.assertRaisesRegex(FolderCardBackupError, "not a recognized"):
            preview_folder_card_backup(other)

    def test_symlink_hardlink_and_fifo_are_rejected(self):
        linked = self.card / "linked"
        try:
            linked.symlink_to(self.card / "future-pcsx2-file")
        except (OSError, NotImplementedError):
            self.skipTest("Symlink creation unavailable.")
        with self.assertRaises(FolderCardBackupError):
            preview_folder_card_backup(self.card)
        linked.unlink()

        hardlink = self.card / "hardlink"
        try:
            os.link(self.card / "future-pcsx2-file", hardlink)
        except OSError as exc:
            self.skipTest(f"Hardlink creation unavailable: {exc}")
        with self.assertRaisesRegex(FolderCardBackupError, "Hard-linked"):
            preview_folder_card_backup(self.card)
        hardlink.unlink()

        fifo = self.card / "named-pipe"
        os.mkfifo(fifo)
        with self.assertRaises(FolderCardBackupError):
            preview_folder_card_backup(self.card)

    def test_xattrs_are_rejected_when_supported(self):
        target = self.card / "future-pcsx2-file"
        try:
            os.setxattr(target, "user.backup-test", b"present")
        except (AttributeError, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno not in (
                errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM,
            ):
                raise
            self.skipTest("Extended attributes are unavailable.")
        with self.assertRaisesRegex(FolderCardBackupError, "extended attributes"):
            preview_folder_card_backup(self.card)

    def test_symlinked_ancestor_is_rejected(self):
        alias = self.root / "card-alias"
        alias.symlink_to(self.card, target_is_directory=True)
        with self.assertRaisesRegex(FolderCardBackupError, "Linked or reparse"):
            preview_folder_card_backup(alias)

        destination_link = self.root / "output-alias"
        destination_link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(FolderCardBackupError, "Linked or reparse"):
            backup_folder_card(
                self.card, destination_link / "new-bundle",
                expected_snapshot=preview_folder_card_backup(self.card),
            )

    def test_bundle_payload_tampering_after_preview_is_rejected(self):
        result = self._backup()
        snapshot = preview_folder_card_restore(result.bundle_path)
        payload = Path(result.card_path) / "future-pcsx2-file"
        payload.write_bytes(b"coordinated edits are not authenticated")
        destination = self.root / "tampered-restore"

        with self.assertRaisesRegex(FolderCardBackupError, "manifest and payload disagree"):
            restore_folder_card_backup(
                result.bundle_path, destination, expected_snapshot=snapshot
            )
        self.assertFalse(destination.exists())

    def test_restore_refuses_snapshot_changed_after_preview(self):
        result = self._backup()
        snapshot = preview_folder_card_restore(result.bundle_path)
        (Path(result.card_path) / "future-pcsx2-file").write_bytes(b"changed")
        with self.assertRaises(FolderCardBackupError):
            restore_folder_card_backup(
                result.bundle_path, self.root / "restore",
                expected_snapshot=snapshot,
            )
        self.assertFalse((self.root / "restore").exists())

    def test_cancel_during_copy_retains_exclusive_staging(self):
        snapshot = preview_folder_card_backup(self.card)
        calls = [0]
        cancelled = [False]

        def progress(_completed, _total, _path):
            calls[0] += 1
            if calls[0] >= 5:
                cancelled[0] = True

        destination = self.root / "cancelled-backup"
        with self.assertRaisesRegex(FolderCardBackupCancelled, "Staging retained"):
            backup_folder_card(
                self.card, destination, expected_snapshot=snapshot,
                progress=progress, cancel=lambda: cancelled[0],
            )
        self.assertFalse(destination.exists())
        self.assertEqual(len(list(self.root.glob(".cancelled-backup.staging-*"))), 1)

    def test_changed_source_during_copy_keeps_staging_without_publishing(self):
        snapshot = preview_folder_card_backup(self.card)
        seen = {}

        def progress(_completed, _total, relative_path):
            seen[relative_path] = seen.get(relative_path, 0) + 1
            if relative_path == "future-pcsx2-file" and seen[relative_path] == 2:
                (self.card / "future-pcsx2-file").write_bytes(b"changed mid-copy")

        destination = self.root / "raced-backup"
        with self.assertRaises(FolderCardBackupError):
            backup_folder_card(
                self.card, destination, expected_snapshot=snapshot,
                progress=progress,
            )
        self.assertGreaterEqual(seen.get("future-pcsx2-file", 0), 2)
        self.assertFalse(destination.exists())
        self.assertEqual(len(list(self.root.glob(".raced-backup.staging-*"))), 1)

    def test_source_identity_swap_during_copy_is_detected(self):
        snapshot = preview_folder_card_backup(self.card)
        seen = {}

        def progress(_completed, _total, relative_path):
            seen[relative_path] = seen.get(relative_path, 0) + 1
            if relative_path == "future-pcsx2-file" and seen[relative_path] == 2:
                path = self.card / relative_path
                before = path.stat()
                replacement = self.card / "replacement.tmp"
                replacement.write_bytes(path.read_bytes())
                os.chmod(replacement, before.st_mode & 0o7777)
                os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
                path.unlink()
                replacement.rename(path)

        destination = self.root / "swapped-backup"
        with self.assertRaisesRegex(FolderCardBackupError, "changed while copying|identity"):
            backup_folder_card(
                self.card, destination, expected_snapshot=snapshot,
                progress=progress,
            )
        self.assertFalse(destination.exists())
        self.assertEqual(len(list(self.root.glob(".swapped-backup.staging-*"))), 1)

    def test_staging_path_substitution_is_not_published(self):
        snapshot = preview_folder_card_backup(self.card)
        destination = self.root / "stage-swap"
        real_publish = backup_module._publish_stage

        def substitute_then_publish(stage_path, *args, **kwargs):
            displaced = stage_path.with_name(stage_path.name + ".verified-original")
            stage_path.rename(displaced)
            stage_path.mkdir()
            return real_publish(stage_path, *args, **kwargs)

        with patch.object(backup_module, "_publish_stage", side_effect=substitute_then_publish):
            with self.assertRaisesRegex(FolderCardBackupError, "identity changed"):
                backup_folder_card(
                    self.card, destination, expected_snapshot=snapshot
                )

        self.assertFalse(destination.exists())
        self.assertEqual(len(list(self.root.glob(".stage-swap.staging-*"))), 2)

    def test_publish_collision_never_replaces_racing_destination(self):
        snapshot = preview_folder_card_backup(self.card)
        destination = self.root / "publish-collision"
        real_publish = backup_module._publish_stage

        def occupy_destination(stage_path, final_path, *args, **kwargs):
            final_path.mkdir()
            (final_path / "keep").write_bytes(b"racing data")
            return real_publish(stage_path, final_path, *args, **kwargs)

        with patch.object(backup_module, "_publish_stage", side_effect=occupy_destination):
            with self.assertRaises(FolderCardBackupError):
                backup_folder_card(
                    self.card, destination, expected_snapshot=snapshot
                )

        self.assertEqual((destination / "keep").read_bytes(), b"racing data")
        self.assertEqual(len(list(self.root.glob(".publish-collision.staging-*"))), 1)

    def test_named_manifest_replacement_after_publication_is_uncertain(self):
        snapshot = preview_folder_card_backup(self.card)
        destination = self.root / "manifest-swap"
        real_publish = backup_module._publish_stage

        def replace_after_rename(stage_path, final_path, *args, **kwargs):
            result = real_publish(stage_path, final_path, *args, **kwargs)
            manifest = final_path / "manifest.json"
            manifest.write_bytes(manifest.read_bytes() + b" ")
            return result

        with patch.object(backup_module, "_publish_stage", side_effect=replace_after_rename):
            with self.assertRaisesRegex(FolderCardBackupError, "manifest"):
                backup_folder_card(
                    self.card, destination, expected_snapshot=snapshot
                )

        self.assertTrue(destination.is_dir())
        self.assertNotEqual(
            (destination / "manifest.json").read_bytes(),
            (destination / "manifest.json").read_bytes().rstrip(),
        )

    def test_parent_sync_failure_after_rename_reports_published_output(self):
        snapshot = preview_folder_card_backup(self.card)
        destination = self.root / "sync-uncertain"
        with patch.object(
            backup_module._LinuxBackend,
            "flush_directory",
            side_effect=OSError("injected directory sync failure"),
        ):
            with self.assertRaisesRegex(FolderCardBackupError, "Published output retained"):
                backup_folder_card(
                    self.card, destination, expected_snapshot=snapshot
                )
        self.assertTrue((destination / "card").is_dir())

    def test_restore_rechecks_pinned_manifest_after_publication(self):
        backup = self._backup()
        snapshot = preview_folder_card_restore(backup.bundle_path)
        destination = self.root / "restore-manifest-race"
        real_publish = backup_module._publish_stage

        def tamper_bundle_manifest(stage_path, final_path, *args, **kwargs):
            result = real_publish(stage_path, final_path, *args, **kwargs)
            manifest = Path(backup.manifest_path)
            manifest.write_bytes(manifest.read_bytes() + b" ")
            return result

        with patch.object(backup_module, "_publish_stage", side_effect=tamper_bundle_manifest):
            with self.assertRaisesRegex(FolderCardBackupError, "Published output retained"):
                restore_folder_card_backup(
                    backup.bundle_path, destination, expected_snapshot=snapshot
                )
        self.assertTrue(destination.is_dir())

    def test_manifest_tampering_is_rejected_before_restore(self):
        result = self._backup()
        manifest = Path(result.manifest_path)
        manifest.write_bytes(manifest.read_bytes() + b" ")
        with self.assertRaises(FolderCardBackupError):
            preview_folder_card_restore(result.bundle_path)

    def test_case_insensitive_sibling_collisions_are_rejected(self):
        with self.assertRaisesRegex(FolderCardBackupError, "Case-insensitive"):
            backup_module._win_check_case_collisions(("Save", "save"))


@unittest.skipUnless(os.name == "nt", "Windows local-NTFS backup tests")
class WindowsFolderCardBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parent,
            prefix=".folder-card-backup-windows-test-",
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.card = self.root / "Native.ps2"
        self.card.mkdir()
        (self.card / "_pcsx2_superblock").write_bytes(_formatted_superblock())
        nested = self.card / "save" / "nested"
        nested.mkdir(parents=True)
        self.payload = bytes(range(251)) * 37
        (nested / "DATA.BIN").write_bytes(self.payload)
        (self.card / "opaque-native-file").write_bytes(b"native data")

    def test_walk_borrows_stage_when_reopening_parent_would_violate_sharing(self):
        backend = backup_module._WindowsBackend()
        with backend.open_directory(self.root) as parent:
            with backend.create_directory_exclusive(parent, "stage", moveable=True) as stage:
                card = stage.path / "card"
                card.mkdir()
                (card / "data").write_bytes(self.payload)
                with self.assertRaises(PermissionError) as conflict:
                    with backend.open_directory(stage.path):
                        pass
                self.assertEqual(conflict.exception.winerror, 32)
                with self.assertRaises(PermissionError) as traversal_conflict:
                    backup_module._win_walk(card)
                self.assertEqual(traversal_conflict.exception.winerror, 32)

                records, size = backup_module._win_walk(card, parent=stage)
                self.assertEqual(size, len(self.payload))
                self.assertEqual(records[1]["parts"], ("data",))
                self.assertEqual(backend.identity(stage), stage.identity)
                records, size = backup_module._win_walk(
                    stage.path, parent=parent, pinned_stage=stage
                )
                self.assertEqual(records[0]["identity"], stage.identity)
                self.assertEqual(size, len(self.payload))
                with self.assertRaisesRegex(FolderCardBackupError, "identity changed"):
                    backup_module._win_walk(self.card, parent=parent, pinned_stage=stage)
                self.assertEqual(backend.identity(stage), stage.identity)
                with self.assertRaises(FolderCardBackupCancelled):
                    backup_module._win_walk(card, parent=stage, cancel=lambda: True)
                self.assertEqual(backend.identity(stage), stage.identity)
                self.assertEqual(backend.identity(parent), parent.identity)

            # Only the moveable stage pin prevented reopening the parent.
            reopened_records, reopened_size = backup_module._win_walk(card)
            self.assertEqual(reopened_size, len(self.payload))
            self.assertEqual(reopened_records[0]["identity"], records[1]["identity"])

    def test_restore_copy_keeps_a_nondelete_stage_pin(self):
        expected_records, expected_bytes = backup_module._win_walk(self.card)
        expected_manifest, _ = backup_module._win_manifest(expected_records)
        backend, parent, _, stage_path, stage_identity, stage = backup_module._win_stage(
            self.root, "restore-copy", moveable=False
        )
        try:
            backup_module._win_robocopy(
                self.card, stage_path, total=expected_bytes,
                destination_identity=(
                    stage_identity[0], int.from_bytes(stage_identity[1], "big")
                ),
            )
            records, size = backup_module._win_walk(
                stage_path, parent=parent, pinned_stage=stage
            )
            self.assertEqual(size, expected_bytes)
            self.assertEqual(backup_module._win_manifest(records)[0], expected_manifest)
            self.assertEqual(backend.identity(stage), stage_identity)
        finally:
            stage.close()
            parent.close()

    def test_backup_restore_and_existing_destination_collision(self):
        bundle = self.root / "backup.bundle"
        backup = backup_folder_card(
            self.card, bundle,
            expected_snapshot=preview_folder_card_backup(self.card),
        )
        self.assertEqual(
            (Path(backup.card_path) / "save" / "nested" / "DATA.BIN").read_bytes(),
            self.payload,
        )
        restore_snapshot = preview_folder_card_restore(bundle)
        destination = self.root / "restored.ps2"
        restored = restore_folder_card_backup(
            bundle, destination, expected_snapshot=restore_snapshot,
        )
        self.assertEqual(Path(restored.destination_path), destination)
        self.assertEqual((destination / "save" / "nested" / "DATA.BIN").read_bytes(), self.payload)
        self.assertEqual((destination / "opaque-native-file").read_bytes(), b"native data")
        self.assertEqual(
            (destination / "_pcsx2_superblock").read_bytes(), _formatted_superblock()
        )

        marker = destination / "keep"
        marker.write_bytes(b"existing destination")
        with self.assertRaises(FolderCardBackupError):
            restore_folder_card_backup(
                bundle, destination, expected_snapshot=restore_snapshot,
            )
        self.assertEqual(marker.read_bytes(), b"existing destination")

    def test_backup_does_not_replace_existing_destination(self):
        destination = self.root / "existing.bundle"
        destination.mkdir()
        marker = destination / "keep"
        marker.write_bytes(b"existing destination")
        snapshot = preview_folder_card_backup(self.card)
        with self.assertRaises(FolderCardBackupError):
            backup_folder_card(
                self.card, destination, expected_snapshot=snapshot,
            )
        self.assertEqual(marker.read_bytes(), b"existing destination")

    def test_alternate_data_streams_survive_verified_backup_and_restore(self):
        native_file = self.card / "opaque-native-file"
        stream_path = Path(f"{native_file}:folder-card-test-stream")
        stream_payload = b"NTFS alternate stream payload"
        stream_path.write_bytes(stream_payload)

        bundle = self.root / "stream-backup"
        backup = backup_folder_card(
            self.card, bundle,
            expected_snapshot=preview_folder_card_backup(self.card),
        )
        copied_stream = Path(
            f"{Path(backup.card_path) / 'opaque-native-file'}:folder-card-test-stream"
        )
        self.assertEqual(copied_stream.read_bytes(), stream_payload)

        restored = self.root / "stream-restored"
        restore_folder_card_backup(
            bundle, restored,
            expected_snapshot=preview_folder_card_restore(bundle),
        )
        self.assertEqual(
            Path(f"{restored / 'opaque-native-file'}:folder-card-test-stream").read_bytes(),
            stream_payload,
        )

    def test_ntfs_permissions_attributes_and_modification_times_are_verified(self):
        source_file = self.card / "opaque-native-file"
        timestamp_ns = 1_600_000_000_123_456_700
        os.utime(source_file, ns=(timestamp_ns, timestamp_ns))
        os.chmod(source_file, stat.S_IREAD)
        self.addCleanup(os.chmod, source_file, stat.S_IWRITE)
        source_info = os.stat(source_file)

        bundle = self.root / "metadata-backup"
        backup = backup_folder_card(
            self.card, bundle,
            expected_snapshot=preview_folder_card_backup(self.card),
        )
        restored = self.root / "metadata-restored"
        restore_folder_card_backup(
            bundle, restored,
            expected_snapshot=preview_folder_card_restore(bundle),
        )

        def metadata_by_path(root):
            records, _total = backup_module._win_walk(root)
            return {
                record["parts"]: (
                    record["stream_sha256"], record["dacl_sha256"],
                    record["attributes"], record["info"].st_mtime_ns,
                )
                for record in records
            }

        source_metadata = metadata_by_path(self.card)
        self.assertEqual(metadata_by_path(Path(backup.card_path)), source_metadata)
        self.assertEqual(metadata_by_path(restored), source_metadata)
        restored_info = os.stat(restored / "opaque-native-file")
        self.assertEqual(restored_info.st_file_attributes, source_info.st_file_attributes)
        self.assertEqual(restored_info.st_mtime_ns, source_info.st_mtime_ns)

    def test_reparse_points_are_rejected_in_the_card_tree(self):
        target = self.card / "save"
        junction = self.card / "linked-save"
        result = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", str(junction), str(target)],
            capture_output=True, text=True,
        )
        if result.returncode:
            self.skipTest("Creating a junction is not permitted on this runner.")
        with self.assertRaisesRegex(FolderCardBackupError, "Reparse points"):
            preview_folder_card_backup(self.card)

if __name__ == "__main__":
    unittest.main()

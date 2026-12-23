import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.core.mod_manager import (
    ModManager, _canonical_import_root, _copy_import_file,
)
from src.models.mod import ModType


class TextureImportSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def _normalize(self, root, serial="SLUS-20062"):
        ModManager._normalize_texture_structure(root, serial)

    def test_move_failures_cannot_delete_source_or_create_partial_layout(self):
        pack = self.root / "pack"
        replacement = pack / "replacement"
        replacement.mkdir(parents=True)
        texture = replacement / "texture.png"
        texture.write_bytes(b"texture")

        with patch("src.core.mod_manager.shutil.move", side_effect=OSError("move denied")) as move:
            self._normalize(pack)

        move.assert_not_called()
        self.assertEqual(
            (pack / "SLUS-20062" / "replacements" / "texture.png").read_bytes(),
            b"texture",
        )
        self.assertFalse(replacement.exists())

    def test_copy_failure_propagates_and_preserves_original_files(self):
        pack = self.root / "pack"
        replacement = pack / "replacement"
        replacement.mkdir(parents=True)
        texture = replacement / "texture.png"
        texture.write_bytes(b"texture")

        with patch("src.core.mod_manager.shutil.copyfileobj", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                self._normalize(pack)

        self.assertEqual(texture.read_bytes(), b"texture")
        self.assertFalse((pack / "SLUS-20062").exists())

    def test_low_disk_preflight_preserves_original_layout(self):
        pack = self.root / "pack"
        replacement = pack / "replacement"
        replacement.mkdir(parents=True)
        texture = replacement / "texture.png"
        texture.write_bytes(b"texture")
        with patch(
            "src.core.mod_manager.shutil.disk_usage",
            return_value=SimpleNamespace(free=13),
        ):
            with self.assertRaisesRegex(OSError, "staging and publication"):
                self._normalize(pack)
        self.assertEqual(texture.read_bytes(), b"texture")
        self.assertFalse((pack / "SLUS-20062").exists())

    def test_copy_succeeds_when_fchmod_is_unavailable(self):
        source = self.root / "source.bin"
        destination = self.root / "destination.bin"
        source.write_bytes(b"portable")
        with patch("src.core.mod_manager.os.fchmod", None, create=True):
            _copy_import_file(source, destination, source.lstat())
        self.assertEqual(destination.read_bytes(), b"portable")

    def test_optional_timestamp_preservation_can_be_unsupported(self):
        source = self.root / "source.bin"
        destination = self.root / "destination.bin"
        source.write_bytes(b"portable")
        with patch(
            "src.core.mod_manager.os.utime",
            side_effect=NotImplementedError("follow_symlinks is unsupported"),
        ):
            _copy_import_file(source, destination, source.lstat())
        self.assertEqual(destination.read_bytes(), b"portable")

        pack = self.root / "pack"
        replacement = pack / "replacement"
        replacement.mkdir(parents=True)
        (replacement / "texture.png").write_bytes(b"texture")
        with patch(
            "src.core.mod_manager.os.utime",
            side_effect=NotImplementedError("follow_symlinks is unsupported"),
        ):
            self._normalize(pack)
        self.assertTrue((pack / "SLUS-20062" / "replacements" / "texture.png").exists())

    def test_scanner_uses_lstat_identity_not_zeroed_direntry_stat(self):
        pack = self.root / "pack"
        replacement = pack / "replacement"
        replacement.mkdir(parents=True)
        (replacement / "texture.png").write_bytes(b"texture")
        real_scandir = os.scandir

        class FakeEntry:
            def __init__(self, entry):
                self.entry = entry
                self.name = entry.name

            def stat(self, follow_symlinks=False):
                return SimpleNamespace(
                    st_mode=0, st_dev=0, st_ino=0, st_size=0,
                    st_mtime_ns=0, st_ctime_ns=0,
                )

            def is_dir(self, follow_symlinks=True):
                return self.entry.is_dir(follow_symlinks=follow_symlinks)

            def is_symlink(self):
                return self.entry.is_symlink()

        class FakeScan:
            def __init__(self, entries):
                self.entries = entries

            def __enter__(self):
                return iter(self.entries)

            def __exit__(self, *_):
                return False

        def zeroed_scandir(directory):
            with real_scandir(directory) as entries:
                return FakeScan([FakeEntry(entry) for entry in entries])

        with patch("src.core.mod_manager.os.scandir", side_effect=zeroed_scandir):
            self._normalize(pack)
        self.assertEqual(
            (pack / "SLUS-20062" / "replacements" / "texture.png").read_bytes(),
            b"texture",
        )

    def test_darwin_import_canonicalizes_trusted_alias(self):
        canonical = self.root / "real-source"
        canonical.mkdir()
        (canonical / "texture.png").write_bytes(b"texture")
        alias = self.root / "trusted-alias"
        storage = self.root / "storage"

        def normalize_alias(path):
            return canonical if Path(path) == alias.absolute() else Path(path)

        with patch("src.core.mod_manager.sys.platform", "darwin"), patch(
            "src.core.archive._normalise_macos_system_alias",
            side_effect=normalize_alias,
        ):
            self.assertEqual(_canonical_import_root(alias), canonical)
            prepared = ModManager.prepare_install(str(alias), ModType.PNACH, str(storage))
        self.assertTrue((Path(prepared.path) / "texture.png").exists())

    def test_interrupted_prepare_cleans_only_new_storage_and_keeps_source(self):
        source = self.root / "source.bin"
        source.write_bytes(b"unmodified")
        storage = self.root / "storage"
        storage.mkdir()
        existing = storage / "keep"
        existing.write_bytes(b"existing")

        with patch("src.core.mod_manager.shutil.copyfileobj", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                ModManager.prepare_install(str(source), ModType.PNACH, str(storage))

        self.assertEqual(source.read_bytes(), b"unmodified")
        self.assertEqual(existing.read_bytes(), b"existing")
        self.assertEqual(list(storage.iterdir()), [existing])

    def test_nested_wrapper_and_metadata_are_preserved(self):
        pack = self.root / "pack"
        replacement = pack / "outer" / "nested" / "Replacements"
        replacement.mkdir(parents=True)
        (replacement / "texture.png").write_bytes(b"texture")
        (pack / "outer" / "README.txt").write_text("readme")
        (pack / "LICENSE").write_text("license")
        (pack / "outer" / "sidecar.json").write_text("{}")

        self._normalize(pack)

        target = pack / "SLUS-20062" / "replacements" / "texture.png"
        self.assertEqual(target.read_bytes(), b"texture")
        self.assertEqual((pack / "outer" / "README.txt").read_text(), "readme")
        self.assertEqual((pack / "LICENSE").read_text(), "license")
        self.assertEqual((pack / "outer" / "sidecar.json").read_text(), "{}")
        self.assertFalse(replacement.exists())
        self.assertTrue((pack / "outer").is_dir())

    def test_deeply_wrapped_serial_layout_is_unwrapped_without_losing_docs(self):
        pack = self.root / "pack"
        replacement = pack / "outer" / "inner" / "SLUS-20062" / "replacements"
        replacement.mkdir(parents=True)
        (replacement / "texture.png").write_bytes(b"texture")
        (pack / "outer" / "README.txt").write_text("readme")

        self._normalize(pack, "SLES-50000")

        self.assertEqual(
            (pack / "SLUS-20062" / "replacements" / "texture.png").read_bytes(),
            b"texture",
        )
        self.assertEqual((pack / "outer" / "README.txt").read_text(), "readme")
        self.assertFalse((pack / "outer" / "inner").exists())
        self.assertFalse((pack / "SLES-50000").exists())

    def test_multiple_wrapped_serial_layouts_are_unwrapped_independently(self):
        pack = self.root / "pack"
        for wrapper, serial in (("first", "SLUS-20062"), ("second", "SLES-50000")):
            replacement = pack / wrapper / serial / "replacement"
            replacement.mkdir(parents=True)
            (replacement / "texture.png").write_bytes(serial.encode())

        self._normalize(pack, "SCUS-97131")

        for serial in ("SLUS-20062", "SLES-50000"):
            self.assertEqual(
                (pack / serial / "replacements" / "texture.png").read_bytes(),
                serial.encode(),
            )
        self.assertFalse((pack / "SCUS-97131").exists())

    def test_incomplete_wrapped_serial_layout_fails_without_mutation(self):
        pack = self.root / "pack"
        serial_dir = pack / "wrapper" / "SLUS-20062"
        serial_dir.mkdir(parents=True)
        (serial_dir / "texture.png").write_bytes(b"texture")
        with self.assertRaisesRegex(ValueError, "must contain exactly one"):
            self._normalize(pack)
        self.assertEqual((serial_dir / "texture.png").read_bytes(), b"texture")
        self.assertFalse((pack / "SLUS-20062").exists())

    def test_flat_textures_move_while_documents_stay_at_root(self):
        pack = self.root / "pack"
        pack.mkdir()
        (pack / "hash.png").write_bytes(b"texture")
        (pack / "README.txt").write_text("readme")
        self._normalize(pack)
        self.assertTrue((pack / "SLUS-20062" / "replacements" / "hash.png").exists())
        self.assertEqual((pack / "README.txt").read_text(), "readme")

    def test_multiple_serial_layout_is_left_unchanged(self):
        pack = self.root / "pack"
        for serial in ("SLUS-20062", "SLES-50000"):
            directory = pack / serial / "replacements"
            directory.mkdir(parents=True)
            (directory / "texture.png").write_bytes(serial.encode())
        self._normalize(pack, "SCUS-97131")
        self.assertTrue((pack / "SLUS-20062" / "replacements" / "texture.png").exists())
        self.assertTrue((pack / "SLES-50000" / "replacements" / "texture.png").exists())
        self.assertFalse((pack / "SCUS-97131").exists())

    def test_invalid_nonempty_serial_is_an_error(self):
        pack = self.root / "pack"
        pack.mkdir()
        (pack / "texture.png").write_bytes(b"texture")
        with self.assertRaises(ValueError):
            self._normalize(pack, "not-a-serial")
        self.assertTrue((pack / "texture.png").exists())

    def test_ambiguous_game_id_is_rejected_without_guessing(self):
        pack = self.root / "pack"
        replacement = pack / "replacement"
        replacement.mkdir(parents=True)
        texture = replacement / "texture.png"
        texture.write_bytes(b"texture")
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self._normalize(pack, "SLUS-20062 / SLES-50000")
        self.assertEqual(texture.read_bytes(), b"texture")
        self.assertFalse((pack / "SLUS-20062").exists())

    def test_existing_special_serial_layout_is_preserved(self):
        pack = self.root / "pack"
        for game_id in ("ARP2-01201", "IIDX16COMP"):
            texture = pack / game_id / "replacements" / "texture.png"
            texture.parent.mkdir(parents=True)
            texture.write_bytes(game_id.encode())
        self._normalize(pack, "ARP2-01201")
        for game_id in ("ARP2-01201", "IIDX16COMP"):
            self.assertEqual(
                (pack / game_id / "replacements" / "texture.png").read_bytes(),
                game_id.encode(),
            )
        self.assertFalse((pack / "SLUS-20062").exists())

    def test_case_insensitive_duplicate_names_are_rejected(self):
        pack = self.root / "pack"
        pack.mkdir()
        (pack / "Texture.png").write_bytes(b"one")
        (pack / "texture.PNG").write_bytes(b"two")
        with self.assertRaisesRegex(ValueError, "Case-insensitive"):
            self._normalize(pack)
        self.assertTrue((pack / "Texture.png").exists())
        self.assertTrue((pack / "texture.PNG").exists())

    def test_windows_unsafe_name_is_rejected(self):
        pack = self.root / "pack"
        pack.mkdir()
        (pack / "bad:name.png").write_bytes(b"texture")
        with self.assertRaisesRegex(ValueError, "Unsafe import"):
            self._normalize(pack)
        self.assertTrue((pack / "bad:name.png").exists())

    def test_file_blocking_normalized_destination_is_rejected(self):
        pack = self.root / "pack"
        pack.mkdir()
        (pack / "SLUS-20062").write_bytes(b"keep")
        (pack / "texture.png").write_bytes(b"texture")
        with self.assertRaises(FileExistsError):
            self._normalize(pack)
        self.assertEqual((pack / "SLUS-20062").read_bytes(), b"keep")
        self.assertTrue((pack / "texture.png").exists())

    def test_source_links_and_special_files_are_rejected(self):
        outside = self.root / "outside.png"
        outside.write_bytes(b"outside")
        pack = self.root / "pack"
        pack.mkdir()
        try:
            (pack / "link.png").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symbolic links are unavailable")
        with self.assertRaisesRegex(ValueError, "link or reparse"):
            self._normalize(pack)
        self.assertEqual(outside.read_bytes(), b"outside")
        self.assertFalse((pack / "SLUS-20062").exists())
        storage = self.root / "storage"
        with self.assertRaisesRegex(ValueError, "link or reparse"):
            ModManager.prepare_install(str(pack), ModType.TEXTURE_PACK, str(storage))
        self.assertFalse(storage.exists())

    def test_prepare_install_rejects_source_and_ancestor_links(self):
        source = self.root / "source"
        source.mkdir()
        (source / "texture.png").write_bytes(b"texture")
        link = self.root / "source-link"
        ancestor_link = self.root / "linked-parent"
        try:
            link.symlink_to(source, target_is_directory=True)
            ancestor_link.symlink_to(self.root, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symbolic links are unavailable")

        storage = self.root / "storage"
        for path in (link, ancestor_link / "source"):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, "link or reparse"):
                    ModManager.prepare_install(str(path), ModType.TEXTURE_PACK, str(storage))
        self.assertEqual((source / "texture.png").read_bytes(), b"texture")
        self.assertFalse(storage.exists())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "special files are unavailable")
    def test_special_files_are_rejected(self):
        pack = self.root / "pack"
        pack.mkdir()
        os.mkfifo(pack / "pipe")
        with self.assertRaisesRegex(ValueError, "special file"):
            self._normalize(pack)
        self.assertTrue((pack / "pipe").exists())

    def test_recursive_folder_import_is_rejected(self):
        source = self.root / "source"
        storage = source / "storage"
        storage.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "overlaps the source"):
            ModManager.prepare_install(str(source), ModType.TEXTURE_PACK, str(storage))
        self.assertEqual(list(storage.iterdir()), [])

    def test_archive_import_does_not_modify_source_archive(self):
        archive = self.root / "pack.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("replacement/texture.png", b"texture")
        before = archive.read_bytes()
        storage = self.root / "storage"
        with patch.object(ModManager, "_fetch_thumbnail", return_value=None):
            prepared = ModManager.prepare_install(
                str(archive), ModType.TEXTURE_PACK, str(storage), game_id="SLUS-20062",
            )
        self.assertEqual(archive.read_bytes(), before)
        self.assertTrue((Path(prepared.path) / "SLUS-20062" / "replacements" / "texture.png").exists())


if __name__ == "__main__":
    unittest.main()

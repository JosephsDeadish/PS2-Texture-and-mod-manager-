"""Safety checks for importing and normalizing texture-pack folders."""

import os
import shutil
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.core.mod_manager import (
    ModManager,
    _TextureNormalizationUncertainError,
    _canonical_import_root, _copy_import_file,
)
from src.models.mod import ModType


class TextureImportSafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path.cwd() / ".test-texture-import-safety" / uuid.uuid4().hex
        self.root.mkdir(parents=True)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        try:
            self.root.parent.rmdir()
        except OSError:
            pass

    def _normalize(self, folder, serial="SLUS-20062"):
        ModManager._normalize_texture_structure(folder, serial)

    def test_deep_replacement_wrapper_keeps_supplementary_files(self):
        folder = self.root / "staging"
        replacement = folder / "release" / "textures" / "replacement"
        replacement.mkdir(parents=True)
        (replacement / "hash.png").write_bytes(b"texture")
        (replacement.parent / "README.txt").write_text("pack notes")

        self._normalize(folder)

        self.assertEqual(
            (folder / "SLUS-20062" / "replacements" / "hash.png").read_bytes(),
            b"texture",
        )
        self.assertEqual(
            (replacement.parent / "README.txt").read_text(),
            "pack notes",
        )

    def test_flat_pack_moves_payload_but_keeps_readme(self):
        folder = self.root / "flat"
        folder.mkdir()
        (folder / "hash.png").write_bytes(b"texture")
        (folder / "README.md").write_text("documentation")

        self._normalize(folder)

        self.assertTrue((folder / "SLUS-20062" / "replacements" / "hash.png").is_file())
        self.assertEqual((folder / "README.md").read_text(), "documentation")

    def test_existing_multi_serial_layout_is_preserved(self):
        folder = self.root / "existing"
        first = folder / "SLUS-20062" / "replacements"
        second = folder / "SLES-50000" / "replacements"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        (first / "one.png").write_bytes(b"one")
        (second / "two.png").write_bytes(b"two")

        self._normalize(folder)

        self.assertTrue((first / "one.png").is_file())
        self.assertTrue((second / "two.png").is_file())

    def test_nested_explicit_serial_layouts_are_promoted_and_docs_preserved(self):
        folder = self.root / "nested-layouts"
        wrapper = folder / "wrapper"
        (wrapper / "SLUS-20062" / "replacements").mkdir(parents=True)
        (wrapper / "SLES-50000" / "replacement").mkdir(parents=True)
        (wrapper / "SLUS-20062" / "replacements" / "one.png").write_bytes(b"one")
        (wrapper / "SLES-50000" / "replacement" / "two.png").write_bytes(b"two")
        (wrapper / "README.txt").write_text("pack notes")

        self._normalize(folder)

        self.assertEqual(
            (folder / "SLUS-20062" / "replacements" / "one.png").read_bytes(),
            b"one",
        )
        self.assertEqual(
            (folder / "SLES-50000" / "replacements" / "two.png").read_bytes(),
            b"two",
        )
        self.assertEqual((wrapper / "README.txt").read_text(), "pack notes")
        self.assertFalse((wrapper / "SLUS-20062").exists())
        self.assertFalse((wrapper / "SLES-50000").exists())

    def test_duplicate_nested_serials_fail_without_mutating_pack(self):
        folder = self.root / "duplicate-serials"
        for wrapper_name in ("one", "two"):
            path = folder / wrapper_name / "SLUS-20062" / "replacements"
            path.mkdir(parents=True)
            (path / f"{wrapper_name}.png").write_bytes(wrapper_name.encode())
        before = {
            path.relative_to(folder): path.read_bytes()
            for path in folder.rglob("*") if path.is_file()
        }

        with self.assertRaisesRegex(ValueError, "duplicate explicit serial"):
            self._normalize(folder)

        self.assertEqual(
            {
                path.relative_to(folder): path.read_bytes()
                for path in folder.rglob("*") if path.is_file()
            },
            before,
        )

    def test_explicit_serial_must_match_selected_game_before_any_move(self):
        source = self.root / "wrong-game"
        replacement = source / "wrapper" / "SLES-50000" / "replacement"
        replacement.mkdir(parents=True)
        (replacement / "texture.png").write_bytes(b"texture")
        storage = self.root / "wrong-game-storage"

        with self.assertRaisesRegex(ValueError, "do not include selected game serial"):
            ModManager.prepare_install(
                str(source), ModType.TEXTURE_PACK, str(storage), game_id="SLUS-20062"
            )

        self.assertEqual((replacement / "texture.png").read_bytes(), b"texture")
        self.assertEqual(list(storage.iterdir()), [])

    def test_direct_serial_singular_replacement_is_normalized(self):
        folder = self.root / "direct-serial"
        replacement = folder / "SLUS-20062" / "replacement"
        replacement.mkdir(parents=True)
        (replacement / "texture.png").write_bytes(b"texture")

        self._normalize(folder)

        self.assertEqual(
            (folder / "SLUS-20062" / "replacements" / "texture.png").read_bytes(),
            b"texture",
        )
        self.assertFalse(replacement.exists())

    def test_game_id_must_be_a_full_serial(self):
        folder = self.root / "invalid-game-id"
        (folder / "replacement").mkdir(parents=True)
        (folder / "replacement" / "texture.png").write_bytes(b"texture")
        before = (folder / "replacement" / "texture.png").read_bytes()

        for invalid in ("CRC SLUS-20062", "SLUS-20062-extra", "00000000"):
            with self.subTest(game_id=invalid):
                with self.assertRaisesRegex(ValueError, "[Ii]nvalid game serial"):
                    self._normalize(folder, invalid)
        self.assertEqual((folder / "replacement" / "texture.png").read_bytes(), before)

    def test_multiple_replacement_folders_fail_before_any_move(self):
        folder = self.root / "ambiguous-replacements"
        for name in ("replacement", "replacements"):
            (folder / "wrapper" / name).mkdir(parents=True, exist_ok=True)
            (folder / "wrapper" / name / f"{name}.png").write_bytes(name.encode())
        before = {path.relative_to(folder): path.read_bytes()
                  for path in folder.rglob("*") if path.is_file()}

        with self.assertRaisesRegex(ValueError, "multiple replacement folders"):
            self._normalize(folder)

        self.assertEqual(
            {path.relative_to(folder): path.read_bytes()
             for path in folder.rglob("*") if path.is_file()},
            before,
        )

    def test_case_insensitive_destination_collisions_fail_closed(self):
        folder = self.root / "case-collision"
        replacement = folder / "replacement"
        replacement.mkdir(parents=True)
        (replacement / "HASH.png").write_bytes(b"one")
        (replacement / "hash.PNG").write_bytes(b"two")

        if len(list(replacement.iterdir())) < 2:
            self.skipTest("filesystem does not permit case-distinct names")
        with self.assertRaisesRegex(ValueError, "[Cc]ase-insensitive"):
            self._normalize(folder)

        self.assertEqual(len(list(replacement.iterdir())), 2)

    def test_move_failure_rolls_back_all_moves(self):
        folder = self.root / "move-failure"
        replacement = folder / "replacement"
        replacement.mkdir(parents=True)
        (replacement / "a.png").write_bytes(b"a")
        (replacement / "b.png").write_bytes(b"b")
        original_move = _copy_import_file
        calls = 0

        def fail_second_move(source, destination, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise OSError("simulated move failure")
            return original_move(source, destination, *args, **kwargs)

        with patch("src.core.mod_manager._copy_import_file", side_effect=fail_second_move):
            with self.assertRaisesRegex(OSError, "simulated move failure"):
                self._normalize(folder)

        self.assertEqual((replacement / "a.png").read_bytes(), b"a")
        self.assertEqual((replacement / "b.png").read_bytes(), b"b")
        self.assertFalse((folder / "SLUS-20062").exists())

    def test_keyboard_interrupt_rolls_back_before_propagating(self):
        folder = self.root / "interrupted"
        replacement = folder / "replacement"
        replacement.mkdir(parents=True)
        (replacement / "a.png").write_bytes(b"a")
        (replacement / "b.png").write_bytes(b"b")
        original_move = _copy_import_file
        calls = 0

        def interrupt_second_move(source, destination, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise KeyboardInterrupt("simulated interrupt")
            return original_move(source, destination, *args, **kwargs)

        with patch("src.core.mod_manager._copy_import_file", side_effect=interrupt_second_move):
            with self.assertRaises(KeyboardInterrupt):
                self._normalize(folder)

        self.assertEqual((replacement / "a.png").read_bytes(), b"a")
        self.assertEqual((replacement / "b.png").read_bytes(), b"b")
        self.assertFalse((folder / "SLUS-20062").exists())

    def test_rollback_preserves_externally_edited_published_texture(self):
        for replacement in (False, True):
            with self.subTest(replacement=replacement):
                folder = self.root / str(replacement)
                sources = folder / "replacement"
                sources.mkdir(parents=True)
                (sources / "a.png").write_bytes(b"a")
                (sources / "b.png").write_bytes(b"b")
                published = folder / "SLUS-20062" / "replacements" / "a.png"
                original_copy = _copy_import_file

                def fail_second_publication(source, destination, *args, **kwargs):
                    if destination.name == "b.png" and destination.parent.name == "replacements" and ".texture-normalize-" not in str(destination):
                        if replacement:
                            published.unlink()
                        published.write_bytes(b"externally edited texture")
                        raise OSError("second publication failed")
                    return original_copy(source, destination, *args, **kwargs)

                with patch("src.core.mod_manager._copy_import_file", side_effect=fail_second_publication):
                    with self.assertRaises(_TextureNormalizationUncertainError):
                        self._normalize(folder)

                self.assertEqual(published.read_bytes(), b"externally edited texture")
                self.assertEqual((sources / "a.png").read_bytes(), b"a")
                self.assertEqual((sources / "b.png").read_bytes(), b"b")
                snapshots = list(folder.glob(".texture-normalize-*"))
                self.assertEqual(len(snapshots), 1)
                self.assertEqual(
                    (snapshots[0] / "SLUS-20062" / "replacements" / "a.png").read_bytes(),
                    b"a",
                )

    def test_failed_import_retains_external_edits_without_registering_mod(self):
        source = self.root / "source-external-edit"
        source.mkdir()
        (source / "a.png").write_bytes(b"a")
        (source / "b.png").write_bytes(b"b")
        storage = self.root / "storage-external-edit"
        original_copy = _copy_import_file
        published_files = []

        def fail_second_publication(source_path, destination, *args, **kwargs):
            if destination.name == "b.png" and destination.parent.name == "replacements" and ".texture-normalize-" not in str(destination):
                published = destination.with_name("a.png")
                published.write_bytes(b"keep external edit")
                published_files.append(published)
                raise PermissionError("second publication denied")
            return original_copy(source_path, destination, *args, **kwargs)

        class Database:
            def add(self, mod):
                raise AssertionError("An incomplete import must not be registered")

        with patch("src.core.mod_manager._copy_import_file", side_effect=fail_second_publication):
            with self.assertRaises(_TextureNormalizationUncertainError):
                ModManager(Database()).install_from_folder(
                    str(source), ModType.TEXTURE_PACK, str(storage), game_id="SLUS-20062",
                )

        self.assertEqual(len(published_files), 1)
        self.assertEqual(published_files[0].read_bytes(), b"keep external edit")
        self.assertEqual((source / "a.png").read_bytes(), b"a")
        self.assertEqual((source / "b.png").read_bytes(), b"b")

    def test_rollback_checks_bytes_even_if_published_metadata_appears_unchanged(self):
        folder = self.root / "unchanged-metadata"
        sources = folder / "replacement"
        sources.mkdir(parents=True)
        (sources / "a.png").write_bytes(b"a")
        (sources / "b.png").write_bytes(b"b")
        published = folder / "SLUS-20062" / "replacements" / "a.png"
        original_copy, original_lstat = _copy_import_file, Path.lstat
        published_stat = None

        def fixed_lstat(path, *args, **kwargs):
            if path == published and published_stat is not None:
                return published_stat
            return original_lstat(path, *args, **kwargs)

        def fail_second_publication(source, destination, *args, **kwargs):
            nonlocal published_stat
            if destination.name == "b.png" and destination.parent.name == "replacements" and ".texture-normalize-" not in str(destination):
                published_stat = published.lstat()
                published.write_bytes(b"z")
                raise OSError("second publication failed")
            return original_copy(source, destination, *args, **kwargs)

        with patch("src.core.mod_manager._copy_import_file", side_effect=fail_second_publication), patch.object(
            Path, "lstat", fixed_lstat,
        ):
            with self.assertRaisesRegex(_TextureNormalizationUncertainError, "Recovery copies retained"):
                self._normalize(folder)

        self.assertEqual(published.read_bytes(), b"z")
        self.assertEqual((sources / "a.png").read_bytes(), b"a")

    def test_large_move_plan_indexes_existing_directories_once(self):
        folder = self.root / "large-plan"
        sources = folder / "replacement"
        sources.mkdir(parents=True)
        for index in range(300):
            source = sources / f"texture-{index:04}.png"
            source.write_bytes(b"texture")

        original_scandir = os.scandir
        root_scans = 0

        def count_root_scans(path, *args, **kwargs):
            nonlocal root_scans
            if not isinstance(path, int) and Path(path) == folder:
                root_scans += 1
            return original_scandir(path, *args, **kwargs)

        with patch("src.core.mod_manager.os.scandir", side_effect=count_root_scans):
            self._normalize(folder)

        self.assertEqual(root_scans, 1)
        self.assertEqual(
            len(list((folder / "SLUS-20062" / "replacements").iterdir())),
            300,
        )

    def test_import_rejects_symlink_and_special_files(self):
        storage = self.root / "storage"
        source = self.root / "source"
        source.mkdir()
        external = self.root / "outside.png"
        external.write_bytes(b"external")
        try:
            (source / "linked.png").symlink_to(external)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are unavailable")

        with self.assertRaisesRegex(ValueError, "link or reparse"):
            ModManager.prepare_install(str(source), ModType.TEXTURE_PACK, str(storage))
        self.assertEqual(external.read_bytes(), b"external")
        self.assertFalse(storage.exists())

        (source / "linked.png").unlink()
        if hasattr(os, "mkfifo"):
            os.mkfifo(source / "pipe")
            with self.assertRaisesRegex(ValueError, "special file"):
                ModManager.prepare_install(str(source), ModType.TEXTURE_PACK, str(storage))
            self.assertFalse(storage.exists())

    def test_import_rejects_windows_reserved_and_ads_names(self):
        source = self.root / "windows-unsafe"
        source.mkdir()
        storage = self.root / "windows-unsafe-storage"

        for unsafe_name in ("NUL.dds", "texture.png:payload"):
            with self.subTest(name=unsafe_name):
                try:
                    (source / unsafe_name).write_bytes(b"texture")
                except OSError:
                    continue
                if unsafe_name not in {path.name for path in source.iterdir()}:
                    (source / unsafe_name).unlink(missing_ok=True)
                    continue
                with self.assertRaisesRegex(ValueError, "Unsafe import"):
                    ModManager.prepare_install(str(source), ModType.TEXTURE_PACK, str(storage))
                self.assertFalse(storage.exists())
                (source / unsafe_name).unlink()

    def test_recursive_destination_copy_is_rejected(self):
        source = self.root / "source-recursive"
        source.mkdir()
        (source / "texture.png").write_bytes(b"original")
        storage = source / "managed"

        with self.assertRaisesRegex(ValueError, "overlaps the source"):
            ModManager.prepare_install(str(source), ModType.TEXTURE_PACK, str(storage))

        self.assertEqual((source / "texture.png").read_bytes(), b"original")
        self.assertFalse(storage.exists())

    def test_uncertain_normalization_failure_retains_unregistered_staging(self):
        source = self.root / "source-failure"
        replacements = source / "replacement"
        replacements.mkdir(parents=True)
        (replacements / "a.png").write_bytes(b"a")
        (replacements / "b.png").write_bytes(b"b")
        storage = self.root / "storage"

        class Database:
            def __init__(self):
                self.registered = []

            def add(self, mod):
                self.registered.append(mod)

        database = Database()
        manager = ModManager(database)
        original_unlink = Path.unlink

        def fail_remove_and_restore(path, *args, **kwargs):
            if path.name == "b.png" and path.parent.name == "replacement":
                raise KeyboardInterrupt("simulated interruption during source removal")
            return original_unlink(path, *args, **kwargs)

        original_copy = _copy_import_file

        def fail_restore(source_path, destination, *args, **kwargs):
            if destination.name == "a.png" and destination.parent.name == "replacement" and ".texture-normalize-" in str(source_path):
                raise OSError("simulated uncertain filesystem failure")
            return original_copy(source_path, destination, *args, **kwargs)

        with patch.object(Path, "unlink", fail_remove_and_restore), patch(
            "src.core.mod_manager._copy_import_file", side_effect=fail_restore
        ), patch.object(
            ModManager, "_fetch_thumbnail", return_value=""
        ):
            with self.assertRaises(_TextureNormalizationUncertainError):
                manager.install_from_folder(
                    str(source),
                    ModType.TEXTURE_PACK,
                    str(storage),
                    game_id="SLUS-20062",
                )

        self.assertEqual(database.registered, [])
        staging = list(storage.iterdir())
        self.assertEqual(len(staging), 1)
        self.assertTrue(any(staging[0].rglob("a.png")))
        self.assertTrue(any(staging[0].rglob("b.png")))

class RemoteTextureImportSafetyTests(unittest.TestCase):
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
        (replacement / "texture.png").write_bytes(b"texture")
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
                self.path = entry.path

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

        self._normalize(pack, "SLUS-20062")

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

        self._normalize(pack, "SLUS-20062")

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
        self._normalize(pack, "SLUS-20062")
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
        if len(list(pack.iterdir())) < 2:
            self.skipTest("filesystem does not permit case-distinct names")
        with self.assertRaisesRegex(ValueError, "Case-insensitive"):
            self._normalize(pack)
        self.assertTrue((pack / "Texture.png").exists())
        self.assertTrue((pack / "texture.PNG").exists())

    def test_windows_unsafe_name_is_rejected(self):
        pack = self.root / "pack"
        pack.mkdir()
        try:
            (pack / "bad:name.png").write_bytes(b"texture")
        except OSError:
            self.skipTest("filesystem does not permit Windows-unsafe names")
        if "bad:name.png" not in {path.name for path in pack.iterdir()}:
            self.skipTest("filesystem does not expose Windows-unsafe names")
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

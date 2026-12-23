"""Safety checks for importing and normalizing texture-pack folders."""

import os
import shutil
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from src.core.mod_manager import (
    ModManager,
    _TextureNormalizationUncertainError,
    _apply_texture_move_plan,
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
                with self.assertRaisesRegex(ValueError, "invalid game serial"):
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
        with self.assertRaisesRegex(ValueError, "case-insensitive"):
            self._normalize(folder)

        self.assertEqual(len(list(replacement.iterdir())), 2)

    def test_move_failure_rolls_back_all_moves(self):
        folder = self.root / "move-failure"
        replacement = folder / "replacement"
        replacement.mkdir(parents=True)
        (replacement / "a.png").write_bytes(b"a")
        (replacement / "b.png").write_bytes(b"b")
        original_move = shutil.move
        calls = 0

        def fail_second_move(source, destination, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated move failure")
            return original_move(source, destination, *args, **kwargs)

        with patch("src.core.mod_manager.shutil.move", side_effect=fail_second_move):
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
        original_move = shutil.move
        calls = 0

        def interrupt_second_move(source, destination, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise KeyboardInterrupt("simulated interrupt")
            return original_move(source, destination, *args, **kwargs)

        with patch("src.core.mod_manager.shutil.move", side_effect=interrupt_second_move):
            with self.assertRaises(KeyboardInterrupt):
                self._normalize(folder)

        self.assertEqual((replacement / "a.png").read_bytes(), b"a")
        self.assertEqual((replacement / "b.png").read_bytes(), b"b")
        self.assertFalse((folder / "SLUS-20062").exists())

    def test_large_move_plan_indexes_existing_directories_once(self):
        folder = self.root / "large-plan"
        sources = folder / "replacement"
        sources.mkdir(parents=True)
        moves = []
        for index in range(300):
            source = sources / f"texture-{index:04}.png"
            source.write_bytes(b"texture")
            moves.append((source, folder / "SLUS-20062" / "replacements" / source.name))

        original_iterdir = Path.iterdir
        root_scans = 0

        def count_root_scans(path):
            nonlocal root_scans
            if path == folder:
                root_scans += 1
            return original_iterdir(path)

        with patch.object(Path, "iterdir", count_root_scans):
            _apply_texture_move_plan(folder, moves)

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

        with self.assertRaisesRegex(ValueError, "symlink"):
            ModManager.prepare_install(str(source), ModType.TEXTURE_PACK, str(storage))
        self.assertEqual(external.read_bytes(), b"external")
        self.assertFalse(storage.exists())

        (source / "linked.png").unlink()
        if hasattr(os, "mkfifo"):
            os.mkfifo(source / "pipe")
            with self.assertRaisesRegex(ValueError, "special files"):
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
                with self.assertRaisesRegex(ValueError, "unsafe Windows path name"):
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
        original_move = shutil.move
        calls = 0

        def fail_move_and_rollback(source_path, destination, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise KeyboardInterrupt("simulated interrupt during move")
            if calls == 3:
                raise OSError("simulated uncertain filesystem failure")
            return original_move(source_path, destination, *args, **kwargs)

        with patch("src.core.mod_manager.shutil.move", side_effect=fail_move_and_rollback), patch.object(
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


if __name__ == "__main__":
    unittest.main()

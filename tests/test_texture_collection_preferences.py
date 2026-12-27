"""Metadata collections are snapshots of explicit per-path preferences."""

import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from src.core import mod_manager
from src.core.mod_manager import ModDatabase, ModManager
from src.core.mod_profile import ModProfileManager
from src.models.mod import AppConfig, ModInfo, ModType


class TextureCollectionPreferencesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir()
        self.target = self.root / "target"
        self.target.mkdir()
        self.profiles_path = self.data / "profiles.json"
        for name, value in (
            ("MODS_DB_FILE", self.data / "mods.json"),
            ("PROFILES_FILE", self.profiles_path),
        ):
            patcher = patch(f"src.core.config_manager.{name}", value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("src.core.config_manager.get_data_dir", return_value=self.data)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("src.core.config_manager.ensure_dirs")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = ModDatabase()
        self.sources = {}
        for index, name in enumerate(("a", "b", "c")):
            source = self.root / name
            source.mkdir()
            self.sources[name] = source
            self.db.add(ModInfo(
                name, name, ModType.TEXTURE_PACK, str(source),
                enabled=True, priority=index,
            ))
        self.manager = ModManager(self.db)
        self.config = AppConfig(textures_path=str(self.target))

    def add_textures(self, paths, providers=("a", "b", "c")):
        for name in providers:
            for path in paths:
                file = self.sources[name] / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(name.encode())

    def test_large_explicit_collection_and_overlapping_precedence(self):
        paths = [f"SLUS-20062/replacements/tex-{i:04}.png" for i in range(3001)]
        self.add_textures(paths)
        lod = "SLUS-20062/replacements/tex-0001-lod1.png"
        other_game = "SLUS-99999/replacements/tex-0001.png"
        uncontested = "SLUS-20062/replacements/uncontested.png"
        self.add_textures([lod, other_game])
        self.add_textures([uncontested], providers=("b",))
        original_copy = mod_manager._atomic_copy_file
        writes = Counter()

        def record_copy(source, destination, **kwargs):
            writes[Path(destination).relative_to(self.target).as_posix()] += 1
            return original_copy(source, destination, **kwargs)

        with patch("src.core.mod_manager._atomic_copy_file", side_effect=record_copy):
            self.manager.set_texture_winners({
                paths[0]: "b", lod: "c", other_game: "c", uncontested: "b",
            }, self.config)
            self.assertEqual(writes, Counter({
                paths[0]: 1, lod: 1, other_game: 1, uncontested: 1,
            }))
            self.db.set_texture_winners({paths[0]: "b"})
            writes.clear()
            result = self.manager.set_texture_collection_winner(paths, "a", self.config)
        self.assertEqual(result, (1, []))
        self.assertEqual(writes, Counter({path: 1 for path in paths[1:]}))
        winners = self.manager.get_texture_winners()
        self.assertEqual(winners[paths[0]], "b")
        self.assertTrue(all(winners[path] == "a" for path in paths[1:]))
        self.assertTrue(all(path not in winners for path in (lod, other_game, uncontested)))
        self.assertEqual((self.target / paths[0]).read_bytes(), b"b")
        self.assertTrue(all((self.target / path).read_bytes() == b"a" for path in paths[1:]))
        for path, expected in ((lod, b"c"), (other_game, b"c"), (uncontested, b"b")):
            self.assertEqual((self.target / path).read_bytes(), expected)

        self.manager.set_texture_collection_winner(
            paths[:3], "c", self.config, preserve_exceptions=False,
        )
        winners = self.manager.get_texture_winners()
        self.assertEqual([winners[path] for path in paths[:4]], ["c", "c", "c", "a"])
        self.assertEqual([(self.target / path).read_bytes() for path in paths[:4]],
                         [b"c", b"c", b"c", b"a"])

        snapshot = dict(winners)
        self.manager.set_texture_winner(paths[4], "b", self.config)
        self.db.get("a").enabled = False
        self.assertEqual(self.manager.apply_texture_winner_snapshot(snapshot, self.config), (1, []))
        self.assertEqual(self.manager.get_texture_winner(paths[4]), "a")
        self.assertEqual((self.target / paths[4]).read_bytes(), b"c")
        for name in ("a", "b", "c"):
            self.assertTrue(all((self.sources[name] / path).read_bytes() == name.encode()
                                for path in paths + [lod, other_game]))
        self.assertEqual((self.sources["b"] / uncontested).read_bytes(), b"b")

    def test_invalid_batch_is_atomic_and_exceptions_need_not_be_provided(self):
        self.add_textures(["one.png", "exception.png"], providers=("b",))
        self.add_textures(["one.png"], providers=("a",))
        self.db.set_texture_winners({"exception.png": "b"})
        with patch.object(self.manager, "_reconcile_deployment", return_value=(0, [])) as reconcile:
            self.manager.set_texture_collection_winner(
                ["one.png", "exception.png"], "a", self.config,
            )
            self.assertEqual(self.manager.get_texture_winners(), {
                "one.png": "a", "exception.png": "b",
            })
            reconcile.reset_mock()
            before = self.manager.get_texture_winners()
            for paths, provider, options in (
                ([], "a", {}),
                (["one.png"] * 100_001, "a", {}),
                (["one.png", "../bad.png"], "a", {}),
                (["one.png", "C:/bad.png"], "a", {}),
                (["one.png", "dir/CON.png"], "a", {}),
                (["one.png", "missing.png"], "a", {}),
                (["exception.png"], "missing", {}),
                (["exception.png"], "a", {"preserve_exceptions": False}),
                ("one.png", "a", {}),
                ((path for path in ["one.png"]), "a", {}),
                (["one.png"], [], {}),
                (["one.png"], "a", {"preserve_exceptions": "yes"}),
            ):
                with self.subTest(paths=paths, provider=provider):
                    with self.assertRaises(ValueError):
                        self.manager.set_texture_collection_winner(
                            paths, provider, self.config, **options,
                        )
                    self.assertEqual(self.manager.get_texture_winners(), before)
            reconcile.assert_not_called()

    def test_unavailable_providers_and_empty_effective_collection(self):
        self.add_textures(["one.png"])
        self.db.set_texture_winners({"one.png": "b"})
        with patch.object(self.manager, "_reconcile_deployment") as reconcile:
            self.assertEqual(
                self.manager.set_texture_collection_winner(["one.png"], "a", self.config),
                (0, []),
            )
            for attribute, value in (("enabled", False), ("discovered", True)):
                mod = self.db.get("a")
                original = getattr(mod, attribute)
                setattr(mod, attribute, value)
                try:
                    with self.assertRaises(ValueError):
                        self.manager.set_texture_collection_winner(["one.png"], "a", self.config)
                finally:
                    setattr(mod, attribute, original)
            reconcile.assert_not_called()
        self.assertEqual(self.manager.get_texture_winners(), {"one.png": "b"})

    def test_unmanaged_output_is_not_overwritten(self):
        self.add_textures(["one.png"])
        (self.target / "one.png").write_bytes(b"external")
        count, warnings = self.manager.set_texture_collection_winner(
            ["one.png"], "a", self.config,
        )
        self.assertEqual(count, 0)
        self.assertTrue(warnings)
        self.assertEqual((self.target / "one.png").read_bytes(), b"external")
        self.assertEqual(self.manager.get_texture_winner("one.png"), "a")

    def test_profile_snapshots_and_targeted_deployment(self):
        paths = ["one.png", "two.png", "unrelated.png"]
        self.add_textures(paths)
        profiles = ModProfileManager(str(self.profiles_path))
        profiles.create_profile("First", enabled_mods=["a", "b", "c"])
        profiles.create_profile("Second", enabled_mods=["a", "b", "c"])
        profiles.set_active("First")
        profiles.save()
        self.manager.deploy(ModType.TEXTURE_PACK, str(self.target))
        self.manager.set_texture_winner("two.png", "b", self.config)
        count, warnings = self.manager.set_texture_collection_winner(
            ["one.png", "two.png"], "a", self.config,
        )
        self.assertEqual((count, warnings), (1, []))
        self.assertEqual([(self.target / path).read_bytes() for path in paths], [b"a", b"b", b"c"])
        first = ModProfileManager(str(self.profiles_path)).get_profile("First").texture_winners
        self.assertEqual(first, {"one.png": "a", "two.png": "b"})
        self.manager.apply_texture_winner_snapshot({}, self.config)
        profiles = ModProfileManager(str(self.profiles_path))
        profiles.set_active("Second")
        profiles.save()
        self.manager.set_texture_collection_winner(["one.png", "two.png"], "c", self.config)
        profiles = ModProfileManager(str(self.profiles_path))
        self.assertEqual(profiles.get_profile("First").texture_winners, first)
        self.assertEqual(profiles.get_profile("Second").texture_winners, {
            "one.png": "c", "two.png": "c",
        })
        self.manager.apply_texture_winner_snapshot(first, self.config)
        self.assertEqual([(self.target / path).read_bytes() for path in paths], [b"a", b"b", b"c"])

    def test_profile_failure_and_deployment_failure_preserve_state(self):
        self.add_textures(["one.png"])
        profiles = ModProfileManager(str(self.profiles_path))
        profiles.create_profile("Active", enabled_mods=["a", "b", "c"])
        profiles.set_active("Active")
        profiles.save()
        self.manager.deploy(ModType.TEXTURE_PACK, str(self.target))
        with patch("src.core.mod_profile.ModProfileManager.save", side_effect=OSError("save failed")):
            with self.assertRaises(RuntimeError):
                self.manager.set_texture_collection_winner(["one.png"], "a", self.config)
        self.assertEqual(self.manager.get_texture_winners(), {})
        self.assertEqual((self.target / "one.png").read_bytes(), b"c")
        with patch.object(self.manager, "_reconcile_deployment", side_effect=OSError("deploy failed")):
            with self.assertRaises(RuntimeError):
                self.manager.set_texture_collection_winner(["one.png"], "a", self.config)
        self.assertEqual(self.manager.get_texture_winners(), {})
        self.assertIsNone(ModProfileManager(str(self.profiles_path)).get_profile("Active").texture_winners)
        self.assertEqual((self.target / "one.png").read_bytes(), b"c")

    def test_partial_deployment_failure_rolls_back_and_can_retry(self):
        paths = ["one.png", "two.png"]
        self.add_textures(paths)
        self.manager.deploy(ModType.TEXTURE_PACK, str(self.target))
        original_copy = mod_manager._atomic_copy_file
        calls = []

        def fail_second(source, destination, **kwargs):
            calls.append(destination)
            if len(calls) == 2:
                raise OSError("injected failure")
            return original_copy(source, destination, **kwargs)

        with patch("src.core.mod_manager._atomic_copy_file", side_effect=fail_second):
            with self.assertRaises(RuntimeError):
                self.manager.set_texture_collection_winner(paths, "a", self.config)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.manager.get_texture_winners(), {})
        self.assertEqual([(self.target / path).read_bytes() for path in paths], [b"c", b"c"])
        _count, warnings = self.manager.set_texture_collection_winner(paths, "a", self.config)
        self.assertEqual(warnings, [])
        self.assertEqual([(self.target / path).read_bytes() for path in paths], [b"a", b"a"])


if __name__ == "__main__":
    unittest.main()

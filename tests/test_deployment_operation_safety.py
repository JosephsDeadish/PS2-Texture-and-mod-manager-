import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.core.mod_manager import ModDatabase, ModManager, _atomic_json_write
from src.models.mod import AppConfig, ModInfo, ModType


class ModDatabaseDurabilityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / "mods.json"
        self.patcher = patch("src.core.mod_manager._cfg.MODS_DB_FILE", self.path)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.ensure = patch("src.core.mod_manager._cfg.ensure_dirs")
        self.ensure.start()
        self.addCleanup(self.ensure.stop)
        self.database = ModDatabase()
        self.mod = ModInfo("pack", "Pack", ModType.TEXTURE_PACK, str(self.root / "source"))
        self.mod.deployed_files = {
            str(self.root / "live" / "texture.dds"): {"stat": [1, 2, 3, 4, 5], "sources": []},
        }
        self.database.add(self.mod)
        self.original = self.path.read_bytes()

    def test_database_is_synced_before_publication_and_roundtrips_ownership(self):
        events = []
        sync = os.fsync
        replace = os.replace

        def synchronize(fd):
            events.append("sync")
            sync(fd)

        def publish(source, destination):
            events.append("replace")
            self.assertEqual(self.path.read_bytes(), self.original)
            self.assertEqual(json.loads(Path(source).read_text(encoding="utf-8"))["pack"]["name"], "Updated")
            replace(source, destination)

        self.mod.name = "Updated"
        with patch("src.core.mod_manager.os.fsync", side_effect=synchronize), patch(
            "src.core.mod_manager.os.replace", side_effect=publish
        ):
            self.database.save()
        self.assertEqual(events[:2], ["sync", "replace"])
        self.assertEqual(
            events,
            ["sync", "replace"] if os.name == "nt"
            else ["sync", "replace", "sync"],
        )
        loaded = ModDatabase().get("pack")
        self.assertEqual(loaded.name, "Updated")
        self.assertEqual(loaded.deployed_files, self.mod.deployed_files)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_sync_failure_preserves_database_and_rolls_back_add_then_allows_retry(self):
        incoming = ModInfo("new", "New", ModType.PNACH, str(self.root / "new.pnach"))
        with patch("src.core.mod_manager.os.fsync", side_effect=OSError("disk full")), patch(
            "src.core.mod_manager.os.replace"
        ) as replace:
            with self.assertRaisesRegex(OSError, "disk full"):
                self.database.add(incoming)
        replace.assert_not_called()
        self.assertIsNone(self.database.get("new"))
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(list(self.root.iterdir()), [self.path])
        self.database.add(incoming)
        self.assertEqual(ModDatabase().get("new").name, "New")

    def test_sync_interruption_preserves_database_and_removes_staging(self):
        with patch("src.core.mod_manager.os.fsync", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                _atomic_json_write(self.path, {"replacement": True})
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(list(self.root.iterdir()), [self.path])


class DeploymentOperationSafetyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        source = self.root / "source"
        source.mkdir()
        (source / "texture.dds").write_bytes(b"texture")
        self.mod = ModInfo("pack", "Pack", ModType.TEXTURE_PACK, str(source))
        self.db = MagicMock()
        self.db.all.side_effect = lambda: [self.mod]
        self.db.by_type.side_effect = lambda kind: [self.mod] if kind == self.mod.mod_type else []
        self.db.get.side_effect = lambda mid: self.mod if mid == self.mod.id else None
        self.manager = ModManager(self.db)
        self.target = self.root / "textures"
        self.config = AppConfig(textures_path=str(self.target))

    def test_overlapping_operations_reject_before_changing_flags_or_priorities(self):
        entered = threading.Event()
        release = threading.Event()
        errors = []
        from src.core.mod_manager import _atomic_copy_file

        def delayed_copy(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise TimeoutError("Test did not release deployment")
            return _atomic_copy_file(*args, **kwargs)

        def deploy():
            try:
                self.manager.deploy(ModType.TEXTURE_PACK, str(self.target))
            except BaseException as exc:
                errors.append(exc)

        with patch("src.core.mod_manager._atomic_copy_file", side_effect=delayed_copy):
            worker = threading.Thread(target=deploy)
            worker.start()
            try:
                self.assertTrue(entered.wait(10))
                for manager in (self.manager, ModManager(self.db)):
                    for action in (
                        lambda: manager.set_enabled_many({self.mod.id: False}, self.config),
                        lambda: manager.set_priority(self.mod.id, 100, self.config),
                        lambda: manager.remove_mod(self.mod.id, config=self.config),
                        lambda: manager.deploy(ModType.TEXTURE_PACK, str(self.target)),
                        lambda: manager.undeploy_mod(self.mod.id, self.config),
                        lambda: manager.deploy_mod(self.mod.id, self.config),
                    ):
                        with self.assertRaisesRegex(RuntimeError, "Another deployment"):
                            action()
                        self.assertTrue(self.mod.enabled)
                        self.assertEqual(self.mod.priority, 0)
                self.db.save.assert_not_called()
            finally:
                release.set()
                worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual((self.target / "texture.dds").read_bytes(), b"texture")
        self.assertEqual(self.manager.deploy(ModType.TEXTURE_PACK, str(self.target)), (0, []))

    def test_copy_failure_releases_operation_for_retry(self):
        with patch("src.core.mod_manager._atomic_copy_file", side_effect=PermissionError("read only")):
            with self.assertRaisesRegex(PermissionError, "read only"):
                self.manager.deploy(ModType.TEXTURE_PACK, str(self.target))
        self.assertEqual(self.manager._deployment_depth, 0)
        count, warnings = self.manager.deploy(ModType.TEXTURE_PACK, str(self.target))
        self.assertEqual((count, warnings), (1, []))

    def test_interruption_releases_operation_for_retry(self):
        with patch("src.core.mod_manager._atomic_copy_file", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.manager.deploy(ModType.TEXTURE_PACK, str(self.target))
        self.assertEqual(self.manager._deployment_depth, 0)
        self.assertEqual(self.manager.deploy(ModType.TEXTURE_PACK, str(self.target)), (1, []))

    def test_nested_reconciliation_remains_reentrant(self):
        self.assertEqual(
            self.manager.set_enabled_many({self.mod.id: True}, self.config),
            (1, []),
        )
        self.assertEqual(
            self.manager.set_enabled_many({self.mod.id: False}, self.config),
            (0, []),
        )
        self.assertFalse((self.target / "texture.dds").exists())

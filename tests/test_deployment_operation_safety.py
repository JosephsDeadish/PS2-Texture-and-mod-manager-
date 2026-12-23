import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.core.mod_manager import ModManager
from src.models.mod import AppConfig, ModInfo, ModType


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

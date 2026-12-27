"""Real-filesystem tests for durable deployment transaction recovery."""

import json
import multiprocessing
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core import mod_manager
from src.core.deployment_transaction import (
    DeploymentTransaction,
    _ACTIVE_TRANSACTION,
    _prune_completed_transactions,
    list_deployment_transactions,
    recover_deployment_transaction,
)
from src.core.mod_manager import ModDatabase, ModManager
from src.models.mod import AppConfig, ModInfo, ModType


class DeploymentTransactionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db_path = self.root / "mods.json"
        patcher = patch("src.core.mod_manager._cfg.MODS_DB_FILE", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        ensure = patch("src.core.mod_manager._cfg.ensure_dirs")
        ensure.start()
        self.addCleanup(ensure.stop)
        self.database = ModDatabase()
        self.manager = ModManager(self.database)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "one.dds").write_bytes(b"one")
        (self.source / "two.dds").write_bytes(b"two")
        self.mod = ModInfo("pack", "Pack", ModType.TEXTURE_PACK, str(self.source))
        self.database.add(self.mod)
        self.target = self.root / "textures"
        self.config = AppConfig(textures_path=str(self.target))

    def _transaction_summaries(self):
        return list_deployment_transactions(self.db_path)[0]

    def test_atomic_copy_flushes_and_publishes_staged_file(self):
        destination = self.target / "nested" / "copied.dds"
        destination.parent.mkdir(parents=True)

        mod_manager._atomic_copy_file(self.source / "one.dds", destination)

        self.assertEqual(destination.read_bytes(), b"one")
        self.assertEqual(
            [path for path in self.target.iterdir() if path.suffix == ".tmp"],
            [],
        )

    def test_mod_file_inventory_uses_posix_relative_paths(self):
        nested = self.source / "nested"
        nested.mkdir()
        (nested / "one.dds").write_bytes(b"one")

        self.assertEqual(
            ModManager._list_files(self.source),
            ["nested/one.dds", "one.dds", "two.dds"],
        )

    def test_mid_deployment_failure_rolls_back_prior_files_and_database(self):
        copy_file = mod_manager._atomic_copy_file
        calls = 0

        def fail_second(source, destination, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected second-file failure")
            return copy_file(source, destination, **kwargs)

        with patch("src.core.mod_manager._atomic_copy_file", side_effect=fail_second):
            with self.assertRaisesRegex(OSError, "second-file"):
                self.manager.deploy(ModType.TEXTURE_PACK, str(self.target))

        self.assertFalse((self.target / "one.dds").exists())
        self.assertFalse((self.target / "two.dds").exists())
        self.assertEqual(self.database.get("pack").deployed_files, {})
        journals = self._transaction_summaries()
        self.assertEqual(len(journals), 1)
        self.assertEqual(journals[0]["status"], "rolled_back")
        manifest = json.loads((Path(journals[0]["path"]) / "manifest.json").read_text())
        self.assertEqual(len(manifest["files"]), 1)

    def test_interrupted_write_restores_original_and_recovery_is_idempotent(self):
        destination = self.target / "one.dds"
        destination.parent.mkdir()
        destination.write_bytes(b"previous")
        transaction = DeploymentTransaction(
            self.manager, "simulated_interruption",
            (self.manager, ModType.TEXTURE_PACK, str(self.target)),
        )
        token = _ACTIVE_TRANSACTION.set(transaction)
        try:
            mod_manager._atomic_copy_file(self.source / "one.dds", destination)
        finally:
            _ACTIVE_TRANSACTION.reset(token)

        self.assertEqual(destination.read_bytes(), b"one")
        result = recover_deployment_transaction(str(transaction.directory))
        self.assertIn("rolled back", result.lower())
        self.assertEqual(destination.read_bytes(), b"previous")
        repeated = recover_deployment_transaction(str(transaction.directory))
        self.assertIn("already rolled_back", repeated)

    def test_process_termination_leaves_recoverable_journal(self):
        if "fork" not in multiprocessing.get_all_start_methods():
            self.skipTest("Process termination test requires fork support")

        def terminate_during_copy():
            real_copy = mod_manager._atomic_copy_file

            def copy_then_exit(source, destination, **kwargs):
                real_copy(source, destination, **kwargs)
                os._exit(73)

            mod_manager._atomic_copy_file = copy_then_exit
            ModManager(ModDatabase()).deploy(ModType.TEXTURE_PACK, str(self.target))

        worker = multiprocessing.get_context("fork").Process(target=terminate_during_copy)
        worker.start()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(worker.exitcode, 73)
        self.assertTrue((self.target / "one.dds").exists() or (self.target / "two.dds").exists())
        pending = [
            item for item in self._transaction_summaries()
            if item["status"] == "in_progress"
        ]
        self.assertEqual(len(pending), 1)
        recover_deployment_transaction(pending[0]["path"])
        self.assertFalse((self.target / "one.dds").exists())
        self.assertFalse((self.target / "two.dds").exists())

    def test_external_modification_is_preserved_and_journal_requires_review(self):
        destination = self.target / "one.dds"
        destination.parent.mkdir()
        transaction = DeploymentTransaction(
            self.manager, "external_edit",
            (self.manager, ModType.TEXTURE_PACK, str(self.target)),
        )
        token = _ACTIVE_TRANSACTION.set(transaction)
        try:
            mod_manager._atomic_copy_file(self.source / "one.dds", destination)
        finally:
            _ACTIVE_TRANSACTION.reset(token)
        destination.write_bytes(b"user edit")

        with self.assertRaisesRegex(RuntimeError, "External or unknown"):
            recover_deployment_transaction(str(transaction.directory))
        self.assertEqual(destination.read_bytes(), b"user edit")
        manifest = json.loads(transaction.manifest_path.read_text())
        self.assertEqual(manifest["status"], "recovery_required")

    def test_priority_failure_restores_persisted_and_in_memory_preferences(self):
        with patch.object(self.manager, "_reconcile_deployment", side_effect=OSError("deploy failed")):
            with self.assertRaisesRegex(OSError, "deploy failed"):
                self.manager.set_priorities_many({"pack": 42}, self.config)
        self.assertEqual(self.database.get("pack").priority, 0)
        reloaded = ModDatabase()
        self.assertEqual(reloaded.get("pack").priority, 0)
        self.assertTrue(any(
            item["status"] == "rolled_back" for item in self._transaction_summaries()
        ))

    def test_partial_mod_removal_restores_source_tree_and_library_record(self):
        remove_file = mod_manager._transactional_unlink
        calls = 0

        def fail_second(path):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected removal interruption")
            return remove_file(path)

        with patch("src.core.mod_manager._transactional_unlink", side_effect=fail_second):
            with self.assertRaisesRegex(OSError, "removal interruption"):
                self.manager.remove_mod("pack", delete_files=True)

        self.assertIsNotNone(self.database.get("pack"))
        self.assertEqual((self.source / "one.dds").read_bytes(), b"one")
        self.assertEqual((self.source / "two.dds").read_bytes(), b"two")
        self.assertTrue(any(
            item["status"] == "rolled_back" for item in self._transaction_summaries()
        ))

    def test_completed_deployment_is_recorded_and_not_rollback_eligible(self):
        self.assertEqual(
            self.manager.deploy(ModType.TEXTURE_PACK, str(self.target)),
            (1, []),
        )
        summaries = self._transaction_summaries()
        self.assertEqual(summaries[0]["status"], "completed")
        self.assertIn(
            str((self.target / "one.dds").resolve()),
            [str(Path(path).resolve()) for path in summaries[0]["files"]],
        )
        self.assertEqual(summaries[0]["recovery_copies"], 0)
        self.assertFalse(any(
            item.name.startswith(("file-", "metadata-"))
            for item in Path(summaries[0]["path"]).iterdir()
        ))
        self.assertIn("already completed", recover_deployment_transaction(summaries[0]["path"]))

    def test_completed_journal_retention_preserves_unfinished_recovery_records(self):
        root = self.root / "deployment-transactions"
        root.mkdir()
        for index in range(102):
            directory = root / f"transaction-{index:03d}"
            directory.mkdir()
            (directory / "manifest.json").write_text(json.dumps({
                "version": 1,
                "id": directory.name,
                "status": "completed",
                "files": {},
                "metadata": {},
                "allowed_roots": [],
            }))
        unfinished = root / "transaction-unfinished"
        unfinished.mkdir()
        (unfinished / "manifest.json").write_text(json.dumps({
            "version": 1,
            "id": unfinished.name,
            "status": "recovery_required",
            "files": {},
            "metadata": {},
            "allowed_roots": [],
        }))

        _prune_completed_transactions(root, keep=100)

        retained = list(root.iterdir())
        self.assertEqual(sum(
            json.loads((path / "manifest.json").read_text())["status"] == "completed"
            for path in retained
        ), 100)
        self.assertTrue(unfinished.exists())


if __name__ == "__main__":
    unittest.main()

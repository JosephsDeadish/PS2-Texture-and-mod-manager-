"""Regression tests for preserving configuration recovery copies."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core import config_manager
from src.models.mod import AppConfig


class ConfigRecoverySafetyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.config_file = self.root / "config.json"
        self.config_file.write_text("{invalid", encoding="utf-8")
        self.backup = self.root / "config.json.corrupt"
        self.backup.write_bytes(b"earlier recovery data")
        state = patch.multiple(
            config_manager,
            CONFIG_FILE=self.config_file,
            _CONFIG_LOAD_FAILED=False,
            _CONFIG_RECOVERY_BACKUP=None,
        )
        state.start()
        self.addCleanup(state.stop)
        dirs = patch.object(config_manager, "ensure_dirs")
        dirs.start()
        self.addCleanup(dirs.stop)
        with self.assertLogs("src.core.config_manager", level="WARNING"):
            config_manager.load_config()

    def test_unreadable_source_keeps_existing_recovery_and_retry_uses_next_name(self):
        original_open = Path.open

        def denied_source(path, *args, **kwargs):
            if path == self.config_file:
                raise PermissionError("config is inaccessible")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", denied_source):
            with self.assertRaisesRegex(PermissionError, "inaccessible"):
                config_manager.save_config(AppConfig(pcsx2_path="new"))
        self.assertEqual(self.backup.read_bytes(), b"earlier recovery data")
        self.assertEqual(self.config_file.read_text(encoding="utf-8"), "{invalid")

        with self.assertLogs("src.core.config_manager", level="WARNING"):
            config_manager.save_config(AppConfig(pcsx2_path="new"))
        self.assertEqual(self.backup.read_bytes(), b"earlier recovery data")
        self.assertEqual(
            (self.root / "config.json.corrupt.1").read_text(encoding="utf-8"),
            "{invalid",
        )

    def test_failed_copy_removes_only_new_incomplete_backup(self):
        def fail_copy(source, destination):
            destination.write(b"partial")
            raise FileExistsError("copy failed")

        with patch.object(config_manager.shutil, "copyfileobj", side_effect=fail_copy):
            with self.assertRaisesRegex(FileExistsError, "copy failed"):
                config_manager.save_config(AppConfig())
        self.assertEqual(self.backup.read_bytes(), b"earlier recovery data")
        self.assertEqual(self.config_file.read_text(encoding="utf-8"), "{invalid")
        self.assertFalse((self.root / "config.json.corrupt.1").exists())
        self.assertFalse((self.root / "config.json.corrupt.2").exists())


if __name__ == "__main__":
    unittest.main()

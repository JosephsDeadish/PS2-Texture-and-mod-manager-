"""Focused durability tests for load-order persistence."""

import errno
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core import load_order_manager


class TestLoadOrderDurability(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(dir=".")
        self.order_file = Path(self.tmpdir) / "load_order.json"

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _manager_with_existing_file(self):
        original = '{"version": 1, "orders": {"SLUS-00001": ["old-pack"]}}'
        self.order_file.write_text(original, encoding="utf-8")
        manager = load_order_manager.LoadOrderManager(str(self.order_file))
        manager.set_order("SLUS-00001", ["new-pack"])
        return manager, original

    def test_file_fsync_failure_preserves_original(self):
        manager, original = self._manager_with_existing_file()

        with patch(
            "src.core.load_order_manager.os.fsync",
            side_effect=OSError(errno.EIO, "file sync failed"),
        ):
            with self.assertRaisesRegex(OSError, "file sync failed"):
                manager.save()

        self.assertEqual(self.order_file.read_text(encoding="utf-8"), original)
        self.assertEqual(
            [path for path in self.order_file.parent.iterdir() if "loadorder_tmp" in path.name],
            [],
        )

    def test_replace_failure_preserves_original(self):
        manager, original = self._manager_with_existing_file()

        with patch(
            "src.core.load_order_manager.os.replace",
            side_effect=OSError(errno.EIO, "replace failed"),
        ):
            with self.assertRaisesRegex(OSError, "replace failed"):
                manager.save()

        self.assertEqual(self.order_file.read_text(encoding="utf-8"), original)

    @unittest.skipUnless(os.name == "posix", "directory fsync is POSIX-specific")
    def test_unsupported_directory_fsync_does_not_fail_save(self):
        manager = load_order_manager.LoadOrderManager(str(self.order_file))
        manager.set_order("SLUS-00001", ["pack"])
        real_fsync = os.fsync
        calls = 0

        def fsync_with_unsupported_directory(fd):
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_fsync(fd)
            raise OSError(errno.EINVAL, "directory fsync unsupported")

        with patch(
            "src.core.load_order_manager.os.fsync",
            side_effect=fsync_with_unsupported_directory,
        ):
            with self.assertLogs("src.core.load_order_manager", level="WARNING"):
                manager.save()

        self.assertEqual(calls, 2)
        self.assertEqual(
            load_order_manager.LoadOrderManager(str(self.order_file)).get_order(
                "SLUS-00001"
            ),
            ["pack"],
        )

    @unittest.skipUnless(os.name == "posix", "directory fsync is POSIX-specific")
    def test_directory_eio_reports_applied_but_unconfirmed_durable(self):
        manager, _ = self._manager_with_existing_file()
        real_fsync = os.fsync
        calls = 0

        def fsync_with_directory_error(fd):
            nonlocal calls
            calls += 1
            if calls == 1:
                return real_fsync(fd)
            raise OSError(errno.EIO, "directory sync failed")

        with patch(
            "src.core.load_order_manager.os.fsync",
            side_effect=fsync_with_directory_error,
        ):
            with self.assertLogs("src.core.load_order_manager", level="ERROR") as logs:
                with self.assertRaisesRegex(
                    OSError,
                    "updated, but its directory entry could not be confirmed durable",
                ):
                    manager.save()

        self.assertEqual(calls, 2)
        self.assertEqual(
            json.loads(self.order_file.read_text(encoding="utf-8"))["orders"],
            {"SLUS-00001": ["new-pack"]},
        )
        self.assertTrue(any("directory sync failed" in line for line in logs.output))

    def test_directory_sync_is_skipped_on_windows(self):
        with patch.object(load_order_manager.os, "name", "nt"), patch.object(
            load_order_manager.os, "open"
        ) as open_file:
            load_order_manager._sync_directory(self.order_file.parent)

        open_file.assert_not_called()

    def test_successful_roundtrip_preserves_format_and_version(self):
        manager = load_order_manager.LoadOrderManager(str(self.order_file))
        manager.set_order("SLUS-00001", ["base", "override"])
        manager.set_order("SCUS-00002", ["other"])
        manager.save()

        saved = json.loads(self.order_file.read_text(encoding="utf-8"))
        self.assertEqual(saved, {
            "version": 1,
            "orders": {
                "SLUS-00001": ["base", "override"],
                "SCUS-00002": ["other"],
            },
        })
        reloaded = load_order_manager.LoadOrderManager(str(self.order_file))
        self.assertEqual(reloaded.get_order("SLUS-00001"), ["base", "override"])
        self.assertEqual(reloaded.get_order("SCUS-00002"), ["other"])


if __name__ == "__main__":
    unittest.main()

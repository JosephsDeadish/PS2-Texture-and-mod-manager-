"""Cooperative cancellation checks for installed-content scans."""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from src.core.installed_scanner import ScanCancelled, scan_all
from src.models.mod import AppConfig


class ScanCancellationTests(unittest.TestCase):
    def test_cancelled_scan_raises_instead_of_returning_partial_results(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "1234ABCD.pnach").write_bytes(b"first")
            (root / "87654321.pnach").write_bytes(b"second")
            cancel_event = threading.Event()
            original_is_file = __import__(
                "src.core.installed_scanner", fromlist=["_is_file"]
            )._is_file
            calls = 0

            def cancel_after_first(path, on_error):
                nonlocal calls
                calls += 1
                result = original_is_file(path, on_error)
                if calls == 1:
                    cancel_event.set()
                return result

            with patch("src.core.installed_scanner._is_file", side_effect=cancel_after_first):
                with self.assertRaises(ScanCancelled):
                    scan_all(
                        AppConfig(pnach_path=str(root)),
                        lightweight=True,
                        cancel_event=cancel_event,
                    )
            self.assertEqual(calls, 1)

    def test_texture_walk_checks_cancellation_between_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "textures"
            replacements = root / "SLUS-00001" / "replacements"
            replacements.mkdir(parents=True)
            cancel_event = threading.Event()

            def walk(*args, **kwargs):
                cancel_event.set()
                yield str(replacements), [], ["one.png", "two.png"]

            with patch("src.core.texture_scanner.os.walk", side_effect=walk):
                with self.assertRaises(ScanCancelled):
                    scan_all(
                        AppConfig(textures_path=str(root)),
                        lightweight=True,
                        cancel_event=cancel_event,
                    )


if __name__ == "__main__":
    unittest.main()

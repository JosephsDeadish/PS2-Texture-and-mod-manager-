import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from src.core.downloader import AsyncDownloader, DownloadError, download_file


URL = "https://example.com/file"


def response(chunks=(b"new",), headers=None):
    result = MagicMock()
    result.__enter__.return_value = result
    result.__exit__.return_value = False
    result.headers = headers if headers is not None else {"Content-Length": "3"}
    result.iter_content.return_value = iter(chunks)
    return result


class DownloadOperationSafetyTests(unittest.TestCase):
    def test_unsolicited_partial_responses_preserve_destination_and_allow_retry(self):
        cases = (
            (206, {"Content-Length": "3"}),
            (200, {"Content-Length": "3", "Content-Range": "bytes 7-9/10"}),
            (200, {"content-range": "bytes 7-9/10"}),
            (200, {"Content-Type": "multipart/byteranges; boundary=example"}),
        )
        for status, headers in cases:
            with self.subTest(status=status, headers=headers), tempfile.TemporaryDirectory(dir=".") as root:
                dest = Path(root) / "file"
                dest.write_bytes(b"old")
                partial = response(headers=headers)
                partial.status_code = status
                with patch("src.core.downloader.requests.get", return_value=partial):
                    with self.assertRaisesRegex(DownloadError, "only part of the file"):
                        download_file(URL, str(dest))
                partial.iter_content.assert_not_called()
                self.assertEqual(dest.read_bytes(), b"old")
                self.assertEqual(list(Path(root).iterdir()), [dest])
                with patch("src.core.downloader.requests.get", return_value=response()):
                    download_file(URL, str(dest))
                self.assertEqual(dest.read_bytes(), b"new")

    def test_sync_failure_preserves_destination_and_cleans_staging(self):
        with tempfile.TemporaryDirectory(dir=".") as root:
            dest = Path(root) / "file"
            dest.write_bytes(b"old")
            with patch("src.core.downloader.requests.get", return_value=response()), patch(
                "src.core.downloader.os.fsync", side_effect=OSError("disk full")
            ):
                with self.assertRaisesRegex(DownloadError, "disk full"):
                    download_file(URL, str(dest))
            self.assertEqual(dest.read_bytes(), b"old")
            self.assertEqual(list(Path(root).iterdir()), [dest])
            with patch("src.core.downloader.requests.get", return_value=response()):
                download_file(URL, str(dest))
            self.assertEqual(dest.read_bytes(), b"new")

    def test_completed_download_is_synced_before_publication(self):
        with tempfile.TemporaryDirectory(dir=".") as root:
            dest = Path(root) / "file"
            events = []
            replace = os.replace

            def publish(source, target):
                events.append("replace")
                replace(source, target)

            with patch("src.core.downloader.requests.get", return_value=response()), patch(
                "src.core.downloader.os.fsync", side_effect=lambda fd: events.append("fsync")
            ), patch("src.core.downloader.os.replace", side_effect=publish):
                download_file(URL, str(dest))
            self.assertEqual(events, ["fsync", "replace"])
            self.assertEqual(dest.read_bytes(), b"new")

    def test_interruption_and_callback_failures_clean_up_and_allow_retry(self):
        failures = (KeyboardInterrupt(), SystemExit(), RuntimeError("callback failed"),
                    DownloadError("Download cancelled"))
        for failure in failures:
            with self.subTest(failure=type(failure).__name__), tempfile.TemporaryDirectory(dir=".") as root:
                dest = Path(root) / "file"
                dest.write_bytes(b"old")

                def fail(*args):
                    raise failure

                with patch("src.core.downloader.requests.get", return_value=response()):
                    expected = type(failure) if isinstance(failure, BaseException) and not isinstance(failure, Exception) else DownloadError
                    with self.assertRaises(expected):
                        download_file(URL, str(dest), fail)
                self.assertEqual(dest.read_bytes(), b"old")
                self.assertEqual(list(Path(root).iterdir()), [dest])
                with patch("src.core.downloader.requests.get", return_value=response()):
                    download_file(URL, str(dest))
                self.assertEqual(dest.read_bytes(), b"new")

    def test_stream_error_preserves_existing_and_releases_reservation(self):
        def broken(*args, **kwargs):
            yield b"partial"
            raise requests.ConnectionError("interrupted")

        with tempfile.TemporaryDirectory(dir=".") as root:
            dest = Path(root) / "file"
            dest.write_bytes(b"old")
            resp = response(headers={})
            resp.iter_content.side_effect = broken
            with patch("src.core.downloader.requests.get", return_value=resp):
                with self.assertRaises(DownloadError):
                    download_file(URL, str(dest))
            self.assertEqual(dest.read_bytes(), b"old")
            self.assertEqual(list(Path(root).iterdir()), [dest])
            with patch("src.core.downloader.requests.get", return_value=response()):
                download_file(URL, str(dest))
            self.assertEqual(dest.read_bytes(), b"new")

    def test_truncated_identity_response_preserves_existing_destination(self):
        with tempfile.TemporaryDirectory(dir=".") as root:
            dest = Path(root) / "file"
            dest.write_bytes(b"old")
            headers = {"Content-Length": "6", "Content-Encoding": "identity"}
            with patch("src.core.downloader.requests.get", return_value=response(headers=headers)):
                with self.assertRaisesRegex(DownloadError, "Download incomplete"):
                    download_file(URL, str(dest))
            self.assertEqual(dest.read_bytes(), b"old")
            self.assertEqual(list(Path(root).iterdir()), [dest])
            with patch("src.core.downloader.requests.get", return_value=response()):
                download_file(URL, str(dest))
            self.assertEqual(dest.read_bytes(), b"new")

    def test_aliases_are_reserved_until_transfer_finishes(self):
        with tempfile.TemporaryDirectory(dir=".") as root:
            directory = Path(root) / "real"
            directory.mkdir()
            alias = Path(root) / "alias"
            try:
                alias.symlink_to(directory.resolve(), target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("directory symlinks unavailable")
            dest = directory / "file"
            entered, release = threading.Event(), threading.Event()
            failures = []

            def progress(*args):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("timed out")

            def run():
                try:
                    download_file(URL, str(dest), progress)
                except BaseException as exc:
                    failures.append(exc)

            with patch("src.core.downloader.requests.get", side_effect=lambda *a, **k: response()) as get:
                thread = threading.Thread(target=run)
                thread.start()
                try:
                    self.assertTrue(entered.wait(5))
                    with self.assertRaisesRegex(DownloadError, "already in progress"):
                        download_file(URL, str(alias / "." / "file"))
                    self.assertEqual(get.call_count, 1)
                    download_file(URL, str(directory / "other"))
                finally:
                    release.set()
                    thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(failures, [])
                download_file(URL, str(alias / "file"))
            self.assertEqual(dest.read_bytes(), b"new")

    def test_disk_preflight_known_lengths_and_best_effort_cases(self):
        with tempfile.TemporaryDirectory(dir=".") as root:
            dest = Path(root) / "file"
            dest.write_bytes(b"old")
            with patch("src.core.downloader.requests.get", return_value=response()), \
                    patch("src.core.downloader.shutil.disk_usage") as usage:
                usage.return_value = MagicMock(free=2)
                with self.assertRaisesRegex(DownloadError, "Not enough disk space"):
                    download_file(URL, str(dest))
            self.assertEqual(dest.read_bytes(), b"old")
            self.assertEqual(list(Path(root).iterdir()), [dest])

            for headers in ({"Content-Length": "3", "Content-Encoding": "gzip"},
                            {"Content-Length": "3", "Transfer-Encoding": "chunked"},
                            {"Content-Length": "unknown"}, {}):
                with self.subTest(headers=headers), \
                        patch("src.core.downloader.requests.get", return_value=response(headers=headers)), \
                        patch("src.core.downloader.shutil.disk_usage") as usage:
                    download_file(URL, str(dest))
                    usage.assert_not_called()
            with patch("src.core.downloader.requests.get", return_value=response()), \
                    patch("src.core.downloader.shutil.disk_usage", side_effect=OSError("unavailable")):
                download_file(URL, str(dest))
            self.assertEqual(dest.read_bytes(), b"new")
            with patch("src.core.downloader.requests.get", return_value=response(
                    headers={"content-length": "3", "content-encoding": "identity"})), \
                    patch("src.core.downloader.shutil.disk_usage") as usage:
                usage.return_value = MagicMock(free=3)
                download_file(URL, str(dest))
                usage.assert_called_once()

    @unittest.skipUnless(os.path.normcase("A") == os.path.normcase("a"), "case-sensitive platform")
    def test_case_alias_is_reserved_on_case_insensitive_platform(self):
        with tempfile.TemporaryDirectory(dir=".") as root:
            dest = Path(root) / "File"

            def progress(*args):
                with self.assertRaisesRegex(DownloadError, "already in progress"):
                    download_file(URL, str(dest.with_name("file")))

            with patch("src.core.downloader.requests.get", return_value=response()):
                download_file(URL, str(dest), progress)

    def test_async_rejects_overlap_without_losing_cancel_and_can_restart(self):
        downloader = AsyncDownloader()
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        errors, completed = [], []

        def transfer(url, dest, progress):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("timed out")
            progress(1, 1)
            return dest

        def error(message):
            errors.append(message)
            done.set()

        with patch("src.core.downloader.download_file", side_effect=transfer):
            downloader.start(URL, "first", on_error=error)
            thread = downloader._thread
            try:
                self.assertTrue(entered.wait(5))
                downloader.cancel()
                with self.assertRaisesRegex(DownloadError, "already running"):
                    downloader.start(URL, "second")
                self.assertIs(downloader._thread, thread)
            finally:
                release.set()
                thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertTrue(done.is_set())
            self.assertEqual(errors, ["Download cancelled"])
            self.assertFalse(downloader.running)
            downloader.start(URL, "second", on_complete=completed.append)
            downloader._thread.join(5)
            self.assertEqual(completed, ["second"])

    def test_async_cancel_during_stream_preserves_destination(self):
        with tempfile.TemporaryDirectory(dir=".") as root:
            dest = Path(root) / "file"
            dest.write_bytes(b"old")
            downloader = AsyncDownloader()
            errors = []
            with patch("src.core.downloader.requests.get", return_value=response(
                    chunks=(b"one", b"two"), headers={"Content-Length": "6"})):
                downloader.start(URL, str(dest), on_progress=lambda *_: downloader.cancel(),
                                 on_error=errors.append)
                downloader._thread.join(5)
            self.assertFalse(downloader.running)
            self.assertEqual(errors, ["Download cancelled"])
            self.assertEqual(dest.read_bytes(), b"old")
            self.assertEqual(list(Path(root).iterdir()), [dest])


if __name__ == "__main__":
    unittest.main()

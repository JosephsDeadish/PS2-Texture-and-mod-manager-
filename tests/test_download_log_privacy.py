"""Download diagnostics must not log secret-bearing URLs."""

import tempfile
import traceback
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from src.core.downloader import (
    AsyncDownloader, DownloadError, download_file, resolve_mediafire_url,
    resolve_yandex_disk_url, scrape_gbatemp_thread, scrape_ps2home_post,
)


class DownloadLogPrivacyTests(unittest.TestCase):
    def test_request_error_does_not_log_url_or_exception_text(self):
        url = "https://" + "user" + ":" + "password" + "@example.com/private-token?key=secret#fragment"
        with tempfile.TemporaryDirectory() as root:
            with patch("src.core.downloader.requests.get",
                       side_effect=requests.ConnectionError(f"failure: {url}")):
                with self.assertLogs("src.core.downloader", level="WARNING") as logs:
                    with self.assertRaises(DownloadError) as error:
                        download_file(url, str(Path(root) / "out"))
        self.assertTrue(error.exception.__suppress_context__)
        for secret in ("password", "private-token", "secret", "fragment"):
            self.assertNotIn(secret, "\n".join(logs.output))
            self.assertNotIn(secret, str(error.exception))
            self.assertNotIn(secret, "".join(traceback.format_exception(error.exception)))

    def test_bad_header_and_html_response_do_not_log_url(self):
        url = "https://example.com/private-token?key=secret"
        response = MagicMock()
        response.__enter__.return_value = response
        response.headers = {"Content-Length": "secret", "Content-Type": "text/html"}
        response.iter_content.return_value = [b"<html>login</html>"]
        with tempfile.TemporaryDirectory() as root:
            with patch("src.core.downloader.requests.get", return_value=response):
                with self.assertLogs("src.core.downloader", level="WARNING") as logs:
                    with self.assertRaises(DownloadError):
                        download_file(url, str(Path(root) / "out"))
        self.assertNotIn("secret", "\n".join(logs.output))
        self.assertNotIn("private-token", "\n".join(logs.output))

    def test_async_diagnostics_do_not_log_url_or_error(self):
        downloader = AsyncDownloader()
        url = "https://example.com/private-token?key=secret"
        with patch("src.core.downloader.download_file", side_effect=DownloadError(url)):
            with self.assertLogs("src.core.downloader", level="WARNING") as logs:
                downloader.start(url, "unused")
                downloader._thread.join(timeout=5)
        self.assertFalse(downloader.running)
        self.assertNotIn("secret", "\n".join(logs.output))
        self.assertNotIn("private-token", "\n".join(logs.output))

    def test_share_resolution_and_scraping_do_not_log_urls(self):
        cases = (
            (resolve_mediafire_url, "https://mediafire.com/file/private-token/file?key=secret"),
            (resolve_yandex_disk_url, "https://yadi.sk/d/private-token?key=secret"),
            (scrape_gbatemp_thread, "https://gbatemp.net/private-token?key=secret"),
            (scrape_ps2home_post, "https://ps2-home.com/private-token?key=secret"),
        )
        for action, url in cases:
            with self.subTest(action=action.__name__):
                with patch("src.core.downloader.requests.get",
                           side_effect=requests.ConnectionError(f"redirect failed {url}")):
                    with self.assertLogs("src.core.downloader", level="WARNING") as logs:
                        action(url)
                self.assertNotIn("secret", "\n".join(logs.output))
                self.assertNotIn("private-token", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()

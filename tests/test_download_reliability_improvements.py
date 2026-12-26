import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


class TestDownloadReliabilityImprovements(unittest.TestCase):
    def test_failed_download_preserves_dangling_destination_symlink(self):
        import requests
        from src.core.downloader import download_file, DownloadError

        with tempfile.TemporaryDirectory(dir=".") as directory:
            dest = Path(directory) / "download.bin"
            dest.symlink_to("missing-target")
            response = MagicMock()
            response.__enter__.return_value = response
            response.__exit__.return_value = False
            response.headers = {}

            def interrupted(*args, **kwargs):
                yield b"partial"
                raise requests.ConnectionError("interrupted")

            response.iter_content.side_effect = interrupted
            with patch("src.core.downloader.requests.get", return_value=response):
                with self.assertRaises(DownloadError):
                    download_file("https://example.com/file.bin", str(dest))
            self.assertTrue(dest.is_symlink())
            self.assertEqual(dest.readlink(), Path("missing-target"))
            self.assertEqual(list(Path(directory).glob("*.part")), [])

    def test_content_encoded_response_length_mismatch_is_not_rejected(self):
        from src.core.downloader import download_file

        with tempfile.TemporaryDirectory(dir=".") as directory:
            dest = Path(directory) / "download.bin"
            response = MagicMock()
            response.__enter__.return_value = response
            response.__exit__.return_value = False
            response.raise_for_status = MagicMock()
            response.headers = {
                "Content-Length": "5",
                "Content-Encoding": "gzip",
            }
            response.iter_content.return_value = [b"decoded payload larger than wire length"]

            with patch("src.core.downloader.requests.get", return_value=response):
                result = download_file("https://example.com/file.bin", str(dest))

            self.assertEqual(result, str(dest))
            self.assertEqual(
                dest.read_bytes(),
                b"decoded payload larger than wire length",
            )

    def test_truncated_download_preserves_existing_destination(self):
        from src.core.downloader import download_file, DownloadError

        with tempfile.TemporaryDirectory(dir=".") as directory:
            dest = Path(directory) / "cover.bin"
            dest.write_bytes(b"existing")
            response = MagicMock()
            response.__enter__.return_value = response
            response.__exit__.return_value = False
            response.raise_for_status = MagicMock()
            response.headers = {"Content-Length": "10"}
            response.iter_content.return_value = [b"short"]

            with patch("src.core.downloader.requests.get", return_value=response):
                with self.assertRaises(DownloadError):
                    download_file("https://example.com/file.bin", str(dest))

            self.assertEqual(dest.read_bytes(), b"existing")
            self.assertEqual(list(Path(directory).glob("*.part")), [])

    def test_html_response_preserves_existing_destination(self):
        from src.core.downloader import download_file, DownloadError

        with tempfile.TemporaryDirectory(dir=".") as directory:
            dest = Path(directory) / "file.bin"
            dest.write_bytes(b"existing")
            response = MagicMock()
            response.__enter__.return_value = response
            response.__exit__.return_value = False
            response.raise_for_status = MagicMock()
            response.headers = {
                "Content-Length": "25",
                "Content-Type": "application/octet-stream",
            }
            response.iter_content.return_value = [b"<html><body>login</body></html>"]

            with patch("src.core.downloader.requests.get", return_value=response):
                with self.assertRaises(DownloadError):
                    download_file("https://example.com/file.bin", str(dest))

            self.assertEqual(dest.read_bytes(), b"existing")
            self.assertEqual(list(Path(directory).glob("*.part")), [])

    def test_invalid_timeout_and_destination_are_rejected_cleanly(self):
        from src.core.downloader import DownloadError, download_file

        for timeout in (0, -1, True, "30"):
            with self.subTest(timeout=timeout):
                with self.assertRaises(DownloadError):
                    download_file("https://example.com/file.bin", "unused.bin", timeout=timeout)

        with self.assertRaises(DownloadError):
            download_file("https://example.com/file.bin", None)


class TestUpdaterReliabilityImprovements(unittest.TestCase):
    def test_malformed_source_url_is_unknown_without_network(self):
        from src.core.mod_manager import ModDatabase
        from src.core.updater import _check_single_mod
        from src.models.mod import ModInfo, ModType

        mod = ModInfo(
            id="bad", name="Bad", mod_type=ModType.TEXTURE_PACK,
            path="/unused", source_url=None, version="1.0",
        )
        with patch("urllib.request.urlopen") as urlopen:
            self.assertEqual(_check_single_mod(mod), ("bad", None))
        urlopen.assert_not_called()

    def test_malformed_github_json_is_unknown(self):
        from src.core.updater import _check_single_mod
        from src.models.mod import ModInfo, ModType

        mod = ModInfo(
            id="json", name="JSON", mod_type=ModType.TEXTURE_PACK,
            path="/unused", source_url="https://github.com/owner/repo", version="1.0",
        )
        response = MagicMock()
        response.__enter__.return_value = response
        response.__enter__.return_value.read.return_value = b'{"tag_name":'
        with patch("urllib.request.urlopen", return_value=response):
            self.assertEqual(_check_single_mod(mod), ("json", None))

    def test_www_github_release_and_dotgit_repo_are_supported(self):
        from src.core.updater import _check_single_mod
        from src.models.mod import ModInfo, ModType

        mod = ModInfo(
            id="git", name="Git", mod_type=ModType.TEXTURE_PACK,
            path="/unused", source_url="https://www.github.com/owner/repo.git", version="1.0",
        )
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps({"tag_name": "2.0"}).encode("utf-8")
        with patch("urllib.request.urlopen", return_value=response) as urlopen:
            self.assertEqual(_check_single_mod(mod), ("git", True))
        request = urlopen.call_args.args[0]
        self.assertIn("/repos/owner/repo/releases/latest", request.full_url)


class TestCatalogueSearchReliabilityImprovements(unittest.TestCase):
    def test_owned_game_filter_uses_exact_normalized_serials(self):
        from src.core.catalogue_loader import (
            catalogue_entry_matches_serial,
            catalogue_entry_serials,
        )

        entry = {"game_serial": "SLUS-20240"}
        self.assertTrue(catalogue_entry_matches_serial(entry, "slus 20240"))
        self.assertFalse(catalogue_entry_matches_serial(entry, "SLUS-2024"))
        self.assertEqual(catalogue_entry_serials({"game_serial": ["SLUS-20240", ""]}),
                         frozenset({"slus20240"}))
        self.assertFalse(catalogue_entry_matches_serial(None, "SLUS-20240"))

    def test_compact_search_does_not_join_unrelated_fields_or_tags(self):
        from src.core.catalogue_loader import catalogue_matches_query
        from src.ui.browse_panel import _entry_matches_query

        for entry in ({"name": "God", "author": "War"}, {"tags": ["God", "War"]}):
            with self.subTest(entry=entry):
                self.assertFalse(catalogue_matches_query(entry, "godwar"))
                self.assertFalse(_entry_matches_query(entry, "godwar"))
        self.assertTrue(catalogue_matches_query({"name": "God-War"}, "godwar"))

    def test_browse_search_uses_shared_catalogue_matcher(self):
        from src.core.catalogue_loader import catalogue_matches_query
        from src.ui.browse_panel import _entry_matches_query

        entry = {
            "name": "God of War",
            "game_serial": "SLUS-20240",
            "tags": ["4K Upscale"],
        }
        self.assertEqual(
            _entry_matches_query(entry, "slus20240"),
            catalogue_matches_query(entry, "slus20240"),
        )
        self.assertTrue(_entry_matches_query(entry, "4k-upscale"))

    def test_search_is_punctuation_insensitive_and_handles_malformed_entries(self):
        from src.core.catalogue_loader import catalogue_matches_query, search_catalogue

        entries = [
            {"name": "God of War", "tags": ["4K Upscale"], "game_serial": "SLUS-20240"},
            None,
            {"name": "Persona 4", "tags": "not-a-list"},
        ]
        self.assertTrue(catalogue_matches_query(entries[0], "SLUS 20240"))
        self.assertTrue(catalogue_matches_query(entries[0], "4k-upscale"))
        self.assertFalse(catalogue_matches_query(entries[1], "God"))
        self.assertEqual(search_catalogue(entries, "persona"), [entries[2]])
        self.assertEqual(search_catalogue(entries, None), [])
        self.assertEqual(search_catalogue(entries, ""), [entries[0], entries[2]])

    def test_search_matches_name_game_author_tags_and_serial(self):
        from src.core.catalogue_loader import search_catalogue

        entry = {
            "name": "HD Texture Pack",
            "game": "Shadow of the Colossus",
            "author": "Example Artist",
            "tags": ["remaster", "1080p"],
            "game_serial": "SLUS-21173",
        }
        for query in ("hd texture", "colossus", "example artist", "1080p", "21173"):
            with self.subTest(query=query):
                self.assertEqual(search_catalogue([entry], query), [entry])

    def test_search_with_serial_db_tolerates_broken_metadata_api(self):
        from src.core.catalogue_loader import catalogue_matches_query

        class BrokenSerialDB:
            def title_matches_query(self, *args):
                raise RuntimeError("metadata unavailable")

            def titles_for_serial(self, *args):
                raise RuntimeError("metadata unavailable")

        entry = {"name": "Texture Pack", "game": "Unknown", "game_serial": "SLUS-99999"}
        self.assertFalse(catalogue_matches_query(entry, "Spyro", BrokenSerialDB()))


if __name__ == "__main__":
    unittest.main()

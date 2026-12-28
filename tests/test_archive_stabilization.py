"""Regression coverage for archive path collisions and safe download staging."""

import stat
import tempfile
import threading
import types
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.core.archive import (
    ArchiveError,
    _extract_zip,
    check_multipart_completeness,
    extract_archive,
)
from src.core.downloader import AsyncDownloader, DownloadError, download_file


class ArchiveStabilizationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_zip_duplicate_and_casefold_collisions_are_rejected_before_publish(self):
        scenarios = (
            ("duplicate", ("same.txt", "same.txt")),
            ("casefold", ("Textures/cover.png", "textures/COVER.PNG")),
            ("directory-casefold", ("Textures/cover.png", "textures/icon.png")),
            ("file-parent", ("Textures", "textures/cover.png")),
        )
        for label, names in scenarios:
            with self.subTest(collision=label):
                archive_path = self.root / f"{label}.zip"
                destination = self.root / f"{label}-out"
                destination.mkdir()
                (destination / "keep.txt").write_bytes(b"installed")
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    with zipfile.ZipFile(archive_path, "w") as archive:
                        for name in names:
                            archive.writestr(name, b"archive")

                with self.assertRaises(ArchiveError):
                    _extract_zip(archive_path, destination)

                self.assertEqual((destination / "keep.txt").read_bytes(), b"installed")
                self.assertEqual({item.name for item in destination.iterdir()}, {"keep.txt"})

    def test_duplicate_multipart_numbers_are_incomplete(self):
        first = self.root / "Pack_Part1.zip"
        duplicate = self.root / "Pack_PART1.ZIP"
        with patch(
            "src.core.archive.find_multipart_parts",
            return_value=[str(first), str(duplicate)],
        ):
            complete, _parts, missing = check_multipart_completeness(str(first))
            self.assertFalse(complete)
            self.assertGreater(missing, 0)
            with self.assertRaisesRegex(ArchiveError, "Duplicate multipart part number"):
                extract_archive(str(first), str(self.root / "installed"))

    def test_deep_paths_and_file_parent_conflicts_are_checked_in_both_orders(self):
        from src.core.archive import _validate_member_collisions

        deep_path = "/".join(["a"] * 80 + ["texture.png"])
        _validate_member_collisions([(deep_path, False)])
        for entries in (
            [("folder", False), ("folder/texture.png", False)],
            [("folder/texture.png", False), ("folder", False)],
        ):
            with self.subTest(entries=entries):
                with self.assertRaisesRegex(ArchiveError, "conflicts"):
                    _validate_member_collisions(entries)

    def test_casefold_directory_alias_is_rejected(self):
        from src.core.archive import _validate_member_collisions

        with self.assertRaisesRegex(ArchiveError, "directory ambiguity"):
            _validate_member_collisions(
                [("Textures/cover.png", False), ("textures/icon.png", False)]
            )

    def test_windows_aliases_and_ads_are_rejected_before_zip_publication(self):
        unsafe_names = (
            "cover.png:payload",
            "name.",
            "name ",
            "CON.txt",
            "NUL",
            "COM1.png",
            "LPT1.data",
            "CON .txt",
        )
        for index, unsafe_name in enumerate(unsafe_names):
            with self.subTest(name=unsafe_name):
                archive_path = self.root / f"windows-alias-{index}.zip"
                destination = self.root / f"windows-alias-{index}-out"
                destination.mkdir()
                (destination / "keep.txt").write_bytes(b"installed")
                with zipfile.ZipFile(archive_path, "w") as archive:
                    archive.writestr("safe.txt", b"would otherwise publish")
                    archive.writestr(unsafe_name, b"unsafe")

                with self.assertRaisesRegex(ArchiveError, "unsafe path"):
                    _extract_zip(archive_path, destination)

                self.assertEqual(
                    {item.name for item in destination.iterdir()},
                    {"keep.txt"},
                )

    def test_split_zip_windows_alias_is_rejected_before_publication(self):
        from types import SimpleNamespace

        volume = self.root / "Split.z01"
        final = self.root / "Split.zip"
        volume.write_bytes(b"volume")
        final.write_bytes(b"final")
        destination = self.root / "split-out"
        destination.mkdir()
        (destination / "keep.txt").write_bytes(b"installed")

        def fake_extract(command, **_kwargs):
            return SimpleNamespace(returncode=0)

        def fake_rglob(path, _pattern):
            return iter((path / "NUL.txt",))

        with patch("src.core.archive.shutil.which", return_value="7z"):
            with patch("src.core.archive.subprocess.run", side_effect=fake_extract):
                with patch.object(Path, "rglob", fake_rglob):
                    with self.assertRaisesRegex(ArchiveError, "unsafe path"):
                        extract_archive(str(volume), str(destination))

        self.assertEqual(
            {item.name for item in destination.iterdir()},
            {"keep.txt"},
        )

    def test_7z_windows_alias_is_rejected_before_publication(self):
        from src.core.archive import _extract_7z

        destination = self.root / "7z-out"
        destination.mkdir()
        (destination / "keep.txt").write_bytes(b"installed")
        member = types.SimpleNamespace(
            filename="CON.txt",
            is_symlink=False,
            is_junction=False,
            is_socket=False,
            st_fmt=stat.S_IFREG,
            is_directory=False,
        )
        archive = MagicMock()
        archive.__enter__.return_value = archive
        archive.__exit__.return_value = False
        archive.files = [member]
        module = types.SimpleNamespace(SevenZipFile=lambda *_args, **_kwargs: archive)

        with patch.dict("sys.modules", {"py7zr": module}):
            with self.assertRaisesRegex(ArchiveError, "unsafe path"):
                _extract_7z(self.root / "input.7z", destination)

        archive.extractall.assert_not_called()
        self.assertEqual({item.name for item in destination.iterdir()}, {"keep.txt"})

    def test_rar_windows_alias_is_rejected_before_publication(self):
        from src.core.archive import _extract_rar

        destination = self.root / "rar-out"
        destination.mkdir()
        (destination / "keep.txt").write_bytes(b"installed")
        archive = MagicMock()
        archive.__enter__.return_value = archive
        archive.__exit__.return_value = False
        member = MagicMock(filename="cover.png:payload", file_redir=None, mode=None, host_os=None)
        member.is_symlink.return_value = False
        member.is_file.return_value = True
        member.is_dir.return_value = False
        archive.infolist.return_value = [member]
        module = types.SimpleNamespace(
            RarFile=lambda *_args, **_kwargs: archive,
            BadRarFile=type("BadRarFile", (Exception,), {}),
            RarCannotExec=type("RarCannotExec", (Exception,), {}),
        )

        with patch.dict("sys.modules", {"rarfile": module}):
            with self.assertRaisesRegex(ArchiveError, "unsafe path"):
                _extract_rar(self.root / "input.rar", destination)

        archive.extractall.assert_not_called()
        self.assertEqual({item.name for item in destination.iterdir()}, {"keep.txt"})

    def test_multipart_casefold_collision_preserves_installed_files(self):
        first = self.root / "Pack_Part1.zip"
        second = self.root / "Pack_Part2.zip"
        with zipfile.ZipFile(first, "w") as archive:
            archive.writestr("Textures/cover.png", b"part one")
        with zipfile.ZipFile(second, "w") as archive:
            archive.writestr("textures/COVER.PNG", b"part two")
        destination = self.root / "installed"
        destination.mkdir()
        (destination / "keep.txt").write_bytes(b"installed")

        with self.assertRaises(ArchiveError):
            extract_archive(str(first), str(destination))

        self.assertEqual((destination / "keep.txt").read_bytes(), b"installed")
        self.assertEqual({item.name for item in destination.iterdir()}, {"keep.txt"})

    def test_named_multipart_parts_can_share_an_identical_directory_entry(self):
        first = self.root / "Shared_Part1.zip"
        second = self.root / "Shared_Part2.zip"
        with zipfile.ZipFile(first, "w") as archive:
            archive.writestr("Pack/", b"")
            archive.writestr("Pack/first.png", b"first")
        with zipfile.ZipFile(second, "w") as archive:
            archive.writestr("Pack/", b"")
            archive.writestr("Pack/second.png", b"second")
        destination = self.root / "shared-out"

        extracted = extract_archive(str(first), str(destination))

        self.assertEqual(extracted, ["Pack/first.png", "Pack/second.png"])
        self.assertEqual((destination / "Pack/first.png").read_bytes(), b"first")
        self.assertEqual((destination / "Pack/second.png").read_bytes(), b"second")

    def test_named_multipart_rejects_directory_case_alias_and_file_conflicts(self):
        for label, second_members in (
            ("case", (("pack/", b""), ("pack/second.png", b"second"))),
            ("file", (("Pack", b"not a directory"),)),
        ):
            with self.subTest(conflict=label):
                first = self.root / f"Conflict-{label}_Part1.zip"
                second = self.root / f"Conflict-{label}_Part2.zip"
                with zipfile.ZipFile(first, "w") as archive:
                    archive.writestr("Pack/", b"")
                    archive.writestr("Pack/first.png", b"first")
                with zipfile.ZipFile(second, "w") as archive:
                    for name, content in second_members:
                        archive.writestr(name, content)
                destination = self.root / f"conflict-{label}-out"

                with self.assertRaises(ArchiveError):
                    extract_archive(str(first), str(destination))

                self.assertEqual(list(destination.iterdir()), [])


class DownloaderStabilizationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def _response(self, chunks, content_length):
        response = MagicMock()
        response.__enter__.return_value = response
        response.__exit__.return_value = False
        response.raise_for_status.return_value = None
        response.headers = {"Content-Length": str(content_length)}
        response.iter_content.return_value = chunks
        return response

    def test_async_cancel_after_last_chunk_does_not_replace_destination(self):
        destination = self.root / "download.bin"
        destination.write_bytes(b"installed")
        downloader = AsyncDownloader()
        errors = []
        completed = []
        reported = threading.Event()

        def cancel_after_progress(_received, _total):
            downloader.cancel()

        with patch(
            "src.core.downloader.requests.get",
            return_value=self._response([b"replacement"], len(b"replacement")),
        ):
            downloader.start(
                "https://example.com/file.bin",
                str(destination),
                on_progress=cancel_after_progress,
                on_complete=completed.append,
                on_error=lambda message: (errors.append(message), reported.set()),
            )
            self.assertTrue(reported.wait(2), "cancellation was not reported")
            downloader._thread.join(2)

        self.assertEqual(destination.read_bytes(), b"installed")
        self.assertFalse(completed)
        self.assertEqual(errors, ["Download cancelled"])
        self.assertEqual(list(self.root.glob(".*.part")), [])

    def test_overlapping_async_start_is_rejected(self):
        downloader = AsyncDownloader()
        download_entered = threading.Event()
        release_download = threading.Event()
        failure_reported = threading.Event()
        errors = []

        def blocked_download(_url, _destination, progress):
            cancel_event = progress._cancel_event
            download_entered.set()
            self.assertTrue(release_download.wait(2), "test did not release first download")
            if cancel_event.is_set():
                raise DownloadError("Download cancelled")
            return "finished"

        with patch("src.core.downloader.download_file", side_effect=blocked_download) as mocked:
            downloader.start(
                "https://example.com/first",
                "unused-first",
                on_error=lambda message: (errors.append(message), failure_reported.set()),
            )
            first_thread = downloader._thread
            self.assertTrue(download_entered.wait(2), "first download did not start")
            with self.assertRaisesRegex(DownloadError, "already active"):
                downloader.start("https://example.com/second", "unused-second")

            downloader.cancel()
            release_download.set()
            self.assertTrue(failure_reported.wait(2), "cancellation was not reported")
            first_thread.join(2)

        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(errors, ["Download cancelled"])

    def test_completion_callback_restart_uses_a_new_cancellation_event(self):
        downloader = AsyncDownloader()
        first_event = {}
        second_event = {}
        second_started = threading.Event()
        second_failed = threading.Event()
        events_were_isolated = []
        errors = []
        second_thread = []

        def fake_download(url, _destination, progress):
            cancel_event = progress._cancel_event
            if url.endswith("/first"):
                first_event["event"] = cancel_event
                return "first-complete"
            second_event["event"] = cancel_event
            second_started.set()
            self.assertTrue(cancel_event.wait(2), "second download was not cancelled")
            raise DownloadError("Download cancelled")

        def on_complete(_path):
            downloader.start(
                "https://example.com/second",
                "unused-second",
                on_error=lambda message: (errors.append(message), second_failed.set()),
            )
            second_thread.append(downloader._thread)
            self.assertTrue(second_started.wait(2), "restart did not begin")
            events_were_isolated.append(
                first_event["event"] is not second_event["event"]
            )
            downloader.cancel()
            events_were_isolated.append(not first_event["event"].is_set())

        with patch("src.core.downloader.download_file", side_effect=fake_download):
            downloader.start(
                "https://example.com/first",
                "unused-first",
                on_complete=on_complete,
            )
            first_thread = downloader._thread
            first_thread.join(2)
            self.assertTrue(second_failed.wait(2), "second cancellation was not reported")
            second_thread[0].join(2)

        self.assertEqual(events_were_isolated, [True, True])
        self.assertEqual(errors, ["Download cancelled"])

    def test_replaced_download_staging_path_is_not_followed(self):
        destination = self.root / "download.bin"
        destination.write_bytes(b"installed")
        outside = self.root / "outside.bin"
        outside.write_bytes(b"external")
        probe = self.root / "symlink-probe"
        try:
            probe.symlink_to(outside.resolve())
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink creation is unavailable: {exc}")
        probe.unlink()
        response = self._response([b"new"], 3)
        original_lstat = Path.lstat
        replaced_paths = []

        def replace_staging_path(path, *args, **kwargs):
            if path.name.endswith(".part") and not replaced_paths:
                # Inspection happens after the download has closed its descriptor.
                path.rename(self.root / "original-staging")
                path.symlink_to(outside.resolve())
                replaced_paths.append(path)
            return original_lstat(path, *args, **kwargs)

        with patch("src.core.downloader.requests.get", return_value=response):
            with patch.object(Path, "lstat", replace_staging_path):
                with self.assertRaisesRegex(DownloadError, "staging file"):
                    download_file("https://example.com/file.bin", str(destination))

        self.assertEqual(outside.read_bytes(), b"external")
        self.assertEqual(destination.read_bytes(), b"installed")
        self.assertEqual(len(replaced_paths), 1)
        self.assertTrue(replaced_paths[0].is_symlink())

    def test_failed_download_cleanup_preserves_replaced_regular_staging_file(self):
        destination = self.root / "download.bin"
        destination.write_bytes(b"installed")
        response = self._response([b"partial"], 20)
        original_lstat = Path.lstat
        replaced_paths = []

        def replace_staging_path(path, *args, **kwargs):
            if path.name.endswith(".part") and not replaced_paths:
                # Keep the original inode allocated so identity cannot be reused.
                path.rename(self.root / "original-staging")
                path.write_bytes(b"external replacement")
                replaced_paths.append(path)
            return original_lstat(path, *args, **kwargs)

        def fail_after_chunk(_received, _total):
            raise RuntimeError("interrupted")

        with patch("src.core.downloader.requests.get", return_value=response):
            with patch.object(Path, "lstat", replace_staging_path):
                with self.assertRaises(DownloadError):
                    download_file(
                        "https://example.com/file.bin",
                        str(destination),
                        progress_callback=fail_after_chunk,
                    )

        self.assertEqual(destination.read_bytes(), b"installed")
        self.assertEqual(len(replaced_paths), 1)
        self.assertTrue(replaced_paths[0].is_file())
        self.assertEqual(replaced_paths[0].read_bytes(), b"external replacement")


if __name__ == "__main__":
    unittest.main()

import os
import importlib.util
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from src.core.downloader import DownloadError
from src.core.resumable_downloads import DownloadQueue


DATA = b"abc12345" * 32768


def wait_for(predicate, timeout=8, diagnostic=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    details = f": {diagnostic()!r}" if diagnostic else ""
    raise AssertionError(f"Timed out waiting for download{details}")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        requested = self.headers.get("Range")
        self.server.ranges.append(requested)
        self.server.requests += 1
        self.server.active += 1
        self.server.max_active = max(self.server.max_active, self.server.active)
        if self.server.retry_responses:
            self.server.retry_responses -= 1
            self.send_response(self.server.retry_status)
            if self.server.retry_after:
                self.send_header("Retry-After", self.server.retry_after)
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.server.active -= 1
            return
        start = int(requested[6:-1]) if requested else 0
        if start >= len(DATA):
            self.send_response(416)
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.server.active -= 1
            return
        self.send_response(206 if requested else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("ETag", self.server.etag)
        if self.server.encoding:
            self.send_header("Content-Encoding", self.server.encoding)
        self.send_header("Content-Length", str(len(DATA) - start))
        if requested:
            actual_start = start + 1 if self.server.bad_range else start
            self.send_header("Content-Range", f"bytes {actual_start}-{len(DATA)-1}/{len(DATA)}")
        self.end_headers()
        try:
            if not requested and self.server.hold:
                self.wfile.write(DATA[:65536])
                self.wfile.flush()
                self.server.first_chunk.set()
                self.server.release.wait(5)
                self.wfile.write(DATA[65536:])
            else:
                self.wfile.write(DATA[start:])
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.server.active -= 1


class ResumableDownloadTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).absolute()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.ranges = []
        self.server.etag = '"version-one"'
        self.server.bad_range = False
        self.server.encoding = ""
        self.server.hold = True
        self.server.active = 0
        self.server.max_active = 0
        self.server.requests = 0
        self.server.retry_responses = 0
        self.server.retry_status = 503
        self.server.retry_after = ""
        self.server.first_chunk = threading.Event()
        self.server.release = threading.Event()
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.release.set)
        self.url = f"http://127.0.0.1:{self.server.server_port}/file?signature=secret"
        self.store = self.root / "queue.json"
        self.dest = self.root / "result.bin"

    def pause_partial(self):
        queue = DownloadQueue(self.store)
        entry_id = queue.add(self.url, str(self.dest))
        queue.start(entry_id)
        self.assertTrue(self.server.first_chunk.wait(5))
        wait_for(lambda: queue.entries()[0]["received"] >= 65536)
        queue.pause(entry_id)
        self.server.release.set()
        wait_for(lambda: queue.entries()[0]["status"] == "paused")
        return queue, entry_id

    def test_completed_transfer_publishes_without_replacing_existing_files(self):
        self.server.hold = False
        queue = DownloadQueue(self.store)
        entry_id = queue.add(self.url, str(self.dest))
        entry = queue._entries[entry_id]
        part = queue._part(entry)
        queue._transfer(entry, self.url, threading.Event())
        self.assertEqual(self.dest.read_bytes(), DATA)
        self.assertFalse(part.exists())
        other = self.root / "existing.bin"
        other_id = queue.add(self.url, str(other))
        other.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            queue._transfer(queue._entries[other_id], self.url, threading.Event())
        self.assertEqual(other.read_bytes(), b"existing")
        self.assertTrue(queue._part(queue._entries[other_id]).exists())

    def test_completed_transfer_closes_partial_before_removing_it(self):
        self.server.hold = False
        queue = DownloadQueue(self.store)
        entry_id = queue.add(self.url, str(self.dest))
        entry = queue._entries[entry_id]
        part = queue._part(entry)
        opened = []
        real_fdopen = os.fdopen
        real_unlink = Path.unlink

        def capture_file(*args, **kwargs):
            output = real_fdopen(*args, **kwargs)
            opened.append(output)
            return output

        def checked_unlink(path, *args, **kwargs):
            if path == part:
                self.assertTrue(opened)
                self.assertTrue(opened[0].closed)
            return real_unlink(path, *args, **kwargs)

        with patch("src.core.resumable_downloads.os.fdopen", side_effect=capture_file), \
                patch.object(Path, "unlink", autospec=True, side_effect=checked_unlink):
            queue._transfer(entry, self.url, threading.Event())
        self.assertEqual(self.dest.read_bytes(), DATA)
        self.assertFalse(part.exists())

    def test_partial_replaced_after_close_is_not_removed(self):
        self.server.hold = False
        queue = DownloadQueue(self.store)
        entry_id = queue.add(self.url, str(self.dest))
        entry = queue._entries[entry_id]
        part = queue._part(entry)
        opened = []
        replaced = []
        real_fdopen = os.fdopen
        real_lstat = Path.lstat

        def capture_file(*args, **kwargs):
            output = real_fdopen(*args, **kwargs)
            opened.append(output)
            return output

        def replace_before_check(path, *args, **kwargs):
            if path == self.dest and opened and opened[0].closed and not replaced:
                replaced.append(True)
                part.unlink()
                part.write_bytes(b"external replacement")
            return real_lstat(path, *args, **kwargs)

        with patch("src.core.resumable_downloads.os.fdopen", side_effect=capture_file), \
                patch.object(Path, "lstat", autospec=True, side_effect=replace_before_check):
            with self.assertRaisesRegex(DownloadError, "replaced or removed"):
                queue._transfer(entry, self.url, threading.Event())
        self.assertTrue(replaced)
        self.assertEqual(part.read_bytes(), b"external replacement")
        self.assertEqual(self.dest.read_bytes(), DATA)

    def test_real_http_pause_restart_and_resume_without_persisting_url(self):
        _, entry_id = self.pause_partial()
        stored = self.store.read_text()
        self.assertNotIn("signature", stored)
        self.assertNotIn("secret", stored)
        queue = DownloadQueue(self.store)
        self.assertTrue(queue.needs_url(entry_id))
        with self.assertRaises(DownloadError):
            queue.start(entry_id, self.url + "different")
        queue.start(entry_id, self.url)
        wait_for(
            lambda: queue.entries()[0]["status"] in ("completed", "failed"),
            diagnostic=queue.entries,
        )
        entry = queue.entries()[0]
        self.assertEqual(entry["status"], "completed", entry)
        self.assertTrue(self.server.ranges[-1].startswith("bytes=65536-"))
        self.assertEqual(self.dest.read_bytes(), DATA)

    def test_changed_validator_and_bad_range_do_not_publish_or_append(self):
        queue, entry_id = self.pause_partial()
        part = queue._part(queue.entries()[0])
        before = part.read_bytes()
        for etag, bad_range in (('"changed"', False), ('"version-one"', True)):
            self.server.etag = etag
            self.server.bad_range = bad_range
            queue.start(entry_id)
            wait_for(lambda: queue.entries()[0]["status"] == "failed")
            self.assertEqual(part.read_bytes(), before)
            self.assertFalse(self.dest.exists())
            self.assertIn("Cancel and start a new download", queue.entries()[0]["error"])

    def test_encoded_response_and_416_never_publish(self):
        queue, entry_id = self.pause_partial()
        part = queue._part(queue.entries()[0])
        before = part.read_bytes()
        self.server.encoding = "gzip"
        queue.start(entry_id)
        wait_for(lambda: queue.entries()[0]["status"] == "failed")
        self.assertIn("Encoded", queue.entries()[0]["error"])
        self.assertEqual(part.read_bytes(), before)
        self.assertFalse(self.dest.exists())
        self.server.encoding = ""
        with part.open("r+b") as output:
            output.seek(0)
            output.write(b"changed")
            output.flush()
            os.fsync(output.fileno())
        queue.start(entry_id)
        wait_for(lambda: queue.entries()[0]["status"] == "failed")
        self.assertIn("modified", queue.entries()[0]["error"])
        self.assertFalse(self.dest.exists())

    def test_same_inode_partial_edit_is_rejected_after_restart(self):
        queue, entry_id = self.pause_partial()
        part = queue._part(queue.entries()[0])
        original_inode = part.stat().st_ino
        with part.open("r+b") as output:
            output.seek(8)
            output.write(b"corrupted")
            output.flush()
            os.fsync(output.fileno())
        self.assertEqual(part.stat().st_ino, original_inode)

        recovered = DownloadQueue(self.store)
        entry = recovered.entries()[0]
        self.assertEqual(entry["status"], "failed")
        self.assertIn("modified", entry["error"])
        self.assertTrue(recovered.needs_url(entry_id))
        recovered.start(entry_id, self.url)
        wait_for(lambda: recovered.entries()[0]["status"] == "failed")
        self.assertIn("modified", recovered.entries()[0]["error"])
        self.assertFalse(self.dest.exists())
        self.assertTrue(part.exists())

    def test_refreshed_source_restarts_and_queue_order_persists(self):
        queue = DownloadQueue(self.store)
        first = queue.add(self.url, str(self.dest))
        second_dest = self.root / "second.bin"
        second = queue.add(self.url, str(second_dest))
        queue.move(second, -1)
        self.assertEqual([entry["id"] for entry in queue.entries()], [second, first])
        self.assertEqual(
            [entry["id"] for entry in DownloadQueue(self.store).entries()],
            [second, first],
        )

        queue.pause(first)
        queue.replace_source(first, self.url + "&refreshed=1")
        queue.start(first)
        wait_for(lambda: next(e for e in queue.entries() if e["id"] == first)["status"] in
                 ("completed", "failed"), diagnostic=queue.entries)
        entry = next(e for e in queue.entries() if e["id"] == first)
        self.assertEqual(entry["status"], "completed", entry)
        self.assertIsNone(self.server.ranges[-1])
        self.assertEqual(self.dest.read_bytes(), DATA)

    def test_existing_destination_and_replaced_partial_are_preserved(self):
        queue, entry_id = self.pause_partial()
        self.dest.write_bytes(b"existing")
        queue.start(entry_id)
        wait_for(lambda: queue.entries()[0]["status"] == "failed")
        self.assertEqual(self.dest.read_bytes(), b"existing")
        part = queue._part(queue.entries()[0])
        part.unlink()
        part.symlink_to(self.dest)
        queue.start(entry_id)
        wait_for(lambda: queue.entries()[0]["status"] == "failed")
        self.assertEqual(self.dest.read_bytes(), b"existing")
        with self.assertRaises(DownloadError):
            queue.cancel(entry_id)
        self.assertTrue(part.is_symlink())

    def test_corrupt_store_is_not_overwritten(self):
        self.store.write_text("not json")
        queue = DownloadQueue(self.store)
        self.assertTrue(queue.load_error)
        with self.assertRaises(DownloadError):
            queue.add(self.url, str(self.dest))
        self.assertEqual(self.store.read_text(), "not json")

    def test_only_conservative_public_https_source_is_persisted(self):
        queue = DownloadQueue(self.store)
        public = "https://downloads.example.org/packs/texture-pack.zip"
        public_id = queue.add(public, str(self.root / "public.zip"))
        signed_id = queue.add(
            "https://downloads.example.org/file.zip?signature=private-value",
            str(self.root / "signed.zip"),
        )
        stored = self.store.read_text()
        self.assertIn(public, stored)
        self.assertNotIn("private-value", stored)
        recovered = DownloadQueue(self.store)
        self.assertFalse(recovered.needs_url(public_id))
        self.assertTrue(recovered.needs_url(signed_id))

    def test_concurrency_limit_pause_all_resume_all_and_queue_order(self):
        queue = DownloadQueue(self.store, max_concurrent=1, retry_limit=0)
        first_id = queue.add(self.url, str(self.dest))
        second_dest = self.root / "second.bin"
        second_id = queue.add(self.url, str(second_dest))
        queue.start(first_id)
        self.assertTrue(self.server.first_chunk.wait(5))
        queue.start(second_id)
        self.assertEqual(
            {entry["id"]: entry["status"] for entry in queue.entries()}[second_id],
            "queued",
        )
        queue.pause_all()
        self.server.release.set()
        wait_for(lambda: all(
            entry["status"] == "paused" for entry in queue.entries()
        ), diagnostic=queue.entries)
        self.assertEqual(queue.resume_all(), 2)
        wait_for(lambda: all(
            entry["status"] == "completed" for entry in queue.entries()
        ), diagnostic=queue.entries)
        self.assertEqual(self.server.max_active, 1)
        self.assertEqual(self.dest.read_bytes(), DATA)
        self.assertEqual(second_dest.read_bytes(), DATA)

    def test_transient_http_failure_retries_with_retry_after(self):
        self.server.retry_responses = 1
        self.server.retry_status = 503
        self.server.retry_after = "0.1"
        self.server.release.set()
        queue = DownloadQueue(
            self.store, max_concurrent=1, retry_limit=1, retry_backoff=0.1,
        )
        entry_id = queue.add(self.url, str(self.dest))
        queue.start(entry_id)
        wait_for(
            lambda: queue.entries()[0]["status"] in ("completed", "failed"),
            diagnostic=queue.entries,
        )
        entry = queue.entries()[0]
        self.assertEqual(entry["status"], "completed", entry)
        self.assertEqual(entry["retry_count"], 1)
        self.assertEqual(self.server.requests, 2)
        self.assertEqual(self.dest.read_bytes(), DATA)

    def test_permanent_http_error_is_not_retried(self):
        self.server.retry_responses = 1
        self.server.retry_status = 404
        self.server.release.set()
        queue = DownloadQueue(
            self.store, max_concurrent=1, retry_limit=4, retry_backoff=0.1,
        )
        entry_id = queue.add(self.url, str(self.dest))
        queue.start(entry_id)
        wait_for(lambda: queue.entries()[0]["status"] == "failed")
        self.assertEqual(self.server.requests, 1)
        self.assertEqual(queue.entries()[0]["retry_count"], 0)

    def test_completed_download_staging_detects_external_edit(self):
        self.server.hold = False
        queue = DownloadQueue(self.store)
        entry_id = queue.add(self.url, str(self.dest))
        queue.start(entry_id)
        wait_for(
            lambda: queue.entries()[0]["status"] in ("completed", "failed"),
            diagnostic=queue.entries,
        )
        self.assertEqual(queue.entries()[0]["status"], "completed", queue.entries()[0])
        with tempfile.TemporaryDirectory() as staged:
            copied = queue.stage_completed(entry_id, staged)
            self.assertEqual(copied.read_bytes(), DATA)
        with self.dest.open("r+b") as output:
            output.write(b"modified")
        with tempfile.TemporaryDirectory() as staged:
            with self.assertRaises(DownloadError):
                queue.stage_completed(entry_id, staged)
        self.assertTrue(self.dest.exists())

    def test_explicit_group_recovery_staging_and_missing_member_guard(self):
        import json

        self.server.hold = False
        queue = DownloadQueue(self.store, max_concurrent=1, retry_limit=0)
        group_id = queue.add_group(
            [
                (self.url, str(self.root / "Pack.part01.rar")),
                (self.url + "&part=2", str(self.root / "Pack.part02.rar")),
            ],
            label="Texture pack parts",
        )
        queue.start_group(group_id)
        wait_for(
            lambda: queue.groups()[0]["status"] == "completed",
            diagnostic=queue.groups,
        )
        self.assertEqual(queue.groups()[0]["received"], len(DATA) * 2)

        recovered = DownloadQueue(self.store)
        group = recovered.groups()[0]
        self.assertEqual(group["id"], group_id)
        self.assertEqual(group["count"], 2)
        with tempfile.TemporaryDirectory() as staging:
            staged = recovered.stage_group_completed(group_id, staging)
            self.assertEqual([path.name for path in staged],
                             ["Pack.part01.rar", "Pack.part02.rar"])
            self.assertTrue(all(path.read_bytes() == DATA for path in staged))

        stored = json.loads(self.store.read_text())
        stored = [entry for entry in stored if entry["group_index"] == 1]
        self.store.write_text(json.dumps(stored))
        partial_group = DownloadQueue(self.store)
        summary = partial_group.groups()[0]
        self.assertEqual(summary["status"], "incomplete")
        self.assertEqual(summary["missing_parts"], [2])
        with tempfile.TemporaryDirectory() as staging:
            with self.assertRaisesRegex(DownloadError, "incomplete"):
                partial_group.stage_group_completed(group_id, staging)
            self.assertEqual(list(Path(staging).iterdir()), [])

    def test_group_retries_failed_part_without_redownloading_completed_part(self):
        self.server.hold = False
        self.server.retry_responses = 1
        queue = DownloadQueue(self.store, max_concurrent=1, retry_limit=0)
        group_id = queue.add_group(
            [
                (self.url, str(self.root / "Pack_Part1.zip")),
                (self.url + "&part=2", str(self.root / "Pack_Part2.zip")),
            ],
        )
        queue.start_group(group_id)
        wait_for(lambda: all(
            entry["status"] in ("failed", "completed")
            for entry in queue.entries()
        ), diagnostic=queue.entries)
        entries = queue.groups()[0]["entries"]
        self.assertEqual(
            [entry["status"] for entry in entries], ["failed", "completed"], entries,
        )
        completed_part = Path(entries[1]["destination"])
        self.assertTrue(completed_part.exists())
        requests_before_retry = self.server.requests
        self.server.retry_responses = 0
        queue.start(entries[0]["id"])
        wait_for(
            lambda: queue.groups()[0]["status"] == "completed",
            diagnostic=queue.groups,
        )
        self.assertEqual(self.server.requests, requests_before_retry + 1)
        self.assertEqual(completed_part.read_bytes(), DATA)

    def test_group_pause_resume_and_cancel_preserves_completed_parts(self):
        queue = DownloadQueue(self.store, max_concurrent=2, retry_limit=0)
        group_id = queue.add_group(
            [
                (self.url, str(self.root / "Pack_Part1.zip")),
                (self.url + "&part=2", str(self.root / "Pack_Part2.zip")),
            ],
        )
        queue.start_group(group_id)
        self.assertTrue(self.server.first_chunk.wait(5))
        queue.pause_group(group_id)
        self.server.release.set()
        wait_for(lambda: all(
            entry["status"] == "paused" for entry in queue.groups()[0]["entries"]
        ), diagnostic=queue.groups)
        queue.resume_group(group_id)
        wait_for(
            lambda: queue.groups()[0]["status"] == "completed",
            diagnostic=queue.groups,
        )

        completed = queue.groups()[0]["entries"][0]
        completed_path = Path(completed["destination"])
        self.assertTrue(completed_path.exists())

        cancel_group_id = queue.add_group(
            [
                (self.url + "&cancel=1", str(self.root / "Cancel_Part1.zip")),
                (self.url + "&cancel=2", str(self.root / "Cancel_Part2.zip")),
            ],
        )
        self.server.hold = False
        cancel_entries = next(
            group["entries"] for group in queue.groups()
            if group["id"] == cancel_group_id
        )
        queue.start(cancel_entries[0]["id"])
        wait_for(lambda: next(
            item for item in queue.entries() if item["id"] == cancel_entries[0]["id"]
        )["status"] == "completed")
        completed_path = Path(cancel_entries[0]["destination"])
        self.server.hold = True
        self.server.release.clear()
        self.server.first_chunk.clear()
        queue.start(cancel_entries[1]["id"])
        self.assertTrue(self.server.first_chunk.wait(5))
        errors = []
        cancel = threading.Thread(
            target=lambda: self._capture_error(errors, queue.cancel_group, cancel_group_id),
            daemon=True,
        )
        cancel.start()
        wait_for(lambda: any(
            entry["status"] == "pausing"
            for group in queue.groups() if group["id"] == cancel_group_id
            for entry in group["entries"]
        ))
        self.server.release.set()
        cancel.join(5)
        self.assertFalse(cancel.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(next(
            group for group in queue.groups() if group["id"] == cancel_group_id
        )["status"], "cancelled")
        self.assertTrue(completed_path.exists())

    @staticmethod
    def _capture_error(errors, callback, *args):
        try:
            callback(*args)
        except Exception as exc:
            errors.append(exc)

    def test_installation_mode_defaults_to_download_only_and_claim_is_atomic(self):
        self.server.hold = False
        queue = DownloadQueue(self.store)
        ordinary = queue.add(self.url, str(self.dest))
        automatic = queue.add(
            self.url, str(self.root / "automatic.bin"),
            install_mode="automatic",
            metadata={"game_id": "SLUS-20062", "mod_type": "texture_pack"},
        )
        records = {entry["id"]: entry for entry in DownloadQueue(self.store).entries()}
        self.assertEqual(records[ordinary]["install_mode"], "download_only")
        self.assertEqual(records[ordinary]["install_state"], "download_only")
        self.assertEqual(records[automatic]["install_state"], "awaiting_review")
        self.assertFalse(queue.claim_install(ordinary, automatic=True))
        queue.start(automatic)
        wait_for(lambda: next(
            entry for entry in queue.entries() if entry["id"] == automatic
        )["status"] in ("completed", "failed"))
        self.assertTrue(queue.claim_install(automatic, automatic=True))
        self.assertFalse(queue.claim_install(automatic, automatic=True))
        recovered = DownloadQueue(self.store)
        recovered_entry = next(
            entry for entry in recovered.entries() if entry["id"] == automatic
        )
        self.assertEqual(recovered_entry["install_state"], "awaiting_review")
        self.assertIn("interrupted", recovered_entry["install_error"].lower())
        queue.set_installation_state(automatic, "awaiting_review", "retryable failure")
        self.assertEqual(
            next(entry for entry in queue.entries() if entry["id"] == automatic)["install_error"],
            "retryable failure",
        )

    def test_completed_queue_install_rejects_multipart_and_invalid_archive(self):
        from unittest.mock import MagicMock
        from src.models.mod import ModType
        from src.ui.downloads_panel import _prepare_queued_install

        result = MagicMock()
        queue = MagicMock()
        _prepare_queued_install(
            result, queue, "entry", str(self.root / "Pack.7z.001"),
            ModType.TEXTURE_PACK, str(self.root / "storage"), {},
        )
        self.assertIn("Group every part", result.prepared.emit.call_args.args[1])
        queue.stage_completed.assert_not_called()

        self.server.hold = False
        archive = self.root / "broken.zip"
        queue = DownloadQueue(self.store)
        entry_id = queue.add(self.url, str(archive))
        queue.start(entry_id)
        wait_for(
            lambda: queue.entries()[0]["status"] in ("completed", "failed"),
            diagnostic=queue.entries,
        )
        result.reset_mock()
        _prepare_queued_install(
            result, queue, entry_id, str(archive),
            ModType.TEXTURE_PACK, str(self.root / "storage"), {},
        )
        self.assertIn("Installation failed", result.prepared.emit.call_args.args[1])
        self.assertTrue(archive.exists())

    def test_corrupt_completed_group_is_not_installed_and_keeps_all_parts(self):
        from unittest.mock import MagicMock
        from src.models.mod import ModType
        from src.ui.downloads_panel import _prepare_queued_install

        self.server.hold = False
        queue = DownloadQueue(self.store, max_concurrent=2, retry_limit=0)
        group_id = queue.add_group(
            [
                (self.url, str(self.root / "Broken_Part1.zip")),
                (self.url + "&part=2", str(self.root / "Broken_Part2.zip")),
            ],
        )
        queue.start_group(group_id)
        wait_for(
            lambda: queue.groups()[0]["status"] == "completed",
            diagnostic=queue.groups,
        )
        result = MagicMock()
        storage = self.root / "storage"
        storage.mkdir()
        _prepare_queued_install(
            result, queue, queue.groups()[0]["entries"][0]["id"],
            queue.groups()[0]["entries"][0]["destination"],
            ModType.COVER_ART, str(storage), {}, group_id=group_id,
        )
        error = result.prepared.emit.call_args.args[1]
        self.assertIn("Installation failed", error)
        self.assertIn("downloaded archive was kept", error)
        self.assertTrue(all(
            Path(entry["destination"]).exists()
            for entry in queue.groups()[0]["entries"]
        ))

    def test_download_queue_status_filter_groups_live_transfer_states(self):
        from src.ui.downloads_panel import _filter_queue_entries

        entries = [
            {"id": "a", "status": "downloading"},
            {"id": "b", "status": "retrying"},
            {"id": "c", "status": "queued"},
            {"id": "d", "status": "paused"},
            {"id": "e", "status": "completed"},
            {"id": "f", "status": "failed"},
            {"id": "g", "status": "cancelled"},
        ]
        self.assertEqual(
            [entry["id"] for entry in _filter_queue_entries(entries, "active")],
            ["a", "b"],
        )
        self.assertEqual(
            [entry["id"] for entry in _filter_queue_entries(entries, "failed")],
            ["f"],
        )
        self.assertEqual(_filter_queue_entries(entries, "all"), entries)

    def test_nonresumable_response_restarts_from_zero(self):
        self.server.etag = 'W/"weak"'
        queue, entry_id = self.pause_partial()
        queue.start(entry_id)
        wait_for(
            lambda: queue.entries()[0]["status"] in ("completed", "failed"),
            diagnostic=queue.entries,
        )
        self.assertEqual(queue.entries()[0]["status"], "completed", queue.entries()[0])
        self.assertIsNone(self.server.ranges[-1])
        self.assertEqual(self.dest.read_bytes(), DATA)


@unittest.skipUnless(importlib.util.find_spec("PyQt6"), "PyQt6 is not installed")
class ResumableDownloadUiTests(ResumableDownloadTests):
    def test_completed_archive_review_retry_and_duplicate_prevention(self):
        import io
        import zipfile
        from PyQt6.QtWidgets import QApplication, QInputDialog
        from src.core.mod_manager import ModManager
        from src.models.mod import AppConfig, ModInfo
        from src.ui.downloads_panel import DownloadsPanel
        from src.ui.import_dialog import ImportModDialog

        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr("textures/example.png", b"sample texture")
        app = QApplication.instance() or QApplication([])
        self.server.hold = False
        archive_path = self.root / "texture.zip"
        queue = DownloadQueue(self.store)
        with patch(__name__ + ".DATA", payload.getvalue()):
            entry_id = queue.add(self.url, str(archive_path))
            queue.start(entry_id)
            wait_for(
                lambda: queue.entries()[0]["status"] in ("completed", "failed"),
                diagnostic=queue.entries,
            )
        self.assertEqual(queue.entries()[0]["status"], "completed", queue.entries()[0])

        class Database:
            def __init__(self):
                self.mods = []
            def all(self):
                return list(self.mods)
            def add(self, mod):
                self.mods.append(mod)

        db = Database()
        config = AppConfig(mods_storage_path=str(self.root / "storage"))
        def accept_review(dialog):
            dialog._gameid_edit.setText("SLUS-20062")
            dialog._accept()
            return dialog.DialogCode.Accepted

        original_prepare = ModManager.prepare_install
        attempts = []
        def prepare(*args, **kwargs):
            attempts.append(True)
            if len(attempts) == 1:
                raise OSError("test failure")
            return original_prepare(*args, **kwargs)

        with patch("src.core.config_manager.get_exe_dir", return_value=self.root), \
             patch("src.ui.downloads_panel.save_config"), \
             patch("src.core.download_history.record_event"), \
             patch.object(QInputDialog, "getItem", return_value=("Texture pack", True)), \
             patch.object(ImportModDialog, "exec", accept_review), \
             patch.object(ModManager, "_fetch_thumbnail", return_value=""), \
             patch.object(ModManager, "prepare_install", side_effect=prepare):
            panel = DownloadsPanel(config, db=db)
            panel.show()
            wait_for(lambda: (app.processEvents() or True) and panel._download_queue is not None)
            panel._download_queue = queue
            panel._refresh_queue()
            panel._queue_list.setCurrentCell(0, 0)
            feedback = []
            panel.status_message.connect(feedback.append)
            panel._queue_review_install()
            wait_for(lambda: (app.processEvents() or True) and any("test failure" in x for x in feedback))
            self.assertTrue(archive_path.exists())
            self.assertEqual(len(db.mods), 0)
            panel._queue_review_install()
            wait_for(lambda: (app.processEvents() or True) and bool(db.mods))
            mod = db.mods[0]
            self.assertFalse(mod.enabled)
            self.assertEqual(mod.game_id, "SLUS-20062")
            self.assertEqual(ModInfo.from_dict(mod.to_dict()).download_queue_id, entry_id)
            self.assertTrue(archive_path.exists())
            self.assertEqual(self.server.requests, 1)
            panel._refresh_queue()
            self.assertEqual(panel._queue_list.item(0, 5).text(), "Installed")
            panel._queue_review_install()
            self.assertEqual(len(db.mods), 1)
            self.assertTrue(any("already installed" in x for x in feedback))
            panel.close()
            panel.deleteLater()
            app.processEvents()

    def test_real_qt_new_pause_and_restart_resume(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication, QFileDialog, QInputDialog, QPushButton
        from src.models.mod import AppConfig
        from src.ui.downloads_panel import DownloadsPanel

        app = QApplication.instance() or QApplication([])
        with patch("src.core.config_manager.get_exe_dir", return_value=self.root), \
             patch("src.ui.downloads_panel.save_config"), \
             patch.object(QInputDialog, "getText", return_value=(self.url, True)), \
             patch.object(QFileDialog, "getSaveFileName", return_value=(str(self.dest), "")):
            panel = DownloadsPanel(AppConfig())
            panel.resize(900, 850)
            panel.show()
            app.processEvents()
            wait_for(lambda: (app.processEvents() or True) and panel._download_queue is not None)
            buttons = {button.text(): button for button in panel.findChildren(QPushButton)}
            QTest.mouseClick(buttons["New download"], Qt.MouseButton.LeftButton)
            self.assertTrue(self.server.first_chunk.wait(5))
            wait_for(lambda: panel._download_queue.entries()[0]["received"] >= 65536)
            panel._refresh_queue()
            panel._queue_list.setCurrentCell(0, 0)
            QTest.mouseClick(buttons["Pause"], Qt.MouseButton.LeftButton)
            self.server.release.set()
            wait_for(lambda: panel._download_queue.entries()[0]["status"] == "paused")
            panel._refresh_queue()
            app.processEvents()
            screenshot = os.environ.get("DOWNLOAD_UI_SCREENSHOT")
            if screenshot:
                self.assertTrue(panel.grab().save(screenshot))
            panel.close()
            panel.deleteLater()
            app.processEvents()

            recovered = DownloadsPanel(AppConfig())
            recovered.show()
            app.processEvents()
            wait_for(lambda: (app.processEvents() or True) and recovered._download_queue is not None)
            recovered._queue_list.setCurrentCell(0, 0)
            buttons = {button.text(): button for button in recovered.findChildren(QPushButton)}
            QTest.mouseClick(buttons["Resume / Retry"], Qt.MouseButton.LeftButton)
            wait_for(
                lambda: recovered._download_queue.entries()[0]["status"] in ("completed", "failed"),
                diagnostic=recovered._download_queue.entries,
            )
            self.assertEqual(
                recovered._download_queue.entries()[0]["status"], "completed",
                recovered._download_queue.entries()[0],
            )
            self.assertEqual(self.dest.read_bytes(), DATA)
            recovered.close()
            recovered.deleteLater()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()

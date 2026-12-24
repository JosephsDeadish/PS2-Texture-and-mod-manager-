"""Persistent direct downloads. URLs are kept in memory only, never on disk."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import threading
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import requests

from src.core.downloader import (
    DownloadError, _USER_AGENT, _destination_lock, _looks_like_html,
    _reserved_destinations,
)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _url(value: str) -> str:
    if not isinstance(value, str):
        raise DownloadError("Enter a valid HTTP(S) URL.")
    value = value.strip()
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError()
        _ = parsed.port
    except ValueError:
        raise DownloadError("Enter a valid HTTP(S) URL.") from None
    return value


def _strong_etag(value: str) -> str:
    value = value.strip()
    return value if re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', value) else ""


class DownloadQueue:
    """A thread-safe queue; callers explicitly resume interrupted transfers."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._entries = {}
        self._urls = {}
        self._stops = {}
        self.load_error = ""
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw, list):
                    raise ValueError()
                for entry in raw:
                    self._validate_entry(entry)
                    if entry["id"] in self._entries:
                        raise ValueError()
                    if entry["status"] in ("downloading", "pausing"):
                        entry["status"] = "paused"
                    if entry["status"] in ("paused", "failed"):
                        part = self._part(entry)
                        dest = Path(entry["destination"])
                        try:
                            dest_st = dest.lstat()
                            self._check_part(entry, dest_st)
                            if not os.path.lexists(part):
                                entry["status"] = "completed"
                        except (OSError, DownloadError):
                            pass
                    self._entries[entry["id"]] = entry
        except (OSError, ValueError, TypeError, KeyError):
            self._entries.clear()
            self.load_error = "Download queue could not be read; it was not overwritten."

    @staticmethod
    def _validate_entry(entry):
        if not isinstance(entry, dict):
            raise ValueError()
        if not re.fullmatch(r"[0-9a-f]{32}", entry["id"]):
            raise ValueError()
        if not isinstance(entry["destination"], str) or not Path(entry["destination"]).is_absolute():
            raise ValueError()
        if entry["status"] not in ("downloading", "pausing", "paused", "failed", "completed", "cancelled"):
            raise ValueError()
        if not re.fullmatch(r"[0-9a-f]{64}", entry["url_hash"]):
            raise ValueError()
        if not re.fullmatch(r"(?:[0-9a-f]{64})?", entry["etag_hash"]):
            raise ValueError()
        if any(type(entry[k]) is not int or entry[k] < 0 for k in ("dev", "ino", "received", "total")):
            raise ValueError()

    def _save(self):
        if self.load_error:
            raise DownloadError(self.load_error)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(temp, "x", encoding="utf-8") as fh:
                # Whitelist fields so URLs and request errors cannot leak to disk.
                fields = ("id", "destination", "status", "url_hash", "etag_hash",
                          "dev", "ino", "received", "total")
                json.dump([{key: e[key] for key in fields} for e in self._entries.values()], fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)

    @staticmethod
    def _part(entry):
        dest = Path(entry["destination"])
        return dest.with_name(f".{dest.name}.{entry['id']}.part")

    @staticmethod
    def _check_part(entry, st):
        if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (entry["dev"], entry["ino"]):
            raise DownloadError("The partial file was replaced or removed.")

    def entries(self):
        with self._lock:
            return [dict(e) for e in self._entries.values()]

    def add(self, url: str, destination: str) -> str:
        url = _url(url)
        dest = Path(destination).absolute()
        if not dest.name or not dest.parent.is_dir():
            raise DownloadError("Choose a destination in an existing directory.")
        if os.path.lexists(dest):
            raise DownloadError("Destination already exists; choose a different filename.")
        with self._lock:
            if self.load_error:
                raise DownloadError(self.load_error)
            key = os.path.normcase(os.path.join(os.path.realpath(dest.parent), dest.name))
            if any(os.path.normcase(os.path.join(os.path.realpath(Path(e["destination"]).parent),
                                                  Path(e["destination"]).name)) == key
                   and e["status"] not in ("completed", "cancelled") for e in self._entries.values()):
                raise DownloadError("A queued download already uses that destination.")
            entry = dict(id=uuid.uuid4().hex, destination=str(dest), status="paused",
                         url_hash=_digest(url), etag_hash="", dev=0, ino=0, received=0, total=0)
            part = self._part(entry)
            fd = os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                st = os.fstat(fd)
                entry.update(dev=st.st_dev, ino=st.st_ino)
            finally:
                os.close(fd)
            self._entries[entry["id"]] = entry
            self._urls[entry["id"]] = url
            try:
                self._save()
            except Exception:
                del self._entries[entry["id"]]
                self._urls.pop(entry["id"], None)
                part.unlink(missing_ok=True)
                raise
            return entry["id"]

    def start(self, entry_id: str, url: str | None = None):
        with self._lock:
            entry = self._entries[entry_id]
            if entry["status"] not in ("paused", "failed"):
                raise DownloadError("This download cannot be resumed.")
            url = _url(url if url is not None else self._urls.get(entry_id, ""))
            if _digest(url) != entry["url_hash"]:
                raise DownloadError("The URL does not match the original download.")
            self._urls[entry_id] = url
            stop = threading.Event()
            self._stops[entry_id] = stop
            entry.pop("error", None)
            entry["status"] = "downloading"
            try:
                self._save()
            except Exception:
                entry["status"] = "failed"
                self._stops.pop(entry_id, None)
                raise
            threading.Thread(target=self._run, args=(entry_id, url, stop), daemon=True).start()

    def needs_url(self, entry_id):
        with self._lock:
            return entry_id not in self._urls

    def pause(self, entry_id):
        with self._lock:
            if entry_id in self._stops:
                self._entries[entry_id]["status"] = "pausing"
                self._stops[entry_id].set()

    def cancel(self, entry_id):
        with self._lock:
            entry = self._entries[entry_id]
            if entry_id in self._stops:
                raise DownloadError("Pause the download and wait before cancelling.")
            if entry["status"] in ("completed", "cancelled"):
                raise DownloadError("This download is already finished.")
            part = self._part(entry)
            try:
                self._check_part(entry, part.lstat())
                part.unlink()
            except FileNotFoundError:
                pass
            entry["status"] = "cancelled"
            self._urls.pop(entry_id, None)
            self._save()

    def _run(self, entry_id, url, stop):
        entry = self._entries[entry_id]
        dest = Path(entry["destination"])
        key = os.path.normcase(os.path.join(os.path.realpath(dest.parent), dest.name))
        reserved = False
        try:
            with _destination_lock:
                if key in _reserved_destinations:
                    raise DownloadError("Destination is in use.")
                _reserved_destinations.add(key)
                reserved = True
            self._transfer(entry, url, stop)
            with self._lock:
                entry["status"] = "completed"
                self._urls.pop(entry_id, None)
        except Exception as exc:
            with self._lock:
                entry["status"] = "paused" if stop.is_set() else "failed"
                if isinstance(exc, DownloadError):
                    entry["error"] = str(exc)
                elif isinstance(exc, requests.HTTPError):
                    status = getattr(exc.response, "status_code", None)
                    if status == 416:
                        entry["error"] = "Server rejected the range (HTTP 416). Cancel and start a new download."
                    else:
                        entry["error"] = (
                            f"Server returned HTTP {status}. Check the link or try again."
                            if isinstance(status, int) else "Server rejected the download. Check the link."
                        )
                elif isinstance(exc, requests.RequestException):
                    entry["error"] = "Network error. Check the connection and retry."
                elif isinstance(exc, FileExistsError):
                    entry["error"] = "Destination already exists. Move it before retrying."
                else:
                    entry["error"] = "Could not read or write the download. Check file permissions and retry."
        finally:
            if reserved:
                with _destination_lock:
                    _reserved_destinations.discard(key)
            with self._lock:
                self._stops.pop(entry_id, None)
                try:
                    self._save()
                except OSError:
                    entry["status"] = "failed"

    def _transfer(self, entry, url, stop):
        part = self._part(entry)
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(part, flags)
        with os.fdopen(fd, "r+b") as output:
            self._check_part(entry, os.fstat(output.fileno()))
            offset = os.fstat(output.fileno()).st_size if entry["etag_hash"] else 0
            headers = {"User-Agent": _USER_AGENT, "Accept-Encoding": "identity"}
            if offset:
                headers["Range"] = f"bytes={offset}-"
            with requests.get(url, headers=headers, stream=True, timeout=(15, 30),
                              allow_redirects=True) as response:
                response.raise_for_status()
                h = response.headers
                if h.get("Content-Encoding", "").strip().lower() not in ("", "identity"):
                    raise DownloadError("Encoded responses cannot be resumed safely.")
                if h.get("Content-Type", "").lower().startswith("multipart/byteranges"):
                    raise DownloadError("Multipart range responses are unsupported.")
                etag = _strong_etag(h.get("ETag", ""))
                length_text = h.get("Content-Length")
                if length_text is not None and not re.fullmatch(r"[0-9]+", length_text.strip()):
                    raise DownloadError("Invalid response length.")
                length = int(length_text) if length_text is not None else None
                if response.status_code == 206:
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", h.get("Content-Range", ""))
                    if not offset or not match or not etag or _digest(etag) != entry["etag_hash"]:
                        raise DownloadError("Remote file changed or range could not be verified. Cancel and start a new download.")
                    start, end, total = map(int, match.groups())
                    if start != offset or end != total - 1 or end < start or length != end - start + 1:
                        raise DownloadError("Server returned an invalid range. Cancel and start a new download.")
                    if entry["total"] and total != entry["total"]:
                        raise DownloadError("Remote file changed. Cancel and start a new download.")
                    output.seek(offset)
                elif response.status_code == 200 and not h.get("Content-Range"):
                    if length is None:
                        raise DownloadError("Server did not provide a file size; completeness cannot be verified.")
                    if (h.get("Content-Type", "").lower().startswith("text/html")
                            and "attachment" not in h.get("Content-Disposition", "").lower()):
                        raise DownloadError("Server returned HTML instead of a file. Check the direct link.")
                    output.seek(0)
                    output.truncate()
                    output.flush()
                    os.fsync(output.fileno())
                    offset = 0
                    total = length or 0
                    with self._lock:
                        entry.update(etag_hash=_digest(etag) if etag else "", total=total, received=0)
                        self._save()
                else:
                    raise DownloadError("Unexpected download response.")
                if total:
                    try:
                        free = shutil.disk_usage(part.parent).free
                    except OSError:
                        pass
                    else:
                        if total - offset > free:
                            raise DownloadError("Not enough disk space.")
                received = offset
                first = not offset
                for chunk in response.iter_content(chunk_size=65536):
                    if stop.is_set():
                        raise DownloadError("Paused.")
                    if not chunk:
                        continue
                    if first and "attachment" not in h.get("Content-Disposition", "").lower() and _looks_like_html(chunk):
                        raise DownloadError("Server returned HTML instead of a file.")
                    first = False
                    received += len(chunk)
                    if total and received > total:
                        raise DownloadError("Response exceeds the advertised length.")
                    output.write(chunk)
                    with self._lock:
                        entry["received"], entry["total"] = received, total
                output.flush()
                os.fsync(output.fileno())
                if stop.is_set():
                    raise DownloadError("Paused.")
                if not received or (total and received != total):
                    raise DownloadError("Incomplete download.")
                self._check_part(entry, part.lstat())
                # Hard-link publication is atomic and refuses to replace existing paths.
                os.link(part, entry["destination"], follow_symlinks=False)
                published = Path(entry["destination"])
                try:
                    self._check_part(entry, published.lstat())
                    self._check_part(entry, part.lstat())
                except (OSError, DownloadError):
                    # Do not remove a destination independently replaced after publication.
                    try:
                        linked = published.lstat()
                        source = part.lstat()
                        if (linked.st_dev, linked.st_ino) == (source.st_dev, source.st_ino):
                            published.unlink()
                    except OSError:
                        pass
                    raise DownloadError("The partial file changed during publication.") from None
                part.unlink()

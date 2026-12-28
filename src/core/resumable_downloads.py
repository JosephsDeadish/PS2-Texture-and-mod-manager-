"""Persistent direct downloads. URLs are kept in memory only, never on disk."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import threading
import time
import uuid
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests

from src.core.downloader import (
    DownloadError, _USER_AGENT, _destination_lock, _looks_like_html,
    _reserved_destinations,
)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _file_digest(file_obj, size: int) -> str:
    file_obj.seek(0)
    remaining = size
    digest = hashlib.sha256()
    while remaining:
        chunk = file_obj.read(min(1024 * 1024, remaining))
        if not chunk:
            raise DownloadError("The partial file changed or was truncated.")
        digest.update(chunk)
        remaining -= len(chunk)
    return digest.hexdigest()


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


def _safe_to_persist_url(value: str) -> bool:
    """Conservatively allow only plain-looking public HTTPS links on disk."""
    try:
        parsed = urlsplit(_url(value))
    except DownloadError:
        return False
    if (
        parsed.scheme != "https" or parsed.username or parsed.password
        or parsed.query or parsed.fragment or "%" in parsed.path
        or not re.fullmatch(r"[A-Za-z0-9._~/-]*", parsed.path)
    ):
        return False
    sensitive = re.compile(r"(?:token|signature|auth|secret|credential|session|expires?|apikey|access)", re.I)
    for segment in parsed.path.split("/"):
        if sensitive.search(segment) or len(segment) > 48:
            return False
        if re.fullmatch(r"[A-Fa-f0-9]{32,}", segment):
            return False
    return True


def _strong_etag(value: str) -> str:
    value = value.strip()
    return value if re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', value) else ""


class DownloadQueue:
    """A thread-safe queue; callers explicitly resume interrupted transfers."""

    def __init__(
        self, path: Path, *, max_concurrent: int = 3, retry_limit: int = 2,
        retry_backoff: float = 1.0,
    ):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._entries = {}
        self._urls = {}
        self._stops = {}
        self._max_concurrent = max(1, min(8, int(max_concurrent)))
        self._retry_limit = max(0, min(5, int(retry_limit)))
        self._retry_backoff = max(0.1, min(30.0, float(retry_backoff)))
        self.load_error = ""
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(raw, list):
                    raise ValueError()
                for entry in raw:
                    self._validate_entry(entry)
                    entry.setdefault("checkpoint_received", 0)
                    entry.setdefault("part_hash", _digest(""))
                    entry.setdefault("retry_count", 0)
                    entry.setdefault("group_id", "")
                    entry.setdefault("group_index", 0)
                    entry.setdefault("group_count", 0)
                    entry.setdefault("group_label", "")
                    entry.setdefault("install_mode", "download_only")
                    entry.setdefault("install_state", "download_only")
                    entry.setdefault("install_error", "")
                    entry.setdefault("install_metadata", {})
                    saved_url = entry.get("saved_url")
                    if saved_url:
                        self._urls[entry["id"]] = saved_url
                    if entry["id"] in self._entries:
                        raise ValueError()
                    if entry["status"] in ("downloading", "pausing", "retrying", "queued"):
                        entry["status"] = "paused"
                    if entry["install_state"] == "installing":
                        entry["install_state"] = "awaiting_review"
                        entry["install_error"] = "Installation was interrupted; review and retry."
                    if entry["status"] in ("paused", "failed"):
                        part = self._part(entry)
                        dest = Path(entry["destination"])
                        try:
                            part_exists = os.path.lexists(part)
                            dest_exists = os.path.lexists(dest)
                            if part_exists:
                                self._verify_checkpoint(entry, part)
                            if dest_exists:
                                self._check_part(entry, dest.lstat())
                                if part_exists:
                                    raise DownloadError("The destination appeared before this download resumed.")
                                entry["status"] = "completed"
                            elif not part_exists:
                                raise DownloadError("The partial file is missing.")
                        except (OSError, DownloadError) as exc:
                            entry["status"] = "failed"
                            entry["error"] = str(exc)
                    self._entries[entry["id"]] = entry
                grouped = {}
                for entry in self._entries.values():
                    if entry.get("group_id"):
                        grouped.setdefault(entry["group_id"], []).append(entry)
                for members in grouped.values():
                    counts = {entry["group_count"] for entry in members}
                    indexes = [entry["group_index"] for entry in members]
                    install_details = {
                        (
                            entry.get("install_mode", "download_only"),
                            tuple(sorted(entry.get("install_metadata", {}).items())),
                        )
                        for entry in members
                    }
                    if (
                        len(counts) != 1 or len(indexes) != len(set(indexes))
                        or len(install_details) != 1
                    ):
                        raise ValueError()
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
        if entry["status"] not in (
            "downloading", "pausing", "retrying", "queued", "paused", "failed",
            "completed", "cancelled",
        ):
            raise ValueError()
        if not re.fullmatch(r"[0-9a-f]{64}", entry["url_hash"]):
            raise ValueError()
        if not re.fullmatch(r"(?:[0-9a-f]{64})?", entry["etag_hash"]):
            raise ValueError()
        if any(type(entry[k]) is not int or entry[k] < 0 for k in ("dev", "ino", "received", "total")):
            raise ValueError()
        if "checkpoint_received" in entry and (
            type(entry["checkpoint_received"]) is not int or entry["checkpoint_received"] < 0
        ):
            raise ValueError()
        if "retry_count" in entry and (
            type(entry["retry_count"]) is not int or not 0 <= entry["retry_count"] <= 100
        ):
            raise ValueError()
        if "part_hash" in entry and not re.fullmatch(r"[0-9a-f]{64}", entry["part_hash"]):
            raise ValueError()
        if "saved_url" in entry and (
            not isinstance(entry["saved_url"], str)
            or not _safe_to_persist_url(entry["saved_url"])
            or _digest(entry["saved_url"]) != entry["url_hash"]
        ):
            raise ValueError()
        if "group_id" in entry and entry["group_id"] and not re.fullmatch(
            r"[0-9a-f]{32}", entry["group_id"]
        ):
            raise ValueError()
        for key in ("group_index", "group_count"):
            if key in entry and (
                type(entry[key]) is not int or entry[key] < 0
                or (key == "group_count" and entry[key] > 100)
            ):
                raise ValueError()
        if entry.get("group_id"):
            if not 1 <= entry.get("group_index", 0) <= entry.get("group_count", 0):
                raise ValueError()
        elif entry.get("group_index", 0) or entry.get("group_count", 0):
            raise ValueError()
        if not isinstance(entry.get("group_label", ""), str) or len(entry.get("group_label", "")) > 128:
            raise ValueError()
        if entry.get("install_mode", "download_only") not in (
            "download_only", "review", "automatic",
        ):
            raise ValueError()
        if entry.get("install_state", "download_only") not in (
            "download_only", "awaiting_review", "installing", "installed",
        ):
            raise ValueError()
        if not isinstance(entry.get("install_error", ""), str) or len(
            entry.get("install_error", "")
        ) > 1000:
            raise ValueError()
        metadata = entry.get("install_metadata", {})
        if not isinstance(metadata, dict) or any(
            not isinstance(key, str) or not isinstance(value, str) or len(key) > 64 or len(value) > 512
            for key, value in metadata.items()
        ) or set(metadata) - {
            "name", "author", "version", "description", "game_id", "mod_type",
            "catalogue_id", "source_url",
        }:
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
                          "dev", "ino", "received", "total", "checkpoint_received",
                          "part_hash", "retry_count", "group_id", "group_index",
                          "group_count", "group_label", "install_mode", "install_state",
                          "install_error", "install_metadata")
                records = []
                for entry in self._entries.values():
                    record = {key: entry[key] for key in fields}
                    saved_url = entry.get("saved_url")
                    if saved_url and _safe_to_persist_url(saved_url) and _digest(saved_url) == entry["url_hash"]:
                        record["saved_url"] = saved_url
                    records.append(record)
                json.dump(records, fh)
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

    def stage_completed(self, entry_id: str, directory: str) -> Path:
        """Copy a completed download to a private staging directory after verifying its checkpoint."""
        with self._lock:
            entry = dict(self._entries[entry_id])
        if entry["status"] != "completed":
            raise DownloadError("The download has not completed.")
        destination = Path(entry["destination"])
        size = entry.get("checkpoint_received", 0)
        if not size or entry.get("received") != size or entry.get("total") != size:
            raise DownloadError("The download has no complete verified checkpoint.")
        target = Path(directory) / destination.name
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        digest = hashlib.sha256()
        with os.fdopen(os.open(destination, flags), "rb") as source:
            before = os.fstat(source.fileno())
            self._check_part(entry, before)
            if before.st_size != size:
                raise DownloadError("The downloaded file was modified.")
            with open(target, "xb") as output:
                remaining = size
                while remaining:
                    chunk = source.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise DownloadError("The downloaded file was truncated.")
                    output.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
            after = os.fstat(source.fileno())
            if (after.st_size != size or digest.hexdigest() != entry["part_hash"]
                    or (before.st_mtime_ns, before.st_ctime_ns) !=
                    (after.st_mtime_ns, after.st_ctime_ns)):
                raise DownloadError("The downloaded file was modified.")
        return target

    def source_host(self, entry_id: str) -> str:
        """Return the source hostname only; never expose saved URL credentials or queries."""
        with self._lock:
            value = self._urls.get(entry_id, "")
        try:
            return (urlsplit(value).hostname or "") if value else ""
        except ValueError:
            return ""

    def add(
        self, url: str, destination: str, *, install_mode: str = "download_only",
        metadata: dict | None = None,
    ) -> str:
        url = _url(url)
        dest = Path(destination).absolute()
        metadata = dict(metadata or {})
        if install_mode not in ("download_only", "review", "automatic"):
            raise DownloadError("Choose a valid download installation mode.")
        if any(
            not isinstance(key, str) or not isinstance(value, str)
            or len(key) > 64 or len(value) > 512
            for key, value in metadata.items()
        ) or set(metadata) - {
            "name", "author", "version", "description", "game_id", "mod_type",
            "catalogue_id", "source_url",
        }:
            raise DownloadError("Download installation details are invalid.")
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
                         url_hash=_digest(url), etag_hash="", dev=0, ino=0, received=0, total=0,
                         checkpoint_received=0, part_hash=_digest(""), retry_count=0,
                         group_id="", group_index=0, group_count=0, group_label="",
                         install_mode=install_mode,
                         install_state=("awaiting_review" if install_mode != "download_only"
                                        else "download_only"),
                         install_error="", install_metadata=metadata)
            if _safe_to_persist_url(url):
                entry["saved_url"] = url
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

    def add_group(
        self, parts, *, label: str = "", install_mode: str = "download_only",
        metadata: dict | None = None,
    ) -> str:
        """Create a durable, explicitly user-defined multipart download group.

        ``parts`` is an ordered sequence of ``(url, destination)`` pairs. The
        queue never infers group membership from similar filenames.
        """
        parts = list(parts)
        if len(parts) < 2 or len(parts) > 100:
            raise DownloadError("A multipart group must contain between 2 and 100 parts.")
        if not isinstance(label, str) or len(label) > 128:
            raise DownloadError("Multipart group name is invalid.")
        if install_mode not in ("download_only", "review", "automatic"):
            raise DownloadError("Choose a valid download installation mode.")
        metadata = dict(metadata or {})
        if any(
            not isinstance(key, str) or not isinstance(value, str)
            or len(key) > 64 or len(value) > 512
            for key, value in metadata.items()
        ) or set(metadata) - {
            "name", "author", "version", "description", "game_id", "mod_type",
            "catalogue_id", "source_url",
        }:
            raise DownloadError("Download installation details are invalid.")
        normalized = []
        for url, destination in parts:
            url = _url(url)
            dest = Path(destination).absolute()
            if not dest.name or not dest.parent.is_dir() or os.path.lexists(dest):
                raise DownloadError("Choose distinct destinations in existing folders for every part.")
            normalized.append((url, dest))
        keys = [
            os.path.normcase(os.path.join(os.path.realpath(dest.parent), dest.name))
            for _, dest in normalized
        ]
        if len(set(keys)) != len(keys):
            raise DownloadError("Multipart parts must use distinct destination filenames.")

        with self._lock:
            if self.load_error:
                raise DownloadError(self.load_error)
            if any(
                key == existing
                and entry["status"] not in ("completed", "cancelled")
                for key in keys
                for entry in self._entries.values()
                for existing in (
                    os.path.normcase(os.path.join(
                        os.path.realpath(Path(entry["destination"]).parent),
                        Path(entry["destination"]).name,
                    )),
                )
            ):
                raise DownloadError("A queued download already uses one of those destinations.")

            group_id = uuid.uuid4().hex
            created = []
            try:
                for index, (url, dest) in enumerate(normalized, start=1):
                    entry = dict(
                        id=uuid.uuid4().hex, destination=str(dest), status="paused",
                        url_hash=_digest(url), etag_hash="", dev=0, ino=0, received=0,
                        total=0, checkpoint_received=0, part_hash=_digest(""),
                        retry_count=0, group_id=group_id, group_index=index,
                        group_count=len(normalized), group_label=label,
                        install_mode=install_mode,
                        install_state=("awaiting_review" if install_mode != "download_only"
                                       else "download_only"),
                        install_error="", install_metadata=metadata,
                    )
                    part = self._part(entry)
                    fd = os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    try:
                        st = os.fstat(fd)
                        entry.update(dev=st.st_dev, ino=st.st_ino)
                    finally:
                        os.close(fd)
                    if _safe_to_persist_url(url):
                        entry["saved_url"] = url
                    self._entries[entry["id"]] = entry
                    self._urls[entry["id"]] = url
                    created.append((entry, part))
                self._save()
            except Exception:
                for entry, part in created:
                    self._entries.pop(entry["id"], None)
                    self._urls.pop(entry["id"], None)
                    part.unlink(missing_ok=True)
                raise
            return group_id

    def group_entries(self, entry_ids, *, label: str = "") -> str:
        """Manually group existing queue parts without filename-based guessing."""
        entry_ids = list(dict.fromkeys(entry_ids))
        if len(entry_ids) < 2 or len(entry_ids) > 100:
            raise DownloadError("Select between 2 and 100 downloads to create a multipart group.")
        if not isinstance(label, str) or len(label) > 128:
            raise DownloadError("Multipart group name is invalid.")
        with self._lock:
            entries = []
            for entry_id in entry_ids:
                entry = self._entries.get(entry_id)
                if entry is None:
                    raise DownloadError("A selected download is no longer in the queue.")
                if entry.get("group_id"):
                    raise DownloadError("A selected download already belongs to a multipart group.")
                if entry.get("install_state") in ("installing", "installed"):
                    raise DownloadError("An installed or installing download cannot be regrouped.")
                if entry["status"] not in ("paused", "failed", "completed", "queued"):
                    raise DownloadError("Pause selected downloads before grouping them.")
                entries.append(entry)
            if len({
                (entry.get("install_mode", "download_only"),
                 tuple(sorted(entry.get("install_metadata", {}).items())))
                for entry in entries
            }) != 1:
                raise DownloadError(
                    "Selected parts must share the same installation preference and details."
                )
            previous = [
                (entry, entry.get("group_id", ""), entry.get("group_index", 0),
                 entry.get("group_count", 0), entry.get("group_label", ""),
                 entry.get("install_error", ""))
                for entry in entries
            ]
            group_id = uuid.uuid4().hex
            for index, entry in enumerate(entries, start=1):
                entry.update(
                    group_id=group_id, group_index=index,
                    group_count=len(entries), group_label=label,
                    install_error="",
                )
            try:
                self._save()
            except Exception:
                for entry, old_id, old_index, old_count, old_label, old_error in previous:
                    entry.update(
                        group_id=old_id, group_index=old_index,
                        group_count=old_count, group_label=old_label,
                        install_error=old_error,
                    )
                raise
            return group_id

    def groups(self):
        """Return grouped parts with aggregate status and byte progress."""
        with self._lock:
            grouped = {}
            for entry in self._entries.values():
                group_id = entry.get("group_id")
                if not group_id:
                    continue
                grouped.setdefault(group_id, []).append(dict(entry))
            result = []
            for group_id, entries in grouped.items():
                entries.sort(key=lambda item: item["group_index"])
                count = max((item["group_count"] for item in entries), default=0)
                present = {item["group_index"] for item in entries}
                missing = [index for index in range(1, count + 1) if index not in present]
                statuses = [item["status"] for item in entries]
                if missing:
                    status = "incomplete"
                elif all(value == "completed" for value in statuses):
                    status = "completed"
                elif any(value in ("downloading", "pausing", "retrying") for value in statuses):
                    status = "downloading"
                elif any(value == "failed" for value in statuses):
                    status = "failed"
                elif any(value == "cancelled" for value in statuses) and all(
                    value in ("completed", "cancelled") for value in statuses
                ):
                    status = "cancelled"
                elif all(value == "cancelled" for value in statuses):
                    status = "cancelled"
                else:
                    status = "paused"
                result.append({
                    "id": group_id, "label": entries[0].get("group_label") or
                    f"Multipart download ({count} parts)", "entries": entries,
                    "count": count, "missing_parts": missing, "status": status,
                    "received": sum(item["received"] for item in entries),
                    "total": sum(item["total"] for item in entries),
                })
            return result

    def _group_entry_ids_locked(self, group_id):
        entries = [
            entry for entry in self._entries.values()
            if entry.get("group_id") == group_id
        ]
        if not entries:
            raise DownloadError("Multipart group is no longer in the queue.")
        return [entry["id"] for entry in sorted(entries, key=lambda item: item["group_index"])]

    def start_group(self, group_id):
        with self._lock:
            entry_ids = self._group_entry_ids_locked(group_id)
        for entry_id in entry_ids:
            entry = self._entries[entry_id]
            if entry["status"] in ("paused", "failed", "queued"):
                self.start(entry_id)

    def resume_group(self, group_id):
        """Resume or queue every paused/failed part in a group."""
        self.start_group(group_id)

    def pause_group(self, group_id):
        with self._lock:
            entry_ids = self._group_entry_ids_locked(group_id)
        for entry_id in entry_ids:
            if self._entries[entry_id]["status"] not in ("completed", "cancelled"):
                self.pause(entry_id)

    def cancel_group(self, group_id):
        """Cancel unfinished parts without deleting successfully downloaded parts."""
        with self._lock:
            entry_ids = self._group_entry_ids_locked(group_id)
            running = []
            for entry_id in entry_ids:
                entry = self._entries[entry_id]
                if entry["status"] in ("completed", "cancelled"):
                    continue
                stop = self._stops.get(entry_id)
                if stop is not None:
                    entry["status"] = "pausing"
                    stop.set()
                    running.append(entry_id)
                elif entry["status"] == "queued":
                    entry["status"] = "paused"
            self._save()
        deadline = time.monotonic() + 35
        for entry_id in running:
            while time.monotonic() < deadline:
                with self._lock:
                    if entry_id not in self._stops:
                        break
                time.sleep(0.01)
        with self._lock:
            if any(entry_id in self._stops for entry_id in running):
                raise DownloadError("Wait for active parts to stop before cancelling the group.")
        for entry_id in entry_ids:
            entry = self._entries[entry_id]
            if entry["status"] in ("completed", "cancelled"):
                continue
            self.cancel(entry_id)

    def stage_group_completed(self, group_id: str, directory: str) -> list[Path]:
        """Stage every verified group member only after all required parts complete."""
        groups = {group["id"]: group for group in self.groups()}
        group = groups.get(group_id)
        if group is None or group["status"] != "completed":
            missing = group.get("missing_parts", []) if group else []
            detail = f" Missing part numbers: {', '.join(map(str, missing))}." if missing else ""
            raise DownloadError("Multipart archive is incomplete; no parts were staged." + detail)
        return [
            self.stage_completed(entry["id"], directory)
            for entry in group["entries"]
        ]

    def claim_install(self, entry_id: str, *, automatic: bool = False) -> bool:
        """Atomically claim installation; recovery converts interrupted claims to review."""
        with self._lock:
            entry = self._entries[entry_id]
            if entry["status"] != "completed":
                return False
            if entry.get("group_id"):
                summary = next(
                    (group for group in self.groups() if group["id"] == entry["group_id"]),
                    None,
                )
                if summary is None or summary["status"] != "completed":
                    return False
            if entry.get("install_state") in ("installing", "installed"):
                return False
            if automatic and entry.get("install_mode") != "automatic":
                return False
            previous = entry.get("install_state", "awaiting_review")
            entry["install_state"] = "installing"
            entry["install_error"] = ""
            try:
                self._save()
            except Exception:
                entry["install_state"] = previous
                raise
            return True

    def set_installation_state(self, entry_id: str, state: str, error: str = "") -> None:
        if state not in ("download_only", "awaiting_review", "installing", "installed"):
            raise DownloadError("Invalid installation state.")
        if not isinstance(error, str):
            error = ""
        with self._lock:
            entry = self._entries[entry_id]
            previous = (entry.get("install_state"), entry.get("install_error", ""))
            entry["install_state"] = state
            entry["install_error"] = error[:1000]
            try:
                self._save()
            except Exception:
                entry["install_state"], entry["install_error"] = previous
                raise

    def set_group_installation_state(self, group_id: str, state: str, error: str = "") -> None:
        if state not in ("download_only", "awaiting_review", "installing", "installed"):
            raise DownloadError("Invalid installation state.")
        with self._lock:
            entry_ids = self._group_entry_ids_locked(group_id)
            previous = [
                (self._entries[entry_id].get("install_state"),
                 self._entries[entry_id].get("install_error", ""))
                for entry_id in entry_ids
            ]
            for entry_id in entry_ids:
                entry = self._entries[entry_id]
                entry["install_state"] = state
                entry["install_error"] = error[:1000] if isinstance(error, str) else ""
            try:
                self._save()
            except Exception:
                for entry_id, values in zip(entry_ids, previous):
                    self._entries[entry_id]["install_state"], self._entries[entry_id]["install_error"] = values
                raise

    def start(self, entry_id: str, url: str | None = None):
        with self._lock:
            entry = self._entries[entry_id]
            if entry["status"] not in ("paused", "failed", "queued"):
                raise DownloadError("This download cannot be resumed.")
            url = _url(url if url is not None else self._urls.get(entry_id, ""))
            if _digest(url) != entry["url_hash"]:
                raise DownloadError("The URL does not match the original download.")
            self._urls[entry_id] = url
            if _safe_to_persist_url(url):
                entry["saved_url"] = url
            else:
                entry.pop("saved_url", None)
            entry["retry_count"] = 0
            if len(self._stops) >= self._max_concurrent:
                entry["status"] = "queued"
                try:
                    self._save()
                except Exception:
                    entry["status"] = "failed"
                    raise
                return
            self._launch_locked(entry_id, url)

    def _launch_locked(self, entry_id: str, url: str) -> None:
        entry = self._entries[entry_id]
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
        threading.Thread(
            target=self._run, args=(entry_id, url, stop),
            name=f"download-{entry_id[:8]}", daemon=True,
        ).start()

    def configure(self, *, max_concurrent=None, retry_limit=None) -> None:
        """Update bounded queue policy and start eligible queued entries."""
        with self._lock:
            if max_concurrent is not None:
                self._max_concurrent = max(1, min(8, int(max_concurrent)))
            if retry_limit is not None:
                self._retry_limit = max(0, min(5, int(retry_limit)))
            self._start_queued_locked()
            self._save()

    def _start_queued_locked(self) -> None:
        for entry in self._entries.values():
            if len(self._stops) >= self._max_concurrent:
                break
            if entry["status"] != "queued":
                continue
            url = self._urls.get(entry["id"], "")
            if url and _digest(url) == entry["url_hash"]:
                self._launch_locked(entry["id"], url)

    def pause_all(self) -> None:
        with self._lock:
            for entry_id, entry in self._entries.items():
                if entry["status"] == "queued":
                    entry["status"] = "paused"
                elif entry_id in self._stops:
                    entry["status"] = "pausing"
                    self._stops[entry_id].set()
            self._save()

    def resume_all(self) -> int:
        started = 0
        with self._lock:
            for entry in self._entries.values():
                if entry["status"] not in ("paused", "failed"):
                    continue
                url = self._urls.get(entry["id"], "")
                if not url or _digest(url) != entry["url_hash"]:
                    continue
                entry["retry_count"] = 0
                if len(self._stops) < self._max_concurrent:
                    self._launch_locked(entry["id"], url)
                else:
                    entry["status"] = "queued"
                started += 1
            self._save()
        return started

    def needs_url(self, entry_id):
        with self._lock:
            return entry_id not in self._urls

    def replace_source(self, entry_id: str, url: str) -> None:
        """Set a refreshed URL and safely restart the partial from byte zero."""
        url = _url(url)
        with self._lock:
            entry = self._entries[entry_id]
            if entry["status"] not in ("paused", "failed"):
                raise DownloadError("Pause the download and wait before changing its source.")
            part = self._part(entry)
            flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(part, flags)
            try:
                st = os.fstat(fd)
                self._check_part(entry, st)
                os.ftruncate(fd, 0)
                os.fsync(fd)
            finally:
                os.close(fd)
            entry.update(
                url_hash=_digest(url), etag_hash="", received=0, total=0,
                checkpoint_received=0, part_hash=_digest(""), status="paused",
            )
            entry.pop("error", None)
            if _safe_to_persist_url(url):
                entry["saved_url"] = url
            else:
                entry.pop("saved_url", None)
            self._urls[entry_id] = url
            self._save()

    def move(self, entry_id: str, offset: int) -> None:
        """Persistently move an entry by a relative queue position."""
        with self._lock:
            entries = list(self._entries.items())
            index = next((i for i, (key, _entry) in enumerate(entries) if key == entry_id), None)
            if index is None:
                raise DownloadError("Download is no longer in the queue.")
            target = max(0, min(len(entries) - 1, index + int(offset)))
            if target == index:
                return
            item = entries.pop(index)
            entries.insert(target, item)
            self._entries = dict(entries)
            self._save()

    @classmethod
    def _verify_checkpoint(cls, entry, part: Path) -> None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(part, flags)
        with os.fdopen(fd, "rb") as source:
            st = os.fstat(source.fileno())
            cls._check_part(entry, st)
            size = entry.get("checkpoint_received", 0)
            if st.st_size < size or _file_digest(source, size) != entry.get("part_hash", _digest("")):
                raise DownloadError("The partial file was modified. Refresh its source to restart safely.")

    def pause(self, entry_id):
        with self._lock:
            if self._entries[entry_id]["status"] == "queued":
                self._entries[entry_id]["status"] = "paused"
                self._save()
            elif entry_id in self._stops:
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
            entry.pop("saved_url", None)
            self._save()
            self._start_queued_locked()

    @staticmethod
    def _retry_delay(exc, retry_number: int, backoff: float):
        """Return a bounded delay for transient transport/server failures only."""
        retry_after = None
        if isinstance(exc, requests.HTTPError):
            response = exc.response
            status = getattr(response, "status_code", None)
            if status not in (408, 425, 429, 500, 502, 503, 504):
                return None
            value = (getattr(response, "headers", {}) or {}).get("Retry-After", "")
            try:
                retry_after = float(value)
            except (TypeError, ValueError):
                try:
                    date = parsedate_to_datetime(value)
                    retry_after = max(0.0, date.timestamp() - time.time())
                except (TypeError, ValueError, OverflowError):
                    retry_after = None
        elif isinstance(exc, (
            requests.Timeout, requests.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
        )):
            pass
        else:
            return None
        return min(300.0, max(backoff * (2 ** (retry_number - 1)), retry_after or 0.0))

    def _transfer_with_retries(self, entry, url, stop):
        for retry_number in range(self._retry_limit + 1):
            try:
                self._transfer(entry, url, stop)
                return
            except Exception as exc:
                delay = self._retry_delay(exc, retry_number + 1, self._retry_backoff)
                if delay is None or retry_number >= self._retry_limit or stop.is_set():
                    raise
                with self._lock:
                    entry["status"] = "retrying"
                    entry["retry_count"] = retry_number + 1
                    entry["error"] = (
                        f"Temporary network/server error; retry "
                        f"{retry_number + 1}/{self._retry_limit} in {delay:g}s."
                    )
                    self._save()
                if stop.wait(delay):
                    raise DownloadError("Paused during automatic retry.")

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
            self._transfer_with_retries(entry, url, stop)
            with self._lock:
                entry["status"] = "completed"
                entry["speed_bps"] = 0.0
                entry["eta_seconds"] = None
                self._urls.pop(entry_id, None)
                entry.pop("saved_url", None)
        except Exception as exc:
            with self._lock:
                entry["status"] = "paused" if stop.is_set() else "failed"
                entry["received"] = entry.get("checkpoint_received", 0)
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
                entry["speed_bps"] = 0.0
                entry["eta_seconds"] = None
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
                self._start_queued_locked()

    def _transfer(self, entry, url, stop):
        part = self._part(entry)
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(part, flags)
        with os.fdopen(fd, "r+b") as output:
            self._check_part(entry, os.fstat(output.fileno()))
            checkpoint = entry.get("checkpoint_received", 0)
            if _file_digest(output, checkpoint) != entry.get("part_hash", _digest("")):
                raise DownloadError("The partial file was modified. Refresh its source to restart safely.")
            if os.fstat(output.fileno()).st_size < checkpoint:
                raise DownloadError("The partial file was truncated. Refresh its source to restart safely.")
            if os.fstat(output.fileno()).st_size > checkpoint:
                output.truncate(checkpoint)
                output.flush()
                os.fsync(output.fileno())
            offset = checkpoint if entry["etag_hash"] else 0
            if not entry["etag_hash"]:
                output.truncate(0)
            output.seek(offset)
            digest = hashlib.sha256()
            if offset:
                output.seek(0)
                for chunk in iter(lambda: output.read(1024 * 1024), b""):
                    digest.update(chunk)
                output.seek(offset)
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
                    digest = hashlib.sha256()
                    with self._lock:
                        entry.update(
                            etag_hash=_digest(etag) if etag else "", total=total, received=0,
                            checkpoint_received=0, part_hash=_digest(""),
                        )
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
                rate_started = time.monotonic()
                rate_received = received
                try:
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
                        digest.update(chunk)
                        with self._lock:
                            entry["received"], entry["total"] = received, total
                            elapsed = time.monotonic() - rate_started
                            if elapsed >= 0.25:
                                speed = max(0.0, (received - rate_received) / elapsed)
                                entry["speed_bps"] = speed
                                entry["eta_seconds"] = (
                                    (total - received) / speed
                                    if total > received and speed > 0 else None
                                )
                                rate_started = time.monotonic()
                                rate_received = received
                        if received - entry.get("checkpoint_received", 0) >= 1024 * 1024:
                            output.flush()
                            os.fsync(output.fileno())
                            with self._lock:
                                entry["checkpoint_received"] = received
                                entry["part_hash"] = digest.hexdigest()
                                self._save()
                except Exception:
                    output.flush()
                    os.fsync(output.fileno())
                    if _file_digest(output, received) == digest.hexdigest():
                        with self._lock:
                            entry["checkpoint_received"] = received
                            entry["part_hash"] = digest.hexdigest()
                            self._save()
                    raise
                output.flush()
                os.fsync(output.fileno())
                if stop.is_set():
                    raise DownloadError("Paused.")
                if not received or (total and received != total):
                    raise DownloadError("Incomplete download.")
                if _file_digest(output, received) != digest.hexdigest():
                    raise DownloadError("The partial file changed during download; it was not published.")
                with self._lock:
                    entry["checkpoint_received"] = received
                    entry["part_hash"] = digest.hexdigest()
                    self._save()
                output.seek(received)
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
        self._check_part(entry, published.lstat())
        self._check_part(entry, part.lstat())
        part.unlink()

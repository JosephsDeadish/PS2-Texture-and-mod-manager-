"""Download utilities for PS2 Mod Manager.

Downloads files over HTTPS with progress callbacks.
No copyrighted content is fetched — only metadata/thumbnails from
open public APIs (GameTDB, GitHub, etc.) or user-provided URLs.
"""

import logging
import json
import os
import re
import stat
import shutil
import tempfile
import threading
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

# Common User-Agent header used across all requests from this module
_USER_AGENT = "PS2ModManager/1.0 (+https://github.com/JosephsDeadish/PS2-Texture-and-mod-manager-)"
_GITHUB_HEADERS = {
    "Accept": "application/vnd.github.v3+json",
    "User-Agent": _USER_AGENT,
}
_destination_lock = threading.Lock()
_reserved_destinations = set()


class DownloadError(Exception):
    pass


def convert_share_url(url: str) -> str:
    """Convert common share links (Google Drive/Dropbox/GitHub blob) into direct-download URLs.

    This helper performs only local string conversions (no network requests).
    Unsupported or already-direct URLs are returned unchanged.
    """
    if not url:
        return url

    try:
        parsed = urllib.parse.urlparse(url)
    except Exception as exc:
        logger.warning("Failed to inspect share URL (%s)", type(exc).__name__)
        return url

    netloc = parsed.netloc.lower()
    path = parsed.path
    query = urllib.parse.parse_qs(parsed.query)
    query = {k: list(v) for k, v in query.items()}

    # Google Drive: https://drive.google.com/file/d/<id>/view
    if netloc in ("drive.google.com", "www.drive.google.com"):
        m = re.search(r"/file/d/([^/]+)", path)
        if m:
            file_id = m.group(1)
            return f"https://drive.google.com/uc?export=download&id={file_id}"
        # drive.google.com/open?id=<id>
        if "open" in path and "id" in query:
            return f"https://drive.google.com/uc?export=download&id={query['id'][0]}"
        # drive.google.com/uc?id=<id>
        if "uc" in path and "id" in query:
            file_id = query["id"][0]
            return f"https://drive.google.com/uc?export=download&id={file_id}"

    # Dropbox share links: add dl=1 for direct download
    if netloc in ("dropbox.com", "www.dropbox.com"):
        query["dl"] = ["1"]
        new_query = urllib.parse.urlencode(query, doseq=True)
        return parsed._replace(query=new_query).geturl()

    # GitHub blob links: convert to raw.githubusercontent.com
    if netloc == "github.com":
        parts = [p for p in path.strip("/").split("/") if p]
        if len(parts) >= 5 and parts[2] == "blob":
            owner, repo, _blob, branch = parts[:4]
            rest = "/".join(parts[4:])
            return f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{rest}"

    return url


def _looks_like_html(chunk: bytes) -> bool:
    """Heuristic check for HTML error pages."""
    if not chunk:
        return False
    sample = chunk[:512].lstrip().lower()
    return (
        sample.startswith(b"<!doctype html")
        or sample.startswith(b"<html")
        or b"<html" in sample
        or b"<head" in sample
    )


def download_file(
    url: str,
    dest_path: str,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    timeout: int = 30,
    cancel_event: Optional[threading.Event] = None,
) -> str:
    """
    Download *url* to *dest_path*.

    *progress_callback(bytes_received, total_bytes)* is called periodically.
    Returns the destination path on success.
    Raises DownloadError on failure or if another local download owns the
    destination. Existing files are replaced only after a successful download.
    """
    if not isinstance(url, str) or not url.strip():
        raise DownloadError("Invalid download URL")
    url = url.strip()

    try:
        dest = Path(dest_path)
    except (TypeError, ValueError, OSError) as exc:
        raise DownloadError(f"Invalid download destination: {dest_path!r}") from exc
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DownloadError(f"Could not create destination directory: {exc}") from exc

    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise DownloadError(f"Invalid download timeout: {timeout!r}")

    try:
        parsed = urllib.parse.urlparse(url)
    except (TypeError, ValueError):
        raise DownloadError("Invalid download URL") from None
    if parsed.scheme not in ("http", "https"):
        raise DownloadError("Only http/https URLs are supported")
    if not parsed.netloc:
        raise DownloadError("Download URL must include a host")
    if cancel_event is None and progress_callback is not None:
        candidate_event = getattr(progress_callback, "_cancel_event", None)
        if callable(getattr(candidate_event, "is_set", None)):
            cancel_event = candidate_event
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadError("Download cancelled")

    # os.replace replaces the final directory entry, not a symlink's target.
    destination_key = os.path.normcase(
        os.path.join(os.path.realpath(dest.parent), dest.name)
    )
    with _destination_lock:
        if destination_key in _reserved_destinations:
            raise DownloadError(
                f"A download to {dest} is already in progress; wait for it to finish."
            )
        _reserved_destinations.add(destination_key)

    staging_path: Optional[Path] = None
    staging_identity = None

    def _remove_partial_file() -> None:
        if staging_path is not None:
            try:
                staged = staging_path.lstat()
                if (
                    staging_identity is None
                    or not stat.S_ISREG(staged.st_mode)
                    or (staged.st_dev, staged.st_ino) != staging_identity
                ):
                    logger.warning(
                        "Download staging path changed; leaving replacement in place: %s",
                        staging_path,
                    )
                    return
                staging_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                logger.warning("Could not remove staging download %s: %s", staging_path, cleanup_exc)
    try:
        with requests.get(
            url,
            stream=True,
            timeout=timeout,
            headers={"User-Agent": _USER_AGENT},
            allow_redirects=True,
        ) as resp:
            resp.raise_for_status()
            # Detect HTML error pages masquerading as successful responses —
            # e.g. login walls or CDN error pages that return 200 OK with HTML.
            content_type = resp.headers.get("Content-Type", "").lower()
            content_disp = resp.headers.get("Content-Disposition", "").lower()
            has_attachment = "attachment" in content_disp
            response_headers = {
                str(key).lower(): str(value).lower()
                for key, value in resp.headers.items()
            }
            if (
                resp.status_code == 206
                or "content-range" in response_headers
                or response_headers.get("content-type", "").startswith("multipart/byteranges")
            ):
                raise DownloadError(
                    "Server returned only part of the file although a complete download "
                    "was requested. The existing destination was not replaced. "
                    "Retry the original download link or obtain a fresh link from the provider."
                )
            content_length = response_headers.get("content-length", 0)
            try:
                total = int(content_length)
            except (TypeError, ValueError) as exc:
                logger.warning("Invalid Content-Length in download response (%s)", type(exc).__name__)
                total = 0
            if total < 0:
                total = 0
            content_encoding = response_headers.get("content-encoding", "").strip()
            transfer_encoding = response_headers.get("transfer-encoding", "").strip()
            if total and content_encoding in ("", "identity") and not transfer_encoding:
                try:
                    free = shutil.disk_usage(dest.parent).free
                except OSError:
                    pass
                else:
                    if total > free:
                        raise DownloadError(
                            f"Not enough disk space for download: need {total} bytes, "
                            f"only {free} bytes available."
                        )
            received = 0
            try:
                fd, staging_name = tempfile.mkstemp(
                    prefix=f".{dest.name}.",
                    suffix=".part",
                    dir=dest.parent,
                )
            except OSError as exc:
                raise DownloadError(f"Could not create staging file: {exc}") from exc
            staging_path = Path(staging_name)
            try:
                staging_stat = os.fstat(fd)
                staging_identity = (staging_stat.st_dev, staging_stat.st_ino)
            except OSError as exc:
                os.close(fd)
                raise DownloadError(f"Could not inspect staging file: {exc}") from exc
            try:
                staging_file = open(fd, "wb")
            except Exception:
                os.close(fd)
                raise
            with staging_file as f:
                first_chunk = True
                for chunk in resp.iter_content(chunk_size=65536):
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadError("Download cancelled")
                    if not chunk:
                        continue
                    if first_chunk:
                        first_chunk = False
                        if not has_attachment and _looks_like_html(chunk):
                            raise DownloadError(
                                f"Server returned an HTML page instead of a file.\n"
                                "The URL may require a login or the file may no longer be available."
                            )
                    f.write(chunk)
                    received += len(chunk)
                    if progress_callback:
                        progress_callback(received, total)
                f.flush()
                os.fsync(f.fileno())
            if received == 0:
                raise DownloadError(
                    "Server returned an empty response instead of a file."
                )
            if (
                total
                and received != total
                and content_encoding in ("", "identity")
                and not transfer_encoding
            ):
                raise DownloadError(
                    f"Download incomplete: received {received} bytes, expected {total} bytes."
                )
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadError("Download cancelled")
            try:
                staged_path_stat = staging_path.lstat()
            except OSError as exc:
                raise DownloadError("Download staging file was replaced or removed") from exc
            if (
                not stat.S_ISREG(staged_path_stat.st_mode)
                or (staged_path_stat.st_dev, staged_path_stat.st_ino) != staging_identity
            ):
                raise DownloadError("Download staging file was replaced or removed")
            os.replace(staging_path, dest)
            staging_path = None
    except requests.RequestException as exc:
        logger.warning("Download failed (%s)", type(exc).__name__)
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        detail = f"HTTP {status}" if isinstance(status, int) else type(exc).__name__
        raise DownloadError(f"Download failed: {detail}") from None
    except Exception as exc:
        logger.warning("Download failed (%s)", type(exc).__name__)
        if isinstance(exc, DownloadError):
            raise
        raise DownloadError(f"Download failed: {exc}") from exc
    finally:
        try:
            _remove_partial_file()
        finally:
            with _destination_lock:
                _reserved_destinations.discard(destination_key)

    return str(dest)


class AsyncDownloader:
    """Non-blocking downloader that runs in a background thread."""

    def __init__(self):
        self._thread: Optional[threading.Thread] = None
        self._cancel_event = threading.Event()
        self._active_event: Optional[threading.Event] = None
        self._lock = threading.Lock()

    def start(
        self,
        url: str,
        dest_path: str,
        on_progress: Optional[Callable[[int, int], None]] = None,
        on_complete: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
    ):
        """
        Start an asynchronous download in a background thread.

        Cancellation works by setting a threading.Event that is checked inside
        the progress callback.  When set, the callback raises DownloadError
        which propagates up through download_file() and is caught here,
        invoking on_error with a "Download cancelled" message.
        Raises DownloadError if this downloader is already running.
        """
        with self._lock:
            if self._active_event is not None:
                raise DownloadError(
                    "A download is already active; it is already running. "
                    "Wait for it to finish before starting another."
                )
            run_event = threading.Event()
            self._cancel_event = run_event
            self._active_event = run_event

            def _finish_run():
                with self._lock:
                    if self._active_event is run_event:
                        self._active_event = None

            def _run():
                try:
                    def _progress(received, total):
                        if run_event.is_set():
                            raise DownloadError("Download cancelled")
                        if on_progress:
                            on_progress(received, total)
                        if run_event.is_set():
                            raise DownloadError("Download cancelled")

                    setattr(_progress, "_cancel_event", run_event)
                    path = download_file(url, dest_path, _progress)
                    _finish_run()
                    if on_complete:
                        on_complete(path)
                except DownloadError as exc:
                    _finish_run()
                    logger.warning("Async download failed (%s)", type(exc).__name__)
                    if on_error:
                        on_error(str(exc))
                except Exception as exc:
                    _finish_run()
                    logger.warning("Unexpected async download failure (%s)", type(exc).__name__)
                    if on_error:
                        on_error(str(exc))

            thread = threading.Thread(target=_run, daemon=True)
            self._thread = thread
            try:
                thread.start()
            except Exception:
                if self._active_event is run_event:
                    self._active_event = None
                self._thread = None
                raise

    def cancel(self):
        with self._lock:
            cancel_event = self._cancel_event
        cancel_event.set()

    @property
    def running(self) -> bool:
        with self._lock:
            thread = self._thread
        return thread is not None and thread.is_alive()


def normalize_cover_serial(game_id: str) -> str:
    """Return a filename-safe, dashed disc serial, or an empty string."""
    match = re.fullmatch(r"([A-Z]{4})[-_]?([0-9]{5})", game_id.strip().upper())
    return f"{match[1]}-{match[2]}" if match else ""


def fetch_gametdb_art(game_id: str, dest_dir: str, region: str = "EN") -> Optional[str]:
    """
    Download cover art from GameTDB (https://www.gametdb.com) for *game_id*.
    GameTDB provides free cover images; no copyrighted content is transferred
    beyond what is publicly hosted by the service.
    Returns local path or None on failure.
    """
    try:
        serial = normalize_cover_serial(game_id)
        region = {"JP": "JA", "EU": "EN"}.get(region.upper(), region.upper())
        if not serial or region not in ("EN", "US", "JA", "KO", "ZHCN"):
            raise ValueError("Invalid cover serial or region")
        url = f"https://art.gametdb.com/ps2/cover/{region}/{serial.replace('-', '')}.jpg"
        directory = Path(dest_dir)
        directory.mkdir(parents=True, exist_ok=True)
        dest = str(directory / f"{serial}.jpg")
        # Stage beside the destination so failure cannot truncate an existing cover.
        with tempfile.TemporaryDirectory(prefix=".ps2mm_cover_", dir=directory) as staging:
            staged = str(Path(staging) / f"{serial}.jpg")
            download_file(url, staged, timeout=10)
            os.replace(staged, dest)
        return dest
    except DownloadError as exc:
        logger.warning("Failed to fetch GameTDB art for %s: %s", game_id, exc)
        return None
    except Exception as exc:
        logger.warning("Failed to fetch GameTDB art for %s: %s", game_id, exc)
        return None


def xlenore_ps2_cover_url(game_id: str) -> str:
    """Return xlenore/ps2-covers' documented default cover URL for a PS2 serial."""
    serial = normalize_cover_serial(game_id)
    if not serial:
        return ""
    return (
        "https://raw.githubusercontent.com/xlenore/ps2-covers/main/"
        f"covers/default/{serial}.jpg"
    )


def fetch_xlenore_cover_art(game_id: str, dest_dir: str) -> Optional[str]:
    """Fetch a default PS2 cover from the documented xlenore collection URL."""
    serial = normalize_cover_serial(game_id)
    url = xlenore_ps2_cover_url(serial)
    if not serial or not url:
        return None
    try:
        directory = Path(dest_dir)
        directory.mkdir(parents=True, exist_ok=True)
        destination = directory / f"{serial}.jpg"
        with tempfile.TemporaryDirectory(prefix=".ps2mm_cover_", dir=directory) as staging:
            staged = Path(staging) / f"{serial}.jpg"
            download_file(url, str(staged), timeout=15)
            from PIL import Image
            with Image.open(staged) as image:
                if image.format != "JPEG":
                    raise DownloadError("The xlenore cover response was not a JPEG image.")
                image.verify()
            os.replace(staged, destination)
        return str(destination)
    except Exception as exc:
        logger.warning("Failed to fetch xlenore cover art for %s: %s", serial, exc)
        return None


def fetch_cover_art(game_id: str, dest_dir: str, region: str = "EN") -> Optional[str]:
    """Try GameTDB first, then xlenore's documented default-cover collection."""
    result = fetch_gametdb_art(game_id, dest_dir, region)
    if result:
        return result
    return fetch_xlenore_cover_art(game_id, dest_dir)


def gametdb_cover_url(serial: str) -> str:
    """Return the GameTDB PS2 cover-art URL for *serial*.

    Infers the correct region code from the serial prefix so callers do not
    need to know the region:

    * ``SLUS`` / ``SCUS`` / ``SLCD`` / ``SCCD`` → ``US``
    * ``SLES`` / ``SCES`` / ``SLEH`` / ``SCEH`` / ``SLED`` / ``SCED`` → ``EN``
    * ``SLPS`` / ``SCPS`` / ``SLPM`` / ``SCPM`` / ``SLPD`` / ``SCPD`` → ``JA``
    * ``SLAJ`` / ``SCAJ`` → ``ZHCN``
    * ``SLKA`` / ``SCKA`` → ``KO``
    * Everything else → ``US`` (safe fallback)

    The serial is stripped of hyphens/underscores to match GameTDB's filename
    convention (e.g. ``SLUS21829`` not ``SLUS-21829``).

    Example::

        gametdb_cover_url("SLUS-21829")
        # -> "https://art.gametdb.com/ps2/cover/US/SLUS21829.jpg"
    """
    if not serial:
        return ""
    clean = serial.upper().replace("-", "").replace("_", "")
    prefix = clean[:4]
    if prefix in ("SLUS", "SCUS", "SLCD", "SCCD"):
        region = "US"
    elif prefix in ("SLES", "SCES", "SLEH", "SCEH", "SLED", "SCED"):
        region = "EN"
    elif prefix in ("SLPS", "SCPS", "SLPM", "SCPM", "SLPD", "SCPD"):
        region = "JA"
    elif prefix in ("SLKA", "SCKA"):
        region = "KO"
    elif prefix in ("SLAJ", "SCAJ"):
        region = "ZHCN"
    else:
        region = "US"
    return f"https://art.gametdb.com/ps2/cover/{region}/{clean}.jpg"


# ---------------------------------------------------------------------------
# Online game title lookup (GameTDB)
# ---------------------------------------------------------------------------

def lookup_game_title_online(serial: str, timeout: int = 5) -> str:
    """
    Look up the PS2 game title for *serial* from the GameTDB database.

    Makes a request to the GameTDB website to retrieve the game title for
    serials that are not present in the local ``_KNOWN_SERIALS`` registry.
    GameTDB is a free, community-maintained database (https://www.gametdb.com).

    Returns the game title string, or ``""`` on any error or if not found.
    This function never raises; unexpected errors are logged and suppressed.
    """
    if not serial:
        return ""
    serial_clean = serial.upper().strip()
    try:
        url = f"https://www.gametdb.com/PS2/{serial_clean}"
        resp = requests.get(
            url,
            timeout=timeout,
            headers={"User-Agent": _USER_AGENT},
            allow_redirects=True,
        )
        if resp.status_code != 200:
            logger.warning(
                "Failed to look up GameTDB title for %s: HTTP %s",
                serial_clean,
                resp.status_code,
            )
            return ""
        # Parse game title from HTML (GameTDB page title follows pattern "<title>SERIAL - Game Title | GameTDB</title>")
        import re
        m = re.search(r"<title>\s*[^<\-]+\s*[-–]\s*(.+?)\s*[|]", resp.text)
        if m:
            title = m.group(1).strip()
            # Filter out "GameTDB" itself
            if title and title.lower() not in ("gametdb", "ps2", ""):
                return title
        logger.warning("Failed to parse GameTDB title for %s", serial_clean)
        return ""
    except Exception as exc:
        logger.warning("Failed to look up GameTDB title for %s: %s", serial_clean, exc)
        return ""


# ---------------------------------------------------------------------------
# PCSX2 widescreen PNACH index + download (GitHub)
# ---------------------------------------------------------------------------

# GitHub API endpoint for the maintained PCSX2 patch collection.
_PCSX2_WS_API = (
    "https://api.github.com/repos/PCSX2/pcsx2_patches/contents/patches?per_page=100"
)
# GitHub API endpoint for the PCSX2 community cheat database
_PCSX2_CHEATDB_API = (
    "https://api.github.com/repos/PCSX2/cheatdb/contents"
)

def list_pcsx2_widescreen_patches(timeout: int = 10, *, strict: bool = False) -> List[Dict]:
    """
    Fetch the list of available widescreen PNACH patches from the official
    PCSX2 patch repository (``PCSX2/pcsx2_patches/patches``).

    Returns a list of dicts, each with:
        ``crc``          — 8-char hex game CRC (upper-case)
        ``filename``     — CRC-only or serial-plus-CRC PNACH filename
        ``download_url`` — direct raw download URL

    Returns an empty list on any network error. Unexpected errors are logged
    and suppressed.
    Set *strict* to raise DownloadError instead, distinguishing an unavailable
    index from an empty one. Designed to be called from a background thread.
    """
    try:
        entries = _fetch_pcsx2_patch_entries(timeout)
        result = []
        for entry in entries:
            name = entry["name"]
            crc = _pcsx2_patch_crc(name)
            if crc:
                result.append({
                    "crc": crc,
                    "filename": name,
                    "download_url": entry["download_url"],
                })
        return result
    except Exception as exc:
        logger.warning("Failed to list PCSX2 widescreen patches: %s", exc)
        if strict:
            raise DownloadError(f"Could not fetch patch index: {exc}") from exc
        return []


def download_pcsx2_widescreen_patch(crc: str, dest_dir: str, timeout: int = 15) -> Optional[str]:
    """
    Download the widescreen PNACH patch for *crc* from the PCSX2 GitHub
    repository into *dest_dir*.

    *crc* should be an 8-character hex string (case-insensitive).
    Returns the local file path on success, or ``None`` on failure.
    """
    crc_upper = crc.upper().strip()
    if not re.fullmatch(r"[0-9A-F]{8}", crc_upper):
        raise DownloadError("A patch CRC must contain exactly 8 hexadecimal digits")
    try:
        patch = search_pcsx2_patches_by_crc(crc_upper, timeout=timeout, strict=True)
        if patch is None:
            return None
        dest = str(Path(dest_dir) / f"{crc_upper}.pnach")
        download_file(patch["download_url"], dest, timeout=timeout)
        return dest
    except DownloadError as exc:
        logger.warning("Failed to download PCSX2 widescreen patch %s: %s", crc_upper, exc)
        return None


def search_pcsx2_patches_by_crc(
    crc: str,
    timeout: int = 10,
    *,
    strict: bool = False,
) -> Optional[Dict]:
    """
    Check whether a widescreen PNACH exists in the PCSX2 GitHub repository
    for the given 8-digit CRC.

    Returns a dict ``{"crc": ..., "filename": ..., "download_url": ...}``
    if found, or ``None`` if the index confirms no matching CRC. Unexpected
    errors are logged and suppressed unless *strict* is set.
    """
    crc_upper = crc.upper().strip()
    if not re.fullmatch(r"[0-9A-F]{8}", crc_upper):
        if strict:
            raise DownloadError("A patch CRC must contain exactly 8 hexadecimal digits")
        return None
    try:
        matches = [
            item for item in list_pcsx2_widescreen_patches(timeout=timeout, strict=True)
            if item["crc"] == crc_upper
        ]
        if not matches:
            return None
        return min(
            matches,
            key=lambda item: (
                item["filename"].upper() != f"{crc_upper}.PNACH",
                item["filename"].casefold(),
            ),
        )
    except Exception as exc:
        logger.warning("Failed to check PCSX2 patch for %s: %s", crc_upper, exc)
        if strict:
            raise DownloadError(f"Could not check CRC {crc_upper}: {exc}") from exc
        return None


def _pcsx2_patch_crc(filename: str) -> str:
    from src.core.pnach import extract_game_crc

    return extract_game_crc(filename)


def _fetch_pcsx2_patch_entries(timeout: int) -> List[Dict[str, str]]:
    """Fetch and validate all PNACH entries, following GitHub directory pages."""
    url = _PCSX2_WS_API
    entries: List[Dict[str, str]] = []
    seen_urls = set()
    while url:
        if url in seen_urls:
            raise DownloadError("GitHub returned a repeated patch-index page")
        seen_urls.add(url)
        resp = requests.get(url, timeout=timeout, headers=_GITHUB_HEADERS)
        if resp.status_code != 200:
            if resp.status_code in (403, 429):
                headers = getattr(resp, "headers", {})
                limited = isinstance(headers, Mapping) and str(
                    headers.get("X-RateLimit-Remaining", "")
                ) == "0"
                reason = "The GitHub rate limit was reached." if limited else (
                    "The request was denied by GitHub or the network."
                )
                raise DownloadError(
                    f"GitHub returned HTTP {resp.status_code}. {reason} "
                    "Try again later or import a local PNACH collection; "
                    "existing local cheats remain available."
                )
            raise DownloadError(f"GitHub returned HTTP {resp.status_code}")
        page = resp.json()
        if not isinstance(page, list):
            raise DownloadError("GitHub returned an invalid patch index")
        for entry in page:
            if not isinstance(entry, dict):
                raise DownloadError("GitHub returned an invalid patch entry")
            name = entry.get("name")
            if not isinstance(name, str) or not name.lower().endswith(".pnach"):
                continue
            crc = _pcsx2_patch_crc(name)
            download_url = entry.get("download_url")
            if not crc or not isinstance(download_url, str):
                continue
            parsed = urllib.parse.urlparse(download_url)
            if (
                parsed.scheme != "https"
                or parsed.hostname != "raw.githubusercontent.com"
                or not parsed.path.startswith("/PCSX2/pcsx2_patches/")
            ):
                raise DownloadError("GitHub returned an unexpected patch download URL")
            entries.append({"name": name, "download_url": download_url})
        headers = getattr(resp, "headers", {})
        link_header = headers.get("Link", "") if isinstance(headers, Mapping) else ""
        if not isinstance(link_header, str):
            link_header = ""
        next_url = ""
        for link in link_header.split(","):
            if 'rel="next"' in link:
                match = re.search(r"<([^>]+)>", link)
                if match:
                    next_url = match.group(1)
                    break
        if next_url:
            parsed_next = urllib.parse.urlparse(next_url)
            if (
                parsed_next.scheme != "https"
                or parsed_next.hostname != "api.github.com"
                or parsed_next.path != "/repos/PCSX2/pcsx2_patches/contents/patches"
            ):
                raise DownloadError("GitHub returned an unexpected patch-index page URL")
        url = next_url
    return entries


# ---------------------------------------------------------------------------
# MediaFire URL resolver
# ---------------------------------------------------------------------------

#: Regex matching a MediaFire file-page URL.
_MEDIAFIRE_FILE_RE = re.compile(
    r"https?://(?:www\.)?mediafire\.com/file/[^\s\"'<>]+",
    re.IGNORECASE,
)

#: Regex matching the direct-download href found inside MediaFire HTML pages.
_MEDIAFIRE_DL_RE = re.compile(
    r'href="(https?://download\d*\.mediafire\.com/[^"]+)"',
    re.IGNORECASE,
)


def resolve_mediafire_url(page_url: str, timeout: int = 15) -> Optional[str]:
    """Resolve a MediaFire *file* page URL to a direct HTTPS download URL.

    MediaFire file-page URLs look like::

        https://www.mediafire.com/file/<key>/<filename>/file

    The function fetches the page HTML and extracts the ``href`` of the
    ``<a id="downloadButton">`` element (or any ``download*.mediafire.com``
    link).  Returns the direct download URL on success, or ``None`` if the
    page could not be fetched, no link was found, or *page_url* is not a
    MediaFire file page.

    This function never raises; unexpected errors are logged and suppressed.
    """
    if not page_url:
        return None
    # Validate domain via URL parsing to avoid substring-match bypasses
    try:
        _parsed = urllib.parse.urlparse(page_url)
        netloc = _parsed.netloc.lower()
        if not (netloc == "www.mediafire.com" or netloc == "mediafire.com"):
            return None
        if "/file/" not in _parsed.path.lower():
            return None
    except Exception as exc:
        logger.warning("Failed to resolve MediaFire URL (%s)", type(exc).__name__)
        return None
    try:
        resp = requests.get(
            page_url,
            timeout=timeout,
            headers={"User-Agent": _USER_AGENT},
            allow_redirects=True,
        )
        if resp.status_code != 200:
            logger.warning(
                "Failed to resolve MediaFire URL: HTTP %s",
                resp.status_code,
            )
            return None
        html = resp.text

        # Primary: look for id="downloadButton" with an href
        m = re.search(
            r'<a[^>]+id=["\']downloadButton["\'][^>]+href=["\']([^"\']+)["\']',
            html,
            re.IGNORECASE,
        )
        if m:
            return m.group(1)

        # Fallback: any download*.mediafire.com href
        m2 = _MEDIAFIRE_DL_RE.search(html)
        if m2:
            return m2.group(1)

        logger.warning("Failed to resolve MediaFire URL: no download link found")
        return None
    except Exception as exc:
        logger.warning("Failed to resolve MediaFire URL (%s)", type(exc).__name__)
        return None


def resolve_yandex_disk_url(page_url: str, timeout: int = 15) -> Optional[str]:
    """Resolve a Yandex Disk share URL to a direct download URL.

    Supports public share URLs such as::

        https://disk.yandex.ru/d/<key>
        https://yadi.sk/d/<key>

    Uses Yandex's public API endpoint to obtain a temporary direct download
    ``href``. Returns ``None`` when the URL is not a supported Yandex share
    page or cannot be resolved. Unexpected errors are logged and suppressed.
    """
    if not page_url:
        return None
    try:
        parsed = urllib.parse.urlparse(page_url)
        netloc = parsed.netloc.lower()
        if netloc not in ("disk.yandex.ru", "www.disk.yandex.ru", "yadi.sk", "www.yadi.sk"):
            return None
        if "/d/" not in parsed.path.lower() and "/i/" not in parsed.path.lower():
            return None
    except Exception as exc:
        logger.warning("Failed to resolve Yandex Disk URL (%s)", type(exc).__name__)
        return None
    try:
        api = "https://cloud-api.yandex.net/v1/disk/public/resources/download"
        resp = requests.get(
            api,
            params={"public_key": page_url},
            timeout=timeout,
            headers={"User-Agent": _USER_AGENT},
            allow_redirects=True,
        )
        if resp.status_code != 200:
            logger.warning(
                "Failed to resolve Yandex Disk URL: HTTP %s",
                resp.status_code,
            )
            return None
        data = resp.json()
        href = data.get("href", "")
        if not (isinstance(href, str) and href.startswith(("http://", "https://"))):
            logger.warning(
                "Failed to resolve Yandex Disk URL: unusable href",
            )
            return None
        try:
            href_netloc = urllib.parse.urlparse(href).netloc.lower()
        except Exception as exc:
            logger.warning("Failed to resolve Yandex Disk URL (%s)", type(exc).__name__)
            return None
        if not (
            href_netloc.endswith(".yandex.ru")
            or href_netloc.endswith(".yandex.net")
            or href_netloc == "yandex.ru"
            or href_netloc == "yandex.net"
        ):
            logger.warning(
                "Failed to resolve Yandex Disk URL: untrusted href",
            )
            return None
        return href
    except Exception as exc:
        logger.warning("Failed to resolve Yandex Disk URL (%s)", type(exc).__name__)
        return None


# ---------------------------------------------------------------------------
# GBAtemp thread scraper
# ---------------------------------------------------------------------------

#: PS2 game serial pattern: SLUS-20062, SCES-53133, SCUS-97399 …
#: Avoids plain \b because filenames use underscores which are \w characters.
_SERIAL_RE = re.compile(r"(?<![A-Za-z0-9])(S[LC][A-Z]{2}-\d{5})(?![A-Za-z0-9])", re.IGNORECASE)

#: (pattern, host-label) pairs for recognised download hosts.
_DOWNLOAD_PATTERNS: List[tuple] = [
    (re.compile(
        r"https?://(?:www\.)?mediafire\.com/(?:file|folder)/[^\s\"'<>]+",
        re.IGNORECASE,
    ), "MediaFire"),
    (re.compile(
        r"https?://drive\.google\.com/[^\s\"'<>]+",
        re.IGNORECASE,
    ), "Google Drive"),
    (re.compile(
        r"https?://mega\.nz/[^\s\"'<>]+",
        re.IGNORECASE,
    ), "MEGA"),
    (re.compile(
        r"https?://1drv\.ms/[^\s\"'<>]+",
        re.IGNORECASE,
    ), "OneDrive"),
    (re.compile(
        r"https?://(?:www\.)?dropbox\.com/[^\s\"'<>]+",
        re.IGNORECASE,
    ), "Dropbox"),
    (re.compile(
        r"https?://github\.com/[^\s\"'<>]+\.(?:zip|7z|pnach|rar)[^\s\"'<>]*",
        re.IGNORECASE,
    ), "GitHub"),
    (re.compile(
        r"https?://archive\.org/(?:download|details)/[^\s\"'<>]+",
        re.IGNORECASE,
    ), "Archive.org"),
]


def _make_download_label(url: str) -> str:
    """Derive a human-readable label from a download URL."""
    parsed = urllib.parse.urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    # For MediaFire /file/<key>/<filename>/file → use <filename>
    netloc = parsed.netloc.lower()
    if (netloc in ("www.mediafire.com", "mediafire.com")) and len(parts) >= 3:
        return urllib.parse.unquote(parts[-2]) if parts[-1] == "file" else urllib.parse.unquote(parts[-1])
    # MEGA file links: mega.nz/file/<id>#<key> — the URL path is opaque; return bare "MEGA Download"
    if "mega.nz" in netloc:
        return "MEGA Download"
    return urllib.parse.unquote(parts[-1]) if parts else url


#: Regex that matches a full anchor tag whose href contains a recognised download URL.
#: Group 1 = raw href value, Group 2 = anchor inner text (stripped of sub-tags).
_ANCHOR_HREF_RE = re.compile(
    r'<a\b[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
    re.DOTALL | re.IGNORECASE,
)

#: Maximum length of anchor text we consider as a useful label.
_MAX_ANCHOR_LABEL = 120


def _extract_anchor_label(href: str, html: str) -> Optional[str]:
    """Search *html* for an ``<a href="…">text</a>`` tag whose href matches *href*.

    Returns the cleaned anchor text if it is short enough to be a useful label
    (i.e. a game title or "Download" button label), otherwise returns ``None``.

    This allows the scraper to show "Baroque" instead of "MEGA Download" when
    the HTML looks like ``<a href="https://mega.nz/…">Baroque</a>``.
    """
    for m in _ANCHOR_HREF_RE.finditer(html):
        if href in m.group(1):
            text = re.sub(r"<[^>]+>", "", m.group(2)).strip()
            # Skip unhelpful generic labels
            if text and len(text) <= _MAX_ANCHOR_LABEL and text.lower() not in (
                "download", "here", "click here", "link", "mega", "mediafire",
                "google drive", "gdrive", "mirror",
            ):
                return text
    return None


def scrape_gbatemp_thread(thread_url: str, timeout: int = 15) -> Dict:
    """Scrape a GBAtemp page and extract mod metadata.

    Handles both GBAtemp thread pages (``/threads/…``) and GBAtemp resource/
    download pages (``/download/…``).

    Fetches *thread_url* and parses the HTML to extract:

    * **title** — the thread or resource title
    * **author** — display name of the thread author (first post or resource author)
    * **author_url** — absolute URL to the author's GBAtemp profile
    * **download_urls** — list of dicts, each with keys:

      * ``url``   — raw URL found in the page
      * ``host``  — host label (e.g. ``"MediaFire"``, ``"Google Drive"``)
      * ``label`` — human-readable file/folder name derived from the URL

    * **game_serial** — first PS2 serial found in the URL, title or post body
      (upper-cased, e.g. ``"SLUS-21372"``), or ``""`` if none detected
    * **source_url** — echoes back *thread_url*

    Returns a dict with the above keys (all empty/empty-list on failure).
    This function never raises; unexpected errors are logged and suppressed.
    """
    result: Dict = {
        "title": "",
        "author": "",
        "author_url": "",
        "download_urls": [],
        "game_serial": "",
        "thumbnail_url": "",
        "source_url": thread_url,
    }
    try:
        resp = requests.get(
            thread_url,
            timeout=timeout,
            headers={"User-Agent": _USER_AGENT},
            allow_redirects=True,
        )
        if resp.status_code != 200:
            logger.warning(
                "Failed to scrape GBAtemp page: HTTP %s",
                resp.status_code,
            )
            return result
        html = resp.text

        # ── Title ───────────────────────────────────────────────────────────
        # XenForo: <h1 class="p-title-value">…</h1>  (threads and downloads)
        m = re.search(
            r'<h1[^>]+class="[^"]*p-title-value[^"]*"[^>]*>(.*?)</h1>',
            html,
            re.DOTALL | re.IGNORECASE,
        )
        if m:
            result["title"] = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        if not result["title"]:
            logger.warning("Failed to parse GBAtemp page title")

        # ── Author name ─────────────────────────────────────────────────────
        # XenForo: itemprop="name" inside first message — works for threads
        m_name = re.search(
            r'<span[^>]+itemprop=["\']name["\'][^>]*>(.*?)</span>',
            html,
            re.DOTALL | re.IGNORECASE,
        )
        if m_name:
            result["author"] = re.sub(r"<[^>]+>", "", m_name.group(1)).strip()

        # For /download/ resource pages the author is in a "resource-author"
        # section or inside the first "p-description" author block.
        if not result["author"]:
            m_ra = re.search(
                r'<dt[^>]*>Author</dt>\s*<dd[^>]*>(.*?)</dd>',
                html,
                re.DOTALL | re.IGNORECASE,
            )
            if m_ra:
                result["author"] = re.sub(r"<[^>]+>", "", m_ra.group(1)).strip()

        # ── Author profile URL ───────────────────────────────────────────────
        # XenForo: <a class="username" href="/members/…"> or similar
        m_url = re.search(
            r'<a[^>]+class="[^"]*username[^"]*"[^>]+href="([^"]+)"',
            html,
            re.IGNORECASE,
        )
        if m_url:
            href = m_url.group(1)
            if href.startswith("/"):
                href = "https://gbatemp.net" + href
            result["author_url"] = href

        # ── Download links (external hosts) ─────────────────────────────────
        seen: set = set()
        for pattern, host in _DOWNLOAD_PATTERNS:
            for m_dl in pattern.finditer(html):
                raw = m_dl.group(0).rstrip(".,;)")
                if raw in seen:
                    continue
                seen.add(raw)
                # Try to get a meaningful label from the surrounding anchor tag
                # (e.g. "Baroque" instead of "MEGA Download" for a labelled MEGA link)
                anchor_label = _extract_anchor_label(raw, html)
                result["download_urls"].append({
                    "url": raw,
                    "host": host,
                    "label": anchor_label or _make_download_label(raw),
                })

        # For GBAtemp-hosted resource downloads (/download/ pages) also expose
        # the on-site download action URL so the scraper dialog can offer it.
        _psd = urllib.parse.urlparse(thread_url)
        if "/download/" in _psd.path:
            # XenForo resource manager: look for the "Download" button href
            # pattern: /download/<slug>/download
            m_gbadl = re.search(
                r'href="(/download/[^"]+/download)"',
                html,
                re.IGNORECASE,
            )
            if m_gbadl:
                dl_path = m_gbadl.group(1)
                gbatemp_dl = "https://gbatemp.net" + dl_path
                if gbatemp_dl not in seen:
                    seen.add(gbatemp_dl)
                    result["download_urls"].insert(0, {
                        "url": gbatemp_dl,
                        "host": "GBAtemp",
                        "label": "Download from GBAtemp (login required)",
                    })

        # ── Post image / thumbnail ───────────────────────────────────────────
        # Extract the first non-avatar, non-UI image from the post body.
        # GBAtemp embeds screenshots/cover art in the post with <img> tags.
        m_img = re.search(
            r'<img[^>]+src="(https?://[^"]+\.(?:jpg|jpeg|png|webp)[^"]*)"',
            html,
            re.IGNORECASE,
        )
        if m_img:
            img_url = m_img.group(1)
            # Skip GBAtemp avatar / UI images (smileys, banners, buttons)
            _skip = ("avatar", "smilie", "logo", "banner", "button", "icon", "ads")
            if not any(s in img_url.lower() for s in _skip):
                result["thumbnail_url"] = img_url

        # ── PS2 game serial ──────────────────────────────────────────────────
        # Check in order: URL, title, then first 64 KB of body
        for text in (thread_url, result["title"], html[:65536]):
            m_ser = _SERIAL_RE.search(text)
            if m_ser:
                result["game_serial"] = m_ser.group(1).upper()
                break

    except Exception as exc:
        logger.warning("Failed to scrape GBAtemp page (%s)", type(exc).__name__)

    return result


def scrape_ps2home_post(post_url: str, timeout: int = 15) -> Dict:
    """Scrape a PS2-Home forum topic page and extract mod/save metadata.

    Fetches *post_url* (a ``ps2-home.com/forum/viewtopic.php`` URL) and
    parses the phpBB HTML to extract:

    * **title** — the topic title
    * **author** — display name of the first post's author
    * **author_url** — ``""`` (PS2-Home does not expose profile URLs in a
      consistent way without login)
    * **download_urls** — list of dicts with ``url``, ``host``, ``label`` for
      any recognised download links (MediaFire, Google Drive, MEGA, etc.) found
      in the first post
    * **game_serial** — first PS2 serial found in the URL, title, or body
    * **source_url** — echoes back *post_url*

    Returns a dict with the above keys (all empty/empty-list on failure).
    This function never raises; unexpected errors are logged and suppressed.
    """
    result: Dict = {
        "title": "",
        "author": "",
        "author_url": "",
        "download_urls": [],
        "game_serial": "",
        "thumbnail_url": "",
        "source_url": post_url,
    }
    try:
        resp = requests.get(
            post_url,
            timeout=timeout,
            headers={"User-Agent": _USER_AGENT},
            allow_redirects=True,
        )
        if resp.status_code != 200:
            logger.warning(
                "Failed to scrape PS2-Home post: HTTP %s",
                resp.status_code,
            )
            return result
        html = resp.text

        # ── Topic title ──────────────────────────────────────────────────────
        # phpBB: <h2 class="topic-title">…</h2>  or  <title>Board… • Topic</title>
        m_t = re.search(
            r'<h[12][^>]+class="[^"]*topic-title[^"]*"[^>]*>(.*?)</h[12]>',
            html,
            re.DOTALL | re.IGNORECASE,
        )
        if m_t:
            result["title"] = re.sub(r"<[^>]+>", "", m_t.group(1)).strip()
        else:
            # Fallback: page <title>
            m_pt = re.search(r"<title>(.+?)</title>", html, re.IGNORECASE | re.DOTALL)
            if m_pt:
                raw = re.sub(r"<[^>]+>", "", m_pt.group(1)).strip()
                # phpBB titles look like "Board • View topic - Game Save Title"
                if " - " in raw:
                    raw = raw.split(" - ", 1)[-1].strip()
                result["title"] = raw
        if not result["title"]:
            logger.warning("Failed to parse PS2-Home post title")

        # ── Author (first post) ─────────────────────────────────────────────
        # phpBB: <p class="author"> or <strong class="postauthor">
        m_a = re.search(
            r'<(?:strong|span)[^>]+class="[^"]*postauthor[^"]*"[^>]*>(.*?)</(?:strong|span)>',
            html,
            re.DOTALL | re.IGNORECASE,
        )
        if m_a:
            result["author"] = re.sub(r"<[^>]+>", "", m_a.group(1)).strip()

        # ── Download links ───────────────────────────────────────────────────
        # Also check for direct attachment links on ps2-home.com itself
        seen: set = set()
        for pattern, host in _DOWNLOAD_PATTERNS:
            for m_dl in pattern.finditer(html):
                raw = m_dl.group(0).rstrip(".,;)")
                if raw in seen:
                    continue
                seen.add(raw)
                anchor_label = _extract_anchor_label(raw, html)
                result["download_urls"].append({
                    "url": raw,
                    "host": host,
                    "label": anchor_label or _make_download_label(raw),
                })

        # phpBB attachments: <a href="./download/...">filename</a>
        _ps2home_base = "https://www.ps2-home.com/forum"
        for m_att in re.finditer(
            r'<a[^>]+href="(\./download/file\.php[^"]*)"[^>]*>(.*?)</a>',
            html,
            re.DOTALL | re.IGNORECASE,
        ):
            raw_href = m_att.group(1)
            label = re.sub(r"<[^>]+>", "", m_att.group(2)).strip() or "attachment"
            full_url = _ps2home_base + "/" + raw_href.lstrip("./")
            if full_url in seen:
                continue
            seen.add(full_url)
            result["download_urls"].append({
                "url": full_url,
                "host": "PS2-Home",
                "label": label,
            })

        # ── Post image / thumbnail ───────────────────────────────────────────
        # Extract the first non-avatar image from the post body.
        m_img = re.search(
            r'<img[^>]+src="(https?://[^"]+\.(?:jpg|jpeg|png|webp)[^"]*)"',
            html,
            re.IGNORECASE,
        )
        if m_img:
            img_url = m_img.group(1)
            _skip = ("avatar", "smilie", "logo", "banner", "button", "icon", "ads", "rank")
            if not any(s in img_url.lower() for s in _skip):
                result["thumbnail_url"] = img_url

        # ── PS2 game serial ──────────────────────────────────────────────────
        for text in (post_url, result["title"], html[:65536]):
            m_ser = _SERIAL_RE.search(text)
            if m_ser:
                result["game_serial"] = m_ser.group(1).upper()
                break

    except Exception as exc:
        logger.warning("Failed to scrape PS2-Home post (%s)", type(exc).__name__)

    return result

"""Mod update checking utilities for PS2 Mod Manager.

Checks whether installed mods have known updates available by comparing
version strings against source metadata (where a source URL is known and
the source provides a version endpoint).

This module is intentionally lightweight — it only contacts URLs that the
user has explicitly associated with a mod as a source.  It never phones
home on its own.
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Callable, Optional, Tuple

from src.core.mod_manager import ModDatabase
from src.models.mod import ModInfo

logger = logging.getLogger(__name__)


def _numeric_version(version: str) -> Optional[Tuple[int, ...]]:
    if not isinstance(version, str):
        return None
    version = version.strip()
    if not re.fullmatch(r"[vV]?[0-9]+(?:\.[0-9]+)*", version):
        return None
    parts = tuple(int(part) for part in version.lstrip("vV").split("."))
    return parts


def _check_single_mod(mod: ModInfo) -> Tuple[str, Optional[bool]]:
    """
    Return ``(mod_id, has_update)``; None means the status is unknown.

    Only numeric dotted versions from GitHub's latest release are compared.
    """
    if not isinstance(mod.source_url, str) or not mod.source_url.strip():
        return mod.id, None

    url = mod.source_url.strip()

    # GitHub Releases heuristic — validate the hostname via proper URL parsing
    # to prevent substring-matching attacks (e.g. evil.com/github.com/).
    try:
        import urllib.parse
        parsed = urllib.parse.urlparse(url)
        is_github = (
            parsed.scheme in ("https", "http")
            and parsed.hostname is not None
            and parsed.hostname.lower() in ("github.com", "www.github.com")
        )
    except Exception as exc:
        logger.warning("Failed to inspect source URL for %s: %s", mod.id, exc)
        is_github = False

    if is_github:
        try:
            import urllib.request
            import json

            # e.g. https://github.com/OWNER/REPO/… → API call
            parts = parsed.path.strip("/").split("/")
            if len(parts) >= 2:
                owner = parts[0].strip()
                repo = parts[1].strip()
                if repo.endswith(".git"):
                    repo = repo[:-4]
                if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", repo):
                    return mod.id, None
                api_url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
                req = urllib.request.Request(
                    api_url,
                    headers={"User-Agent": "PS2ModManager/1.0", "Accept": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    payload = resp.read()
                if isinstance(payload, bytes):
                    data = json.loads(payload.decode("utf-8"))
                elif isinstance(payload, str):
                    data = json.loads(payload)
                else:
                    data = None
                if not isinstance(data, dict):
                    return mod.id, None
                latest = _numeric_version(data.get("tag_name"))
                current = _numeric_version(mod.version)
                if latest is not None and current is not None:
                    width = max(len(latest), len(current))
                    return mod.id, latest + (0,) * (width - len(latest)) > current + (0,) * (width - len(current))
        except Exception as exc:
            logger.warning("Failed to check GitHub releases for %s: %s", mod.id, exc)

    return mod.id, None


class UpdateChecker:
    """
    Background update checker.

    Usage::

        checker = UpdateChecker(db)
        checker.start(on_result=lambda mod_id, has_update: ...)

    ``on_result`` is called from the background thread for every mod that
    has an update.  The caller must ensure thread-safe UI updates (e.g.
    via Qt signals).
    """

    def __init__(self, db: ModDatabase):
        self.db = db
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    def start(
        self,
        on_result: Optional[Callable[[str, Optional[bool]], None]] = None,
        on_complete: Optional[Callable[[int], None]] = None,
    ):
        """
        Start checking in a background thread.

        ``on_result(mod_id, has_update)`` is called for every mod.
        ``on_complete(updates_found)`` is called when all mods have been checked.
        """
        self._stop_event.clear()

        def _run():
            try:
                mods = self.db.all()
            except Exception as exc:
                logger.warning("Failed to enumerate mods for update check: %s", exc)
                if on_complete:
                    try:
                        on_complete(0)
                    except Exception as callback_exc:
                        logger.warning("Update-check completion callback failed: %s", callback_exc)
                return

            updates = 0
            for mod in mods:
                if self._stop_event.is_set():
                    break
                checked_source, checked_version = mod.source_url, mod.version
                try:
                    mod_id, has_update = _check_single_mod(mod)
                except Exception as exc:
                    logger.warning("Unexpected update-check failure for %s: %s", mod.id, exc)
                    mod_id, has_update = mod.id, None
                if has_update is not None:
                    try:
                        if not self.db.apply_update_status(
                            mod_id, checked_source, checked_version, has_update
                        ):
                            has_update = None
                    except Exception as exc:
                        has_update = None
                        logger.warning("Failed to persist update flag for %s: %s", mod.id, exc)
                if has_update is True:
                    updates += 1
                if on_result:
                    try:
                        on_result(mod_id, has_update)
                    except Exception as exc:
                        logger.warning("Update-check result callback failed for %s: %s", mod_id, exc)
            if on_complete:
                try:
                    on_complete(updates)
                except Exception as exc:
                    logger.warning("Update-check completion callback failed: %s", exc)

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

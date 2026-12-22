"""Bounded diagnostics for an individual installed-content scan."""

import stat
from dataclasses import dataclass, field


class ScanCancelled(Exception):
    """Raised when a caller requests cooperative cancellation of a scan."""


def check_cancelled(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise ScanCancelled("Scan cancelled")


@dataclass
class ScanDiagnostics:
    """Collect a bounded sample of scan failures without retaining scan state globally."""

    errors: list = field(default_factory=list)
    total_errors: int = 0
    sources: dict = field(default_factory=dict)

    def add(self, source, message):
        self.total_errors += 1
        source = str(source)[:80]
        if source not in self.sources and len(self.sources) >= 4:
            source = "other"
        self.sources[source] = self.sources.get(source, 0) + 1
        if len(self.errors) < 5:
            self.errors.append((source, str(message)[:200]))


def directory_available(path, report):
    """Check a configured directory without hiding permission and stat errors."""
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        report(f"{path}: directory does not exist")
        return False
    except OSError as exc:
        report(f"{path}: {exc}")
        return False
    if not stat.S_ISDIR(mode):
        report(f"{path}: not a directory")
        return False
    return True

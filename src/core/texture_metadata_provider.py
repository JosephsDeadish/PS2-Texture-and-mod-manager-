"""Optional, read-only boundary for future texture metadata integrations.

No external database format or identifier mapping is defined here. Adapters
must be implemented against a separately agreed interchange specification.
"""

from dataclasses import dataclass
from typing import Protocol, Sequence


@dataclass(frozen=True)
class TextureMetadataQuery:
    """Local identifiers supplied to an adapter; none implies a confirmed match."""

    game_serial: str
    texture_filename: str


@dataclass(frozen=True)
class TextureMetadataRecord:
    """One attributed claim returned by an adapter, not an image or mod state."""

    name: str
    description: str
    provenance: str
    source_reference: str


class TextureMetadataProvider(Protocol):
    """Find attributed metadata without modifying the source or mod library."""

    def find(self, query: TextureMetadataQuery) -> Sequence[TextureMetadataRecord]:
        """Return all supported claims, or an empty sequence when unknown."""
        ...

    def close(self) -> None:
        """Release resources owned by the provider."""
        ...

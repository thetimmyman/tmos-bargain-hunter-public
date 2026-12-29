"""Marketplace adapter contract. The engine only talks to sources through this."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from bargain_hunter.models import Listing


class SourceError(Exception):
    """A failed source call. ``retry_after`` (seconds) is set when the source
    asked us to slow down; ``fatal`` marks errors retrying cannot fix."""

    def __init__(self, message: str, *, retry_after: float | None = None, fatal: bool = False):
        super().__init__(message)
        self.retry_after = retry_after
        self.fatal = fatal


class SourceUnavailable(SourceError):
    """The source is not configured (e.g. no credentials yet)."""

    def __init__(self, message: str):
        super().__init__(message, fatal=True)


@dataclass
class SearchQuery:
    """What the engine asks a source for. Built from a saved search."""

    keywords: str
    category_ids: list[str] = field(default_factory=list)
    listing_types: list[str] = field(default_factory=list)
    condition_ids: list[str] = field(default_factory=list)
    max_price: float | None = None
    item_location_country: str | None = None
    limit: int = 50
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class SearchPage:
    listings: list[Listing]
    total: int | None
    calls: int


class Source(Protocol):
    name: str

    def configured(self) -> bool: ...

    async def search(self, query: SearchQuery) -> SearchPage:
        """Newest-first search results."""
        ...

    async def get_details(self, items: list[Listing]) -> tuple[list[Listing], int]:
        """Fill description/aspects for the given listings. Returns the
        enriched listings and the number of API calls spent."""
        ...

    async def refresh(self, source_item_id: str) -> tuple[Listing | None, int]:
        """Current state of one listing, or None if it has ended or been removed."""
        ...

"""Offline source for demos and end-to-end tests. Reads eBay Browse-shaped
JSON from a file on every call (so items can be added while the worker runs)
and runs it through the real eBay parser, filtering roughly the way the
Browse API does. It never touches the network."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from bargain_hunter.models import Listing
from bargain_hunter.sources.base import SearchPage, SearchQuery
from bargain_hunter.sources.ebay import apply_item_detail, parse_summary

UTC = timezone.utc


def keyword_match(keywords: str, title: str) -> bool:
    """Browse semantics, simplified: every bare word must appear; a
    parenthesised comma list needs any one of its terms."""
    t = title.lower()
    groups = re.findall(r"\(([^)]*)\)", keywords)
    rest = re.sub(r"\([^)]*\)", " ", keywords)
    if any(not any(term.strip().lower() in t for term in g.split(",") if term.strip()) for g in groups):
        return False
    return all(w.lower() in t for w in rest.split() if w.strip())


class FixtureSource:
    def __init__(self, path: str | Path, name: str = "ebay"):
        self.path = Path(path)
        self.name = name

    def configured(self) -> bool:
        return self.path.exists()

    async def aclose(self) -> None:
        return None

    def _load(self) -> list[dict[str, Any]]:
        items = json.loads(self.path.read_text())
        now = datetime.now(UTC)
        for it in items:
            s = it["summary"]
            if "age_minutes" in it and "itemCreationDate" not in s:
                s["itemCreationDate"] = (now - timedelta(minutes=it["age_minutes"])).isoformat().replace("+00:00", "Z")
            if "ends_in_hours" in it and "itemEndDate" not in s:
                s["itemEndDate"] = (now + timedelta(hours=it["ends_in_hours"])).isoformat().replace("+00:00", "Z")
        return items

    async def search(self, query: SearchQuery) -> SearchPage:
        out: list[Listing] = []
        for it in self._load():
            if it.get("ended"):
                continue
            l = parse_summary(it["summary"])
            if not keyword_match(query.keywords, l.title):
                continue
            if query.category_ids and not set(query.category_ids) & set(l.category_ids):
                continue
            if query.max_price is not None and l.price is not None and float(l.price) > query.max_price:
                continue
            if query.listing_types and not set(query.listing_types) & set(l.buying_options):
                continue
            if query.condition_ids and l.condition_id not in query.condition_ids:
                continue
            out.append(l)
        out.sort(key=lambda l: l.item_created_at or datetime.min.replace(tzinfo=UTC), reverse=True)
        return SearchPage(listings=out[: query.limit], total=len(out), calls=1)

    def _find(self, item_id: str) -> dict[str, Any] | None:
        return next((it for it in self._load() if it["summary"]["itemId"] == item_id), None)

    async def get_details(self, items: list[Listing]) -> tuple[list[Listing], int]:
        out = []
        for l in items:
            it = self._find(l.source_item_id)
            if it and not it.get("ended"):
                out.append(apply_item_detail(l, {**it["summary"], **(it.get("detail") or {})}))
        return out, len(items)

    async def refresh(self, source_item_id: str) -> tuple[Listing | None, int]:
        it = self._find(source_item_id)
        if not it or it.get("ended"):
            return None, 1
        return parse_summary(it["summary"]), 1

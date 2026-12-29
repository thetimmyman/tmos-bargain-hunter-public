"""eBay Browse API adapter (official REST API, application token only).

Only read calls are made: item_summary/search and item/{id}. Nothing here can
bid, buy or touch an account.
"""

from __future__ import annotations

import asyncio
import base64
import html
import logging
import os
import re
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

import httpx

from bargain_hunter.models import Listing
from bargain_hunter.sources.base import SearchPage, SearchQuery, SourceError, SourceUnavailable

log = logging.getLogger(__name__)

API_ROOT = {"production": "https://api.ebay.com", "sandbox": "https://api.sandbox.ebay.com"}
SCOPE = "https://api.ebay.com/oauth/api_scope"
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")


def _dec(v: Any) -> Decimal | None:
    if v is None:
        return None
    try:
        return Decimal(str(v))
    except InvalidOperation:
        return None


def _ts(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None


def html_to_text(s: str | None, limit: int = 8000) -> str | None:
    if not s:
        return None
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", s)
    text = html.unescape(_TAG.sub(" ", s))
    lines = [_WS.sub(" ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)[:limit]


def build_filter(q: SearchQuery) -> str:
    parts: list[str] = []
    if q.max_price is not None:
        parts += [f"price:[..{q.max_price:.2f}]", "priceCurrency:USD"]
    if q.listing_types:
        parts.append("buyingOptions:{" + "|".join(q.listing_types) + "}")
    if q.condition_ids:
        parts.append("conditionIds:{" + "|".join(q.condition_ids) + "}")
    if q.item_location_country:
        parts.append(f"itemLocationCountry:{q.item_location_country}")
    if delivery := q.extra.get("delivery_country"):
        parts.append(f"deliveryCountry:{delivery}")
    return ",".join(parts)


def _shipping(summary: dict[str, Any]) -> tuple[Decimal | None, bool]:
    """Cheapest reported shipping. Calculated shipping without a buyer location
    comes back without a cost, which we report as unknown."""
    best: Decimal | None = None
    for opt in summary.get("shippingOptions") or []:
        cost = _dec((opt.get("shippingCost") or {}).get("value"))
        if cost is None:
            continue
        best = cost if best is None else min(best, cost)
    return best, best is not None


def parse_summary(s: dict[str, Any]) -> Listing:
    seller = s.get("seller") or {}
    loc = s.get("itemLocation") or {}
    ship, known = _shipping(s)
    images = [s["image"]["imageUrl"]] if (s.get("image") or {}).get("imageUrl") else []
    images += [i["imageUrl"] for i in s.get("additionalImages") or [] if i.get("imageUrl")]
    return Listing(
        source="ebay",
        source_item_id=s["itemId"],
        title=s.get("title", ""),
        url=s.get("itemWebUrl") or s.get("itemAffiliateWebUrl") or "",
        price=_dec((s.get("price") or {}).get("value")),
        currency=(s.get("price") or {}).get("currency", "USD"),
        shipping_cost=ship,
        shipping_known=known,
        buying_options=list(s.get("buyingOptions") or []),
        current_bid=_dec((s.get("currentBidPrice") or {}).get("value")),
        bid_count=s.get("bidCount"),
        condition=s.get("condition"),
        condition_id=s.get("conditionId"),
        description=s.get("shortDescription"),
        category_ids=[c["categoryId"] for c in s.get("categories") or [] if c.get("categoryId")],
        image_url=images[0] if images else None,
        image_urls=images,
        seller_username=seller.get("username"),
        seller_feedback_pct=_dec(seller.get("feedbackPercentage")),
        seller_feedback_score=seller.get("feedbackScore"),
        location_country=loc.get("country"),
        location_postal=loc.get("postalCode"),
        location_city=loc.get("city"),
        item_created_at=_ts(s.get("itemCreationDate")),
        item_end_at=_ts(s.get("itemEndDate")),
        raw=s,
    )


def apply_item_detail(base: Listing, item: dict[str, Any]) -> Listing:
    """Merge a getItem response into a summary-derived listing."""
    detail = parse_summary(item)
    aspects: dict[str, list[str]] = {}
    for a in item.get("localizedAspects") or []:
        name, value = a.get("name"), a.get("value")
        if name and value:
            aspects.setdefault(name, []).append(value)
    base.description = html_to_text(item.get("description")) or item.get("shortDescription") or base.description
    base.condition_description = item.get("conditionDescription") or base.condition_description
    base.aspects = aspects or base.aspects
    if detail.image_urls:
        base.image_urls = detail.image_urls
        base.image_url = detail.image_url
    if detail.shipping_known:
        base.shipping_cost, base.shipping_known = detail.shipping_cost, True
    if detail.price is not None:
        base.price = detail.price
    base.item_end_at = detail.item_end_at or base.item_end_at
    base.details_fetched = True
    return base


class EbayBrowse:
    """Thin async client: token caching, the two read endpoints, error mapping."""

    name = "ebay"

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        *,
        environment: str | None = None,
        marketplace: str | None = None,
        buyer_postal: str | None = None,
        http: httpx.AsyncClient | None = None,
    ):
        self.client_id = client_id if client_id is not None else os.environ.get("EBAY_CLIENT_ID", "")
        self.client_secret = client_secret if client_secret is not None else os.environ.get("EBAY_CLIENT_SECRET", "")
        env = environment or os.environ.get("EBAY_ENVIRONMENT", "production")
        self.root = API_ROOT[env]
        self.marketplace = marketplace or os.environ.get("EBAY_MARKETPLACE", "EBAY_US")
        self.buyer_postal = buyer_postal if buyer_postal is not None else os.environ.get("EBAY_BUYER_POSTAL", "")
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0))
        self._token: str | None = None
        self._token_expiry = 0.0
        self._token_lock = asyncio.Lock()

    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _app_token(self) -> str:
        if not self.configured():
            raise SourceUnavailable("eBay credentials are not configured (EBAY_CLIENT_ID / EBAY_CLIENT_SECRET)")
        async with self._token_lock:
            if self._token and time.monotonic() < self._token_expiry - 120:
                return self._token
            basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
            try:
                r = await self._http.post(
                    f"{self.root}/identity/v1/oauth2/token",
                    headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
                    data={"grant_type": "client_credentials", "scope": SCOPE},
                )
            except httpx.HTTPError as e:
                raise SourceError(f"eBay token request failed: {type(e).__name__}") from e
            if r.status_code in (400, 401):
                raise SourceError("eBay rejected the application credentials", fatal=True)
            if r.status_code >= 400:
                raise SourceError(f"eBay token endpoint returned {r.status_code}", retry_after=_retry_after(r))
            body = r.json()
            self._token = body["access_token"]
            self._token_expiry = time.monotonic() + float(body.get("expires_in", 7200))
            return self._token

    def _headers(self, token: str) -> dict[str, str]:
        h = {"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": self.marketplace}
        if self.buyer_postal:
            # Lets eBay compute calculated shipping to our address.
            country = self.marketplace.removeprefix("EBAY_")
            h["X-EBAY-C-ENDUSERCTX"] = "contextualLocation=" + quote(f"country={country},zip={self.buyer_postal}")
        return h

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        for attempt in (1, 2):
            token = await self._app_token()
            try:
                r = await self._http.get(f"{self.root}{path}", params=params, headers=self._headers(token))
            except httpx.HTTPError as e:
                raise SourceError(f"eBay request failed: {type(e).__name__}") from e
            if r.status_code == 401 and attempt == 1:
                self._token = None  # expired early; refresh once
                continue
            return r
        return r

    async def search(self, query: SearchQuery) -> SearchPage:
        params: dict[str, Any] = {"q": query.keywords, "sort": "newlyListed", "limit": min(max(query.limit, 1), 200)}
        if query.category_ids:
            params["category_ids"] = ",".join(query.category_ids)
        if f := build_filter(query):
            params["filter"] = f
        r = await self._get("/buy/browse/v1/item_summary/search", params)
        if r.status_code == 429:
            raise SourceError("eBay rate limit reached", retry_after=_retry_after(r) or 900)
        if r.status_code == 403:
            # The keyset lacks Browse API access; retrying cannot fix it.
            raise SourceError(f"eBay denied Browse API access (403: {_error_text(r)}); the keyset may need"
                              " Buy API production approval", fatal=True)
        if r.status_code >= 400:
            raise SourceError(f"eBay search returned {r.status_code}: {_error_text(r)}", retry_after=_retry_after(r))
        body = r.json()
        listings = [parse_summary(s) for s in body.get("itemSummaries") or []]
        return SearchPage(listings=listings, total=body.get("total"), calls=1)

    async def get_details(self, items: list[Listing]) -> tuple[list[Listing], int]:
        calls = 0
        out: list[Listing] = []
        for item in items:
            r = await self._get(f"/buy/browse/v1/item/{quote(item.source_item_id, safe='')}")
            calls += 1
            if r.status_code == 429:
                raise SourceError("eBay rate limit reached", retry_after=_retry_after(r) or 900)
            if r.status_code == 404:
                continue  # ended between search and detail fetch
            if r.status_code >= 400:
                log.warning("getItem %s returned %s", item.source_item_id, r.status_code)
                out.append(item)
                continue
            out.append(apply_item_detail(item, r.json()))
        return out, calls

    async def refresh(self, source_item_id: str) -> tuple[Listing | None, int]:
        r = await self._get(f"/buy/browse/v1/item/{quote(source_item_id, safe='')}")
        if r.status_code == 404:
            return None, 1
        if r.status_code == 429:
            raise SourceError("eBay rate limit reached", retry_after=_retry_after(r) or 900)
        if r.status_code >= 400:
            raise SourceError(f"eBay getItem returned {r.status_code}", retry_after=_retry_after(r))
        item = r.json()
        listing = apply_item_detail(parse_summary(item), item)
        status = ((item.get("estimatedAvailabilities") or [{}])[0]).get("estimatedAvailabilityStatus")
        if status == "OUT_OF_STOCK":
            return None, 1
        return listing, 1


def _retry_after(r: httpx.Response) -> float | None:
    v = r.headers.get("Retry-After")
    try:
        return float(v) if v else None
    except ValueError:
        return None


def _error_text(r: httpx.Response) -> str:
    try:
        errs = r.json().get("errors") or []
        return "; ".join(f"{e.get('errorId')}: {e.get('message')}" for e in errs)[:300]
    except ValueError:
        return r.text[:200]

import httpx
import pytest
import respx

from bargain_hunter.sources.base import SearchQuery, SourceError
from bargain_hunter.sources.ebay import EbayBrowse, build_filter, parse_summary

API = "https://api.ebay.com"
SUMMARY = {
    "itemId": "v1|900000000101|0", "title": "HP EliteBook 845 G8 Ryzen 7 PRO 5850U for parts",
    "price": {"value": "55.00", "currency": "USD"}, "buyingOptions": ["FIXED_PRICE", "BEST_OFFER"],
    "condition": "For parts or not working", "conditionId": "7000",
    "shippingOptions": [{"shippingCostType": "FIXED", "shippingCost": {"value": "12.50", "currency": "USD"}}],
    "itemWebUrl": "https://example.invalid/itm/900000000101", "itemCreationDate": "2026-10-08T22:00:00.000Z",
    "seller": {"username": "synthetic_seller", "feedbackPercentage": "99.8", "feedbackScore": 512},
    "itemLocation": {"country": "US", "postalCode": "981**"}, "categories": [{"categoryId": "177"}],
}


def client(**kw):
    return EbayBrowse("cid", "secret", environment="production", buyer_postal="98101", http=httpx.AsyncClient(), **kw)


def test_parse_summary_delivered_price():
    l = parse_summary(SUMMARY)
    assert float(l.delivered_price) == 67.5 and l.shipping_known
    assert l.category_ids == ["177"] and l.item_created_at.year == 2026


def test_calculated_shipping_without_cost_is_unknown():
    l = parse_summary({**SUMMARY, "shippingOptions": [{"shippingCostType": "CALCULATED"}]})
    assert not l.shipping_known and l.shipping_cost is None


def test_build_filter():
    q = SearchQuery("ryzen", listing_types=["FIXED_PRICE", "AUCTION"], condition_ids=["7000"], max_price=119.99,
                    item_location_country="US", extra={"delivery_country": "US"})
    assert build_filter(q) == ("price:[..119.99],priceCurrency:USD,buyingOptions:{FIXED_PRICE|AUCTION},"
                               "conditionIds:{7000},itemLocationCountry:US,deliveryCountry:US")


@respx.mock
async def test_search_uses_newest_first_and_caches_token():
    tok = respx.post(f"{API}/identity/v1/oauth2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "t", "expires_in": 7200}))
    search = respx.get(f"{API}/buy/browse/v1/item_summary/search").mock(
        return_value=httpx.Response(200, json={"itemSummaries": [SUMMARY], "total": 1}))
    c = client()
    q = SearchQuery("ryzen", category_ids=["177"], listing_types=["FIXED_PRICE"], max_price=99.99)
    p1 = await c.search(q)
    await c.search(q)
    assert tok.call_count == 1 and search.call_count == 2
    req = search.calls[0].request
    assert req.url.params["sort"] == "newlyListed" and req.url.params["category_ids"] == "177"
    assert req.headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_US"
    assert "contextualLocation=country%3DUS%2Czip%3D98101" in req.headers["X-EBAY-C-ENDUSERCTX"]
    assert p1.calls == 1 and p1.listings[0].source_item_id == SUMMARY["itemId"]
    await c.aclose()


@respx.mock
async def test_rate_limit_maps_to_retry_after():
    respx.post(f"{API}/identity/v1/oauth2/token").mock(return_value=httpx.Response(200, json={"access_token": "t", "expires_in": 7200}))
    respx.get(f"{API}/buy/browse/v1/item_summary/search").mock(return_value=httpx.Response(429, headers={"Retry-After": "120"}))
    with pytest.raises(SourceError) as e:
        await client().search(SearchQuery("ryzen"))
    assert e.value.retry_after == 120


@respx.mock
async def test_access_denied_is_fatal():
    respx.post(f"{API}/identity/v1/oauth2/token").mock(return_value=httpx.Response(200, json={"access_token": "t", "expires_in": 7200}))
    respx.get(f"{API}/buy/browse/v1/item_summary/search").mock(return_value=httpx.Response(403, json={"errors": [{"errorId": 1100}]}))
    with pytest.raises(SourceError) as e:
        await client().search(SearchQuery("ryzen"))
    assert e.value.fatal


@respx.mock
async def test_get_details_marks_404_as_gone():
    respx.post(f"{API}/identity/v1/oauth2/token").mock(return_value=httpx.Response(200, json={"access_token": "t", "expires_in": 7200}))
    respx.get(url__regex=r".*/item/v1%7C900000000101%7C0$|.*/item/v1\|900000000101\|0$").mock(return_value=httpx.Response(200, json={
        **SUMMARY, "description": "<p>Powers on. <b>Cracked</b> screen.</p>",
        "localizedAspects": [{"name": "Processor", "value": "AMD Ryzen 7 PRO 5850U"}]}))
    respx.get(url__regex=r".*/item/v1(%7C|\|)900000000102.*").mock(return_value=httpx.Response(404))
    c = client()
    gone = parse_summary({**SUMMARY, "itemId": "v1|900000000102|0"})
    out, calls = await c.get_details([parse_summary(SUMMARY), gone])
    assert calls == 2 and len(out) == 1
    assert out[0].details_fetched and "Cracked screen" in out[0].description
    assert out[0].aspects["Processor"] == ["AMD Ryzen 7 PRO 5850U"]


def test_unconfigured_client():
    assert not EbayBrowse("", "", http=httpx.AsyncClient()).configured()

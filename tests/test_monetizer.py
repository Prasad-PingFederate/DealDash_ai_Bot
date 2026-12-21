from unittest.mock import MagicMock
import pytest
import requests

from dealbot.monetizer import (
    DEFAULT_CUELINKS_CID,
    MonetizationResult,
    can_publish_monetization,
    detect_store,
    enforce_cuelinks_cid,
    extract_asin,
    is_verified_cuelinks_domain,
    monetize_url,
    slugify,
    strip_tracking_params,
    unshorten_url,
)


def test_slugify():
    assert slugify("Telegram Channel") == "telegram_channel"
    assert slugify("All-Time Low!!") == "all_time_low"
    assert slugify("") == "na"
    assert slugify(None) == "na"


def test_unshorten_url_fast_path():
    # Non-shortener URL should return directly with zero network calls
    url = "https://www.amazon.in/dp/B0BS1QCFHX"
    assert unshorten_url(url) == url


def test_unshorten_url_redirect_hops():
    mock_session = MagicMock(spec=requests.Session)
    resp1 = MagicMock(status_code=301, headers={"location": "https://www.amazon.in/dp/B0BS1QCFHX"})
    mock_session.head.return_value = resp1

    expanded = unshorten_url("https://amzn.to/3xyz", session=mock_session)
    assert expanded == "https://www.amazon.in/dp/B0BS1QCFHX"
    mock_session.head.assert_called_once()


def test_unshorten_url_loop_and_max_hops():
    mock_session = MagicMock(spec=requests.Session)
    # Ping-pong loop
    r1 = MagicMock(status_code=302, headers={"location": "https://amzn.to/hop2"})
    r2 = MagicMock(status_code=302, headers={"location": "https://amzn.to/hop1"})
    mock_session.head.side_effect = [r1, r2, r1]

    # Should safely terminate without infinite loop
    res = unshorten_url("https://amzn.to/hop1", max_hops=3, session=mock_session)
    assert res in ("https://amzn.to/hop1", "https://amzn.to/hop2")


def test_strip_tracking_params():
    url = (
        "https://www.amazon.in/dp/B0BS1QCFHX?"
        "tag=competitor-21&affid=comp_aff&ascsubtag=old_sub&"
        "utm_source=telegram&utm_medium=social&utm_campaign=sale&"
        "ref=sr_1_1&pf_rd_r=XYZ123&pd_rd_w=ABC456&fbclid=fb_click&th=1&psc=1"
    )
    cleaned = strip_tracking_params(url)
    assert "tag=" not in cleaned
    assert "affid=" not in cleaned
    assert "ascsubtag=" not in cleaned
    assert "utm_" not in cleaned
    assert "pf_rd_" not in cleaned
    assert "pd_rd_" not in cleaned
    assert "fbclid=" not in cleaned
    assert "ref=" not in cleaned
    # Preserves essential product variant parameters
    assert "th=1" in cleaned
    assert "psc=1" in cleaned


def test_extract_asin_edge_cases():
    assert extract_asin("https://www.amazon.in/dp/B0BS1QCFHX") == "B0BS1QCFHX"
    assert extract_asin("https://www.amazon.in/Sony-Headphones/dp/B0BS1QCFHX/ref=xyz") == "B0BS1QCFHX"
    assert extract_asin("https://www.amazon.in/gp/product/B0BS1QCFHX") == "B0BS1QCFHX"
    assert extract_asin("https://www.amazon.in/gp/aw/d/B0BS1QCFHX") == "B0BS1QCFHX"
    assert extract_asin("https://www.amazon.in/exec/obidos/ASIN/B0BS1QCFHX") == "B0BS1QCFHX"
    assert extract_asin("https://www.amazon.in/d/B0BS1QCFHX/") == "B0BS1QCFHX"
    assert extract_asin("https://www.amazon.in/product?asin=B0BS1QCFHX&foo=bar") == "B0BS1QCFHX"

    # Edge cases: invalid length or non-alphanumeric
    assert extract_asin("https://www.amazon.in/dp/SHORT") is None
    assert extract_asin("https://www.amazon.in/dp/TOOLONGASIN123") is None
    assert extract_asin("https://www.flipkart.com/item/p/itm123") is None
    assert extract_asin("") is None


def test_detect_store():
    assert detect_store("https://www.amazon.in/dp/B0BS1QCFHX") == "amazon"
    assert detect_store("https://amzn.to/3xyz") == "amazon"
    assert detect_store("https://www.flipkart.com/p/itm123") == "flipkart"
    assert detect_store("https://fkrt.it/xyz") == "flipkart"
    assert detect_store("https://www.myntra.com/tshirt/123") == "myntra"
    assert detect_store("https://www.ajio.com/s/123") == "ajio"
    assert detect_store("https://www.tatacliq.com/p/123") == "tatacliq"
    assert detect_store("https://www.nykaa.com/p/123") == "nykaa"
    assert detect_store("https://example.com/deal") == "example.com"
    assert detect_store("") == "unknown"


def test_monetize_amazon_canonical(monkeypatch):
    monkeypatch.setenv("AMAZON_TAG", "mypartner-21")
    raw_url = "https://www.amazon.in/Sony-Headphone/dp/B0BS1QCFHX?tag=competitor-21&utm_source=old"

    res = monetize_url(raw_url, source="telegram", verdict="all_time_low", allow_unshorten=False)
    assert isinstance(res, MonetizationResult)
    assert res.store == "amazon"
    assert res.is_monetized is True
    assert res.error_reason is None
    assert res.monetized_url == (
        "https://www.amazon.in/dp/B0BS1QCFHX?tag=mypartner-21&ascsubtag=telegram_all_time_low"
    )

    # Amazon URL without ASIN should fail monetization
    bad_res = monetize_url("https://www.amazon.in/gp/bestsellers", allow_unshorten=False)
    assert bad_res.is_monetized is False
    assert "No valid 10-character ASIN" in (bad_res.error_reason or "")


@pytest.mark.parametrize(
    "url,expected_store",
    [
        ("https://www.tatacliq.com/search/?searchCategory=all&text=kettle&utm_source=old", "tatacliq"),
        ("https://plumgoodness.com/collections/serums?affid=old", "plumgoodness.com"),
        ("https://www.oppo.com/in/smartphones/", "www.oppo.com"),
        ("https://www.realme.com/in/realme-phones", "www.realme.com"),
        ("https://ajiogram.ajio.com/", "ajio"),
    ],
)
def test_monetize_verified_cuelinks_stores(monkeypatch, url, expected_store):
    monkeypatch.setenv("CUELINKS_PUB_ID", DEFAULT_CUELINKS_CID)
    monkeypatch.delenv("EARNKARO_ID", raising=False)
    monkeypatch.delenv("AFFILIATE_REDIRECT_TEMPLATE", raising=False)
    monkeypatch.delenv("FLIPKART_AFFID", raising=False)

    # Ajio Gram has social_allowed=false in data/cuelinks_campaigns.json, so use channel="web" here
    channel = "web" if "ajiogram.ajio.com" in url else "tg"
    res = monetize_url(url, channel=channel, source="telegram", verdict="good_buy", allow_unshorten=False)
    assert res.is_monetized is True
    assert f"linksredirect.com/?cid={DEFAULT_CUELINKS_CID}" in res.monetized_url
    assert "subid=telegram_good_buy" in res.monetized_url
    assert "affid=old" not in res.monetized_url
    assert "utm_source=old" not in res.monetized_url
    assert res.store == expected_store


@pytest.mark.parametrize(
    "url",
    [
        "https://www.flipkart.com/item/p/itm123",
        "https://www.myntra.com/tshirt/123",
        "https://www.ajio.com/p/460123456",
        "https://www.nykaa.com/serum/p/123",
        "https://www.croma.com/tv/p/123",
        "https://www.reliancedigital.in/fridge/p/123",
        "https://www.meesho.com/kurta/p/123",
    ],
)
def test_monetize_blocks_unapproved_cuelinks_stores(monkeypatch, url):
    monkeypatch.setenv("CUELINKS_PUB_ID", DEFAULT_CUELINKS_CID)
    monkeypatch.delenv("EARNKARO_ID", raising=False)
    monkeypatch.delenv("AFFILIATE_REDIRECT_TEMPLATE", raising=False)
    monkeypatch.delenv("FLIPKART_AFFID", raising=False)

    assert is_verified_cuelinks_domain(url) is False
    res = monetize_url(url, source="telegram", verdict="good_buy", allow_unshorten=False)
    assert res.is_monetized is False
    assert "linksredirect.com" not in res.monetized_url


def test_monetize_ajiogram_coerces_homepage(monkeypatch):
    monkeypatch.setenv("CUELINKS_PUB_ID", DEFAULT_CUELINKS_CID)
    # On web channel: allowed, coerced to homepage because deeplink_allowed=false
    res_web = monetize_url("https://ajiogram.ajio.com/some/deep/product", channel="web", allow_unshorten=False)
    assert res_web.is_monetized is True
    assert "url=https%3A%2F%2Fajiogram.ajio.com%2F" in res_web.monetized_url
    assert "deep" not in res_web.monetized_url
    # On social channel: blocked because social_allowed=false
    res_tg = monetize_url("https://ajiogram.ajio.com/some/deep/product", channel="tg", allow_unshorten=False)
    assert res_tg.is_monetized is False
    assert "linksredirect.com" not in res_tg.monetized_url


def test_monetize_blocks_pending_channel_341273(monkeypatch):
    monkeypatch.setenv("CUELINKS_PUB_ID", "341273")
    monkeypatch.delenv("CUELINKS_CHANNEL_APPROVED", raising=False)
    res = monetize_url("https://www.tatacliq.com/p-mp000000012345", allow_unshorten=False)
    assert res.is_monetized is False
    assert "linksredirect.com" not in res.monetized_url


def test_enforce_cuelinks_cid_rewrites_foreign_cid(monkeypatch):
    monkeypatch.setenv("CUELINKS_PUB_ID", DEFAULT_CUELINKS_CID)
    stale = "https://linksredirect.com/?cid=341273&subid=bb_test&url=https%3A%2F%2Fwww.tatacliq.com%2F"
    fixed = enforce_cuelinks_cid(stale)
    assert f"cid={DEFAULT_CUELINKS_CID}" in fixed
    assert "cid=341273" not in fixed
    assert "subid=bb_test" in fixed
    assert enforce_cuelinks_cid(fixed) == fixed


def test_monetize_unwraps_amazon_from_cuelinks(monkeypatch):
    monkeypatch.setenv("AMAZON_TAG", "dammaiprasad-21")
    monkeypatch.setenv("CUELINKS_PUB_ID", DEFAULT_CUELINKS_CID)
    wrapped = (
        "https://linksredirect.com/?cid=343988&subid=bad"
        "&url=https%3A%2F%2Fwww.amazon.in%2Fdp%2FB0BS1QCFHX"
    )
    res = monetize_url(wrapped, source="telegram", verdict="loot", allow_unshorten=False)
    assert res.is_monetized is True
    assert res.store == "amazon"
    assert "linksredirect.com" not in res.monetized_url
    assert "tag=dammaiprasad-21" in res.monetized_url


def test_monetize_non_amazon_unconfigured(monkeypatch):
    monkeypatch.delenv("CUELINKS_PUB_ID", raising=False)
    monkeypatch.delenv("AFFILIATE_REDIRECT_TEMPLATE", raising=False)
    monkeypatch.delenv("FLIPKART_AFFID", raising=False)

    myntra_url = "https://www.myntra.com/tshirt/123"
    res = monetize_url(myntra_url, allow_unshorten=False)
    assert res.store == "myntra"
    assert res.is_monetized is False
    assert "No affiliate network or publisher ID configured" in (res.error_reason or "")


def test_can_publish_monetization_gate():
    monetized = MonetizationResult("https://amazon.in/dp/B0BS1QCFHX", "amazon", True, None)
    can_pub, reason = can_publish_monetization(monetized)
    assert can_pub is True

    unmonetized = MonetizationResult("https://example.com/p", "unknown", False, "No affiliate program")
    blocked, reason_blocked = can_publish_monetization(unmonetized, allow_unmonetized=False)
    assert blocked is False
    assert "Blocked unmonetized link" in reason_blocked

    allowed_override, reason_override = can_publish_monetization(unmonetized, allow_unmonetized=True)
    assert allowed_override is True
    assert "override" in reason_override

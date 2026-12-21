"""Targeted unit tests for DealDash_ai_Bot audit & security/compliance fixes."""
from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dealbot.ai_copywriter import DEFAULT_GEMINI_MODEL
from dealbot.compliance import to_bharatbazaro_schema
from dealbot.deal_ingestion import DealIngestionEngine
from dealbot.feed_exporter import build_canonical_affiliate_url, export_feeds, transform_to_canonical_deal
from dealbot.models import Deal
from dealbot.monetizer import (
    DEFAULT_CUELINKS_CID,
    cache_unshortened_url,
    detect_store,
    get_amazon_tag,
    get_approved_cuelinks_domains,
    get_cached_unshortened_url,
    is_verified_cuelinks_domain,
    monetize_url,
)
from dealbot.profit_ranker import get_cpl_payout
from dealbot.publisher import (
    StateStore,
    _build_amazon_affiliate_url,
    format_hinglish_whatsapp_top5,
    send_telegram_deal,
    send_top_live_deals_digest,
)
from dealbot.sales_engine.bank_offers import calculate_bank_offer
from dealbot.sales_engine.bundles import format_bundle_telegram_message, format_bundle_whatsapp_message, generate_budget_bundle
from dealbot.sales_engine.twitter_bot import format_x_tweet
from dealbot.sales_engine.whatsapp_broadcaster import format_whatsapp_deal
from dealbot.sanitizers import sanitize_and_dedupe_deals
from dealbot.scrapers.aggregators import AggregatorDealScraper
from dealbot.web_exporter import deal_to_web_json, extract_asin, sync_price_sightings_cache


def test_foreign_amazon_tag_always_overwritten(monkeypatch):
    monkeypatch.setenv("AMAZON_TAG", "ourtag-21")
    monkeypatch.delenv("AMAZON_AFFILIATE_TAG", raising=False)
    monkeypatch.delenv("AMAZON_PARTNER_TAG", raising=False)

    foreign = "https://www.amazon.in/dp/B0BS1QCFHX?tag=evilcomp-21&ascsubtag=old"
    fixed_pub = _build_amazon_affiliate_url(foreign, deal_id="amz-B0BS1QCFHX", category="audio")
    assert "tag=ourtag-21" in fixed_pub
    assert "evilcomp-21" not in fixed_pub

    fixed_feed = build_canonical_affiliate_url("B0BS1QCFHX", raw_url=foreign, subtag="bb-feed")
    assert "tag=ourtag-21" in fixed_feed
    assert "evilcomp-21" not in fixed_feed
    assert "ascsubtag=bb-feed" in fixed_feed

    # Non-Amazon URL must NOT be turned into fake amazon.in link
    fk = build_canonical_affiliate_url("fk-ABC1234567", raw_url="https://www.flipkart.com/item/p/itm123?pid=123")
    assert "amazon.in" not in fk

    # send_telegram_deal inline button must also overwrite foreign tag=
    deal = Deal(
        id="amz-B0BS1QCFHX",
        retailer="Amazon",
        title="Sony WH-1000XM5 Headphones",
        url=foreign,
        current_price="₹24,990",
        original_price="₹34,990",
        discount_percent=29,
        category="audio",
    )
    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {"result": {"message_id": 77}}
    with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "@chan"}), \
         patch("dealbot.publisher.safe_telegram_post", return_value=ok_resp) as mock_post:
        ok, _, caption = send_telegram_deal(deal, dry_run=False)
    assert ok is True
    payload = mock_post.call_args.kwargs.get("payload") or mock_post.call_args[1]["payload"]
    assert "evilcomp-21" not in caption
    assert "evilcomp-21" not in str(payload.get("reply_markup"))
    assert "tag=ourtag-21" in str(payload.get("reply_markup"))


def test_monetizer_shorteners_spoofing_and_cuelinks_guards(monkeypatch, tmp_path):
    # Exact/suffix host matching blocks spoofed domains
    assert detect_store("https://myamazon.evil.com/dp/B0BS1QCFHX") == "myamazon.evil.com"
    assert detect_store("https://amzn.in/d/abc123") == "amazon"
    assert detect_store("https://amzn.eu/d/abc123") == "amazon"

    # Foreign / cid-less clnk.in must NOT be marked monetized
    monkeypatch.setenv("CUELINKS_PUB_ID", DEFAULT_CUELINKS_CID)
    monkeypatch.delenv("CUELINKS_CHANNEL_APPROVED", raising=False)
    clnk_res = monetize_url("https://clnk.in/unknown123", allow_unshorten=False)
    assert clnk_res.is_monetized is False

    # Pre-wrapped linksredirect to unapproved store must NOT bypass guard
    bad_wrap = f"https://linksredirect.com/?cid={DEFAULT_CUELINKS_CID}&url=https%3A%2F%2Fwww.flipkart.com%2Fp%2Fitm123"
    assert monetize_url(bad_wrap, allow_unshorten=False).is_monetized is False

    # CUELINKS_CHANNEL_APPROVED=false must block even pre-wrapped verified store
    good_wrap = f"https://linksredirect.com/?cid={DEFAULT_CUELINKS_CID}&url=https%3A%2F%2Fwww.tatacliq.com%2F"
    monkeypatch.setenv("CUELINKS_CHANNEL_APPROVED", "false")
    assert monetize_url(good_wrap, allow_unshorten=False).is_monetized is False

    # Env-driven CUELINKS_APPROVED_DOMAINS enables future India campaigns cleanly (keyless cid=343988)
    monkeypatch.delenv("CUELINKS_CHANNEL_APPROVED", raising=False)
    monkeypatch.setenv("CUELINKS_APPROVED_DOMAINS", "acer.com, agarolifestyle.com, ageasy.in, aubank.in")
    assert "acer.com" in get_approved_cuelinks_domains()
    assert is_verified_cuelinks_domain("https://www.acer.com/in-en/laptops") is True
    acer_res = monetize_url("https://www.acer.com/in-en/laptops", channel="web", allow_unshorten=False)
    assert acer_res.is_monetized is True
    assert f"cid={DEFAULT_CUELINKS_CID}" in acer_res.monetized_url

    # SQLite unshortener TTL expiry works (evict in-memory cache so SQLite TTL check is exercised directly)
    from dealbot.monetizer import _MEMORY_URL_CACHE
    db = tmp_path / "cache.sqlite3"
    cache_unshortened_url("https://amzn.to/ttltest", "https://www.amazon.in/dp/B0BS1QCFHX", ttl_seconds=60, db_path=str(db))
    _MEMORY_URL_CACHE.pop("https://amzn.to/ttltest", None)
    assert get_cached_unshortened_url("https://amzn.to/ttltest", db_path=str(db)) == "https://www.amazon.in/dp/B0BS1QCFHX"
    with sqlite3.connect(db) as conn:
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("UPDATE unshortened_url_cache SET created_at = ? WHERE short_url = ?", (old_ts, "https://amzn.to/ttltest"))
    assert get_cached_unshortened_url("https://amzn.to/ttltest", db_path=str(db)) is None

    # Safe template substitution does not crash on extra braces
    monkeypatch.delenv("CUELINKS_PUB_ID", raising=False)
    monkeypatch.setenv("AFFILIATE_REDIRECT_TEMPLATE", "https://redir.example/?u={url}&s={subid}&extra={unused}")
    t_res = monetize_url("https://www.nykaa.com/p/123", allow_unshorten=False)
    assert t_res.is_monetized is True
    assert "extra={unused}" in t_res.monetized_url


def test_aggregators_never_use_numeric_pub_id_as_api_token(monkeypatch):
    monkeypatch.setenv("CUELINKS_PUB_ID", "343988")
    monkeypatch.setenv("EARNKARO_ID", "99999")
    monkeypatch.delenv("CUELINKS_API_TOKEN", raising=False)
    monkeypatch.delenv("CUELINKS_API_KEY", raising=False)
    monkeypatch.delenv("EARNKARO_API_TOKEN", raising=False)
    scraper = AggregatorDealScraper()
    assert scraper.cuelinks_token == ""
    assert scraper.earnkaro_token == ""


def test_sync_price_sightings_cache_uses_product_id_column(tmp_path):
    store = StateStore(str(tmp_path / "state.sqlite3"))
    store.note_price("amz-B0BS1QCFHX", 1999)
    store.note_price("amz-B0BS1QCFHX", 1499)
    with store._connect() as conn:
        sync_price_sightings_cache(conn)
        row = conn.execute("SELECT canonical_id, min_price, max_price FROM price_sightings WHERE canonical_id = 'amazon:B0BS1QCFHX'").fetchone()
    assert row == ("amazon:B0BS1QCFHX", 1499, 1999)


def test_no_fake_atl_or_ratings_or_mrp():
    deal = Deal(
        id="amz-B0TEST9999",
        retailer="Amazon",
        title="Generic Widget",
        url="https://www.amazon.in/dp/B0TEST9999",
        current_price="₹500",
        original_price="₹5,000",
        discount_percent=90,
        effective_price=500,
    )
    w = deal_to_web_json(deal, score=70, price_sightings=None)
    assert w["price_context"] == "normal"  # No price_sightings -> must NOT claim all_time_low
    assert w["mrp"] == 5000  # Must NOT rewrite MRP synthetically

    # extract_asin must NOT match arbitrary 10-letter uppercase English words
    assert extract_asin("https://example.com/ELECTRONIC/deal") is None

    # Compliance schema keeps None rating/review_count when absent
    c = to_bharatbazaro_schema({"asin": "B0TEST9999", "title": "Widget", "price": 500})
    assert c["rating"] is None
    assert c["review_count"] is None

    # Feed exporter keeps None rating & flags placeholder titles
    cd = transform_to_canonical_deal({"asin": "B0TEST9999", "live_price": 500, "mrp": 1000}, datetime.now(timezone.utc))
    assert cd["rating"] is None
    assert cd["has_real_title"] is False


def test_sanitizers_prefers_median_90d_and_bank_min_cart():
    cleaned = sanitize_and_dedupe_deals([{
        "asin": "B0TEST1234",
        "title": "Test Item",
        "effective_price": 800,
        "mrp": 2000,
        "median_90d": 1000,
        "days_tracked": 15,
        "is_historical_min": True,
    }])
    assert cleaned[0]["discount_pct"] == 20  # vs median_90d 1000, NOT vs inflated MRP 2000

    # Bare % bank offer below ₹2,500 should not assume eligibility
    assert calculate_bank_offer(1000, "10% Instant Discount on SBI Credit Card") is None
    assert calculate_bank_offer(5000, "10% Instant Discount on SBI Credit Card") is not None


def test_twitter_tco_length_and_disclosures_across_formatters(monkeypatch):
    monkeypatch.setenv("AMAZON_TAG", "dammaiprasad-21")
    deal = Deal(
        id="amz-B0B1234567",
        retailer="Amazon",
        title="Very Long Product Name " * 10,
        url="https://www.amazon.in/dp/B0B1234567?tag=dammaiprasad-21",
        current_price="₹999",
        original_price="₹2,999",
        discount_percent=67,
        is_loot=True,
    )
    tweet = format_x_tweet(deal)
    weighted = len(re.sub(r"https?://\S+", "x" * 23, tweet))
    assert weighted <= 280
    assert "#ad" in tweet
    assert "tag=dammaiprasad-21" in tweet
    assert "ascsubtag=" in tweet

    # WhatsApp broadcaster disclosure
    wa = format_whatsapp_deal(deal)
    assert "#ad" in wa
    assert "As an Amazon Associate I earn from qualifying purchases." in wa
    assert "IST" in wa

    # Hinglish Top 5 disclosure
    ht5 = format_hinglish_whatsapp_top5([{"title": "Soap", "price": 99, "discount": 40}])
    assert "#ad" in ht5
    assert "As an Amazon Associate I earn from qualifying purchases." in ht5

    # Bundles: no false Free Delivery claim + exact disclosure + wa_bundle re-tagging
    d2 = Deal(
        id="amz-B0B7654321",
        retailer="Amazon",
        title="Tata Tea Gold 250g",
        url="https://www.amazon.in/dp/B0B7654321?tag=dammaiprasad-21&ascsubtag=bot_tg_old",
        current_price="₹110",
        original_price="₹170",
        discount_percent=35,
        category="grocery",
    )
    d3 = Deal(
        id="amz-B0B9999999",
        retailer="Amazon",
        title="Dettol Soap Pack of 3",
        url="https://www.amazon.in/dp/B0B9999999?tag=dammaiprasad-21&ascsubtag=bot_tg_old",
        current_price="₹95",
        original_price="₹150",
        discount_percent=36,
        category="grocery",
    )
    bundle = generate_budget_bundle([d2, d3], max_price=199, count=5)
    assert bundle is not None
    assert "Free Delivery Eligible" not in bundle.title
    tg_b = format_bundle_telegram_message(bundle)
    wa_b = format_bundle_whatsapp_message(bundle)
    assert "As an Amazon Associate I earn from qualifying purchases." in tg_b
    assert "As an Amazon Associate I earn from qualifying purchases." in wa_b
    assert "bot_wa_bun" in wa_b
    assert "&amp;ascsubtag=" in tg_b


def test_digest_disclosure_and_private_chat_share_link(tmp_path, monkeypatch):
    store = StateStore(str(tmp_path / "digest.sqlite3"))
    for i in range(1, 4):
        store.mark_posted(
            deal_id=f"amz-B00000000{i}",
            retailer="Amazon",
            chat_id="-100123456",
            message_id=10 + i,
            caption=f"🔥\n<b>Product {i} Widget</b>\n₹499",
            price=499,
            discount=50,
            canonical_product_id=f"amazon:B00000000{i}",
        )
    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {"result": {"message_id": 99}}
    with patch("dealbot.publisher.safe_telegram_post", return_value=ok_resp) as mock_post:
        sent = send_top_live_deals_digest(store, chat_id="-100123456", token="tok", dry_run=False)
    assert sent is True
    text = (mock_post.call_args_list[0].kwargs.get("payload") or mock_post.call_args_list[0][1]["payload"])["text"]
    assert "#ad" in text
    assert "As an Amazon Associate I earn from qualifying purchases." in text
    assert "ascsubtag=tg-digest" in text


def test_deal_ingestion_blocks_unmonetized_non_amazon(tmp_path):
    engine = DealIngestionEngine(db_path=tmp_path / "di.sqlite3", json_path=tmp_path / "ld.json")
    with pytest.raises(ValueError, match="unmonetized|non-Amazon"):
        engine.upsert_deal({
            "canonical_id": "myntra-12345",
            "title": "Myntra Shirt",
            "merchant": "myntra",
            "price": 799,
            "affiliate_url": "https://www.myntra.com/shirt/12345",
        })


def test_gemini_default_and_requirements_and_cpl_helper(monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    assert DEFAULT_GEMINI_MODEL == "gemini-3.5-flash-lite" or "gemini-3.5" in DEFAULT_GEMINI_MODEL
    req_txt = (Path(__file__).resolve().parent.parent / "dealbot" / "requirements.txt").read_text(encoding="utf-8")
    assert "requests-oauthlib" in req_txt
    assert get_cpl_payout("nonexistent") is None

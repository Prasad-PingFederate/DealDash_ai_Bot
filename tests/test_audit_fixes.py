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


def test_seo_hardening_robots_vercel_webp_and_ssg(tmp_path, monkeypatch):
    import json as _json
    from dealbot.ssg_engine import (
        PAGE_CONFIGS,
        build_head_html,
        filter_deals_for_page,
        render_product_page_html,
        update_sitemap_xml,
    )

    repo_root = Path(__file__).resolve().parent.parent

    # 1. DealDashAI internal dashboard robots.txt & vercel.json noindex + security headers + cleanUrls=false
    for rpath in (repo_root / "public" / "robots.txt", repo_root / "dealbot" / "public" / "robots.txt"):
        rtxt = rpath.read_text(encoding="utf-8")
        assert "Disallow: /" in rtxt
    for vpath in (repo_root / "vercel.json", repo_root / "dealbot" / "vercel.json"):
        vcfg = _json.loads(vpath.read_text(encoding="utf-8"))
        assert vcfg.get("cleanUrls") is False
        assert vcfg.get("regions") == ["bom1"]
        hdrs = {h["key"]: h["value"] for h in vcfg["headers"][0]["headers"]}
        assert "noindex" in hdrs["X-Robots-Tag"]
        assert hdrs["X-Content-Type-Options"] == "nosniff"
        assert hdrs["X-Frame-Options"] == "DENY"
        assert "Strict-Transport-Security" in hdrs
        assert "Content-Security-Policy" in hdrs
        assert "Permissions-Policy" in hdrs
        assert "s-maxage=" in hdrs["Cache-Control"]
    srv_txt = (repo_root / "server.mjs").read_text(encoding="utf-8")
    assert "content-security-policy" in srv_txt
    assert "collections/loot-of-the-day.html" not in srv_txt
    main_txt = (repo_root / "dealbot" / "main.py").read_text(encoding="utf-8")
    assert '"Content-Security-Policy"' in main_txt

    # 2. og-banner.webp exists alongside untouched og-banner.png and is smaller
    png_p = repo_root / "og-banner.png"
    webp_p = repo_root / "og-banner.webp"
    assert png_p.exists() and webp_p.exists()
    assert webp_p.stat().st_size < png_p.stat().st_size

    # 3. ATL requires sighting_count >= 3 and real price range (stops 160/160 fake ATL)
    d = Deal(
        id="amz-B0ATLTEST1",
        retailer="Amazon",
        title="Sony Headset",
        url="https://www.amazon.in/dp/B0ATLTEST1",
        current_price="₹1,000",
        original_price="₹2,000",
        discount_percent=50,
        effective_price=1000,
    )
    w_single = deal_to_web_json(d, score=80, price_sightings={"min_price": 1000, "max_price": 1000, "avg_price": 1000, "sighting_count": 1})
    assert w_single["price_context"] == "normal"
    w_real = deal_to_web_json(d, score=80, price_sightings={"min_price": 1000, "max_price": 1500, "avg_price": 1300, "sighting_count": 4})
    assert w_real["price_context"] == "all_time_low"

    # 4. SSG head: non-blocking fonts, hreflang en-IN, root-relative /style.css, env-driven GA/AW/GSV hooks
    monkeypatch.setenv("GA_MEASUREMENT_ID", "G-TEST1234")
    monkeypatch.setenv("GOOGLE_ADS_ID", "AW-999999")
    monkeypatch.setenv("GOOGLE_SITE_VERIFICATION", "gsv-token")
    head = build_head_html(PAGE_CONFIGS[0], [])
    assert 'hreflang="en-IN"' in head
    assert 'rel="preload" as="style"' in head
    assert 'href="/style.css"' in head
    assert "G-TEST1234" in head and "AW-999999" in head and "gsv-token" in head
    assert all(len(c["title"]) <= 70 for c in PAGE_CONFIGS)

    # 5. Strict pocket-store price cap (never backfills ₹2,000 onto under-99)
    under99_cfg = next(c for c in PAGE_CONFIGS if c["filename"] == "under-99.html")
    strict = filter_deals_for_page(under99_cfg, [
        {"asin": "B0CHEAP001", "effective_price": 79, "title": "Cable"},
        {"asin": "B0PRICY001", "effective_price": 2499, "title": "Headphones"},
    ])
    assert [x["asin"] for x in strict] == ["B0CHEAP001"]

    # 6. Product page honesty: no fake 4.3/150/hist_avg/2026-12-31, accurate breadcrumb, encoded WA, upfront disclosure, legal footer
    prod = render_product_page_html({
        "asin": "B0PRODTEST",
        "title": "Philips Air Fryer HD9200",
        "category": "Home & Kitchen",
        "brand": "Philips",
        "effective_price": 4999,
        "mrp": 9995,
        "discount_pct": 50,
        "affiliate_url": "https://www.amazon.in/dp/B0PRODTEST?tag=dammaiprasad-21&linkCode=ll1",
        "is_fresh": True,
    }, [], {})
    assert 'lang="en-IN"' in prod
    assert 'hreflang="en-IN"' in prod
    assert 'rel="preload" as="style"' in prod
    assert 'href="/style.css"' in prod
    assert "https://bharatbazaro.com/home.html" in prod
    assert "2026-12-31" not in prod
    assert "aggregateRating" not in prod
    assert "150 reviews" not in prod
    assert "90-Day" not in prod
    assert "Grab Diwali Deal" not in prod
    assert "privacy-policy.html" in prod and "affiliate-disclosure.html" in prod
    assert prod.index("As an Amazon Associate I earn from qualifying purchases.") < prod.index("Grab Deal on Amazon.in")
    assert "api.whatsapp.com/send?text=Check%20this%20deal" in prod
    # Placeholder title must be noindex, follow and omit Offers if stale
    stale_ph = render_product_page_html({"asin": "B0PLACEHLD", "title": "Amazon Deal B0PLACEHLD", "effective_price": 500, "is_fresh": False}, [], {})
    assert "noindex, follow" in stale_ph
    assert '"@type": "Offer"' not in stale_ph

    # 7. Sitemap skips noindex files and includes trust + real deal pages with real mtime
    (tmp_path / "deal").mkdir()
    (tmp_path / "privacy-policy.html").write_text("<html><body>Privacy</body></html>", encoding="utf-8")
    (tmp_path / "deal" / "B0INDEX123.html").write_text("<html><head><meta name='robots' content='index, follow'></head></html>", encoding="utf-8")
    (tmp_path / "deal" / "B0NOIDX123.html").write_text("<html><head><meta name='robots' content='noindex, follow'></head></html>", encoding="utf-8")
    update_sitemap_xml(tmp_path, ["B0INDEX123", "B0NOIDX123"])
    sm = (tmp_path / "sitemap.xml").read_text(encoding="utf-8")
    assert "privacy-policy.html" in sm
    assert "B0INDEX123.html" in sm
    assert "B0NOIDX123.html" not in sm
    assert "under-199.html" in sm


def test_health_ai_scraper_and_feed_richness_fixes(monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import MagicMock, patch
    from dealbot.ai_copywriter import AICopywriter
    from dealbot.expiry_checker import _detect_amazon_stock_status, enrich_amazon_deal
    from dealbot.feed_exporter import transform_to_canonical_deal
    from dealbot.sources import DEFAULT_EXTRA_FEED, clean_title
    from dealbot.web_exporter import detect_brand, map_ui_category, strip_title_prefixes

    # 1. Dead r/IndiaDeals RSS disabled by default
    assert DEFAULT_EXTRA_FEED == ""

    # 2. Gemini uses thinkingLevel=minimal (not deprecated thinkingBudget=0)
    monkeypatch.setenv("GEMINI_API_KEY", "test-gem-key")
    monkeypatch.delenv("HERMES_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    cw = AICopywriter(api_key="test-gem-key", model="gemini-3.5-flash-lite")
    ok_gem = MagicMock(status_code=200)
    ok_gem.json.return_value = {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
    with patch("dealbot.ai_copywriter.requests.post", return_value=ok_gem) as m_post:
        assert cw._call_gemini("hi") == "ok"
    g_cfg = m_post.call_args.kwargs["json"]["generationConfig"]
    assert g_cfg["thinkingConfig"] == {"thinkingLevel": "minimal"}

    # 3. OpenRouter uses <=3 fallback models, no dead models, and retries HTTP 400 with minimal payload
    monkeypatch.setenv("AI_PROVIDER", "hermes")
    monkeypatch.setenv("HERMES_API_KEY", "test-or-key")
    monkeypatch.delenv("HERMES_MODEL", raising=False)
    cw_or = AICopywriter(api_key="", provider="hermes")
    r_400 = MagicMock(status_code=400, text='{"error":"invalid"}')
    r_200 = MagicMock(status_code=200)
    r_200.json.return_value = {"choices": [{"message": {"content": "hello"}}]}
    with patch("dealbot.ai_copywriter.requests.post", side_effect=[r_400, r_200]) as m_or:
        assert cw_or._call_hermes("hi") == "hello"
    first_payload = m_or.call_args_list[0].kwargs["json"]
    second_payload = m_or.call_args_list[1].kwargs["json"]
    assert len(first_payload["models"]) <= 3
    for dead in ("google/gemma-3-27b-it:free", "nousresearch/hermes-3-llama-3.1-405b:free", "meta-llama/llama-3.3-70b-instruct:free"):
        assert dead not in first_payload["models"]
    assert "reasoning" not in second_payload and "models" not in second_payload

    # 4. Health check script uses thinkingLevel=minimal and <=3 OpenRouter fallback models
    import scripts.health_check as hc
    hc_src = Path(hc.__file__).read_text(encoding="utf-8")
    assert '"thinkingLevel": "minimal"' in hc_src
    assert "thinkingBudget" not in hc_src
    assert "google/gemma-3-27b-it:free" not in hc_src
    assert "meta-llama/llama-3.3-70b-instruct:free" not in hc_src

    # 5. Amazon stock detector sees availability past 80KB & flags CAPTCHA honestly
    padded_html = ("x" * 90000) + '<div id="availability"><span>In stock</span></div><input id="add-to-cart-button" type="submit">'
    assert _detect_amazon_stock_status(padded_html) == "in_stock"
    cap_resp = MagicMock(status_code=200, text="<html><title>Amazon.in</title>validateCaptcha automated access</html>")
    with patch("dealbot.expiry_checker.requests.get", return_value=cap_resp):
        cap_res = enrich_amazon_deal("https://www.amazon.in/dp/B09K7RLCPL")
    assert cap_res["stock_status"] == "unknown"
    assert cap_res["blocked"] is True

    # 6. Title cleaning, missing household brands, and smart-home category accuracy
    assert clean_title("[HDFC CC] LOOT ALERT: Sony WH-CH520 Headphones Rs. 3,499 @ Amazon") == "Sony WH-CH520 Headphones"
    assert strip_title_prefixes("[ICICI CC] LOOT ALERT: Philips Fryer ₹4,499 @ Amazon") == "Philips Fryer"
    assert detect_brand("Mi 10000mAH Power Bank 3i") == "Mi"
    assert detect_brand("TP-Link Archer AX12 WiFi 6 Router") == "TP-Link"
    assert detect_brand("Kellogg's Muesli 0% Added Sugar 750g") == "Kellogg's"
    assert detect_brand("Scotch-Brite 2-in-1 Bucket Spin Mop") == "Scotch-Brite"
    assert detect_brand("Presto! Oxo-Biodegradable Garbage Bags") == "Presto"
    assert map_ui_category("home", "TP-Link Tapo C200 WiFi Security Camera") == "Electronics & Audio"
    assert map_ui_category("home", "Wipro Garnet 9W Smart LED Bulb") == "Electronics & Audio"

    # 7. Rich SEO fields preserved honestly in live_deals.json and deals_feed.json
    d = Deal(
        id="amz-B0RICH0001",
        retailer="Amazon",
        title="TP-Link Tapo C200 WiFi Security Camera",
        url="https://www.amazon.in/dp/B0RICH0001",
        current_price="₹1,499",
        original_price="₹3,499",
        discount_percent=57,
        effective_price=1499,
        category="home",
    )
    w = deal_to_web_json(
        d,
        score=85,
        price_sightings={
            "min_price": 1499,
            "max_price": 1999,
            "avg_price": 1750,
            "sighting_count": 3,
            "first_seen_at": "2026-11-01 08:00:00",
            "last_seen_at": "2026-11-15 08:00:00",
        },
    )
    assert w["brand"] == "TP-Link"
    assert w["category"] == "Electronics & Audio"
    assert w["sighting_count"] == 3
    assert w["tracked_days"] == 15
    assert w["mrp_verified"] is True
    assert w["price_context"] == "all_time_low"
    assert w["store"] == "amazon"
    # Non-Amazon deal must not get mislabelled id="amazon:..."
    d_non_amz = Deal(
        id="cl-12345",
        retailer="Tata CLiQ",
        title="Fossil Watch",
        url="https://www.tatacliq.com/fossil-watch/p-mp000001",
        current_price="₹4,999",
        original_price="₹9,999",
        discount_percent=50,
    )
    w_non_amz = deal_to_web_json(d_non_amz, score=75)
    assert not w_non_amz["id"].startswith("amazon:")
    assert w_non_amz["store"] == "tatacliq"

    cd = transform_to_canonical_deal(w, datetime.now(timezone.utc))
    assert cd["brand"] == "TP-Link"
    assert cd["sighting_count"] == 3
    assert cd["tracked_days"] == 15
    assert cd["mrp_verified"] is True
    assert cd["savings_inr"] == 2000
    assert cd["price_context"] == "all_time_low"

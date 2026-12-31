"""A price may only be shown when it was read on Amazon in the last 24 hours."""
import json
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from dealbot.expiry_checker import enrich_amazon_deal, reverify_active_deals
from dealbot.feed_exporter import load_raw_active_deals, transform_to_canonical_deal
from dealbot.main import verify_and_enrich_deal
from dealbot.models import Deal
from dealbot.publisher import StateStore, format_hinglish_whatsapp_top5, send_telegram_deal

ASIN = "B08X3Q32H6"
BLOCKED = {"stock_status": "unknown", "live_price": None}


def _page(price, **extra):
    return {"stock_status": "in_stock", "live_price": price, "effective_price": None, "mrp": None, **extra}


def _deal(**extra):
    base = dict(
        id=f"amz-{ASIN}", retailer="Amazon", title="Timex Fria Watch Rs.3,382 @ Amazon",
        url=f"https://www.amazon.in/dp/{ASIN}", current_price="₹3,382", original_price="₹6,995",
        discount_percent=52, coupon_discount=200, coupon_text="Apply ₹200 coupon", bank_offer="10% off on SBI",
        price_note="Lowest price", is_loot=True, canonical_product_id=f"amazon:{ASIN}",
    )
    return Deal(**{**base, **extra})


@pytest.fixture
def store(tmp_path):
    return StateStore(str(tmp_path / "state.sqlite3"))


def _row(store):
    with store._connect() as conn:
        return conn.execute("SELECT price, posted_price, price_verified_at, status FROM posted_deals").fetchone()


def _post(store, price=3382, verified=False):
    store.mark_posted(f"amz-{ASIN}", "Amazon", chat_id="-100", message_id=5, caption="<b>Timex Fria Watch</b>",
                      canonical_product_id=f"amazon:{ASIN}", price=price, discount=52, price_verified=verified)


def test_unconfirmed_deal_is_posted_without_any_price(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:fake")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"result": {"message_id": 7}}
    with patch("dealbot.publisher.safe_telegram_post", return_value=resp) as post:
        ok, _, caption = send_telegram_deal(_deal(), dry_run=False)
    assert ok is True
    sent = json.dumps(post.call_args[1]["payload"], ensure_ascii=False)
    for claim in ("₹", "3,382", "3382", "6,995", "% OFF", "52%", "coupon", "SBI", "Lowest", "LOOT ALERT", "accurate as of", "%E2%82%B9"):
        assert claim not in sent, claim
    assert "Check today's price on Amazon" in caption
    assert "<b>Timex Fria Watch</b>" in caption
    assert "As an Amazon Associate I earn from qualifying purchases." in caption


def test_live_price_replaces_the_feed_price_and_is_marked_confirmed(store):
    deal = _deal(current_price="₹4,000")
    with patch("dealbot.main.inspect_stock", return_value="in_stock"), \
         patch("dealbot.main.enrich_amazon_deal", return_value=_page(3500, mrp=6995, rating=4.2, review_count=900)):
        assert verify_and_enrich_deal(deal, store) is True
    assert deal.current_price == "₹3,500" and deal.price_verified is True
    # Amazon's page shows no coupon, so the feed's coupon must not lower the price
    assert deal.coupon_discount is None and deal.effective_price is None


def test_blocked_check_never_confirms_a_price(store, monkeypatch):
    deal = _deal()
    monkeypatch.delenv("ALLOW_UNKNOWN_STOCK_POST", raising=False)
    with patch("dealbot.main.inspect_stock", return_value="unknown"):
        assert verify_and_enrich_deal(deal, store) is False
    assert deal.price_verified is False

    # Even if explicitly allowed to post unknown stock, price stays unconfirmed.
    deal2 = _deal()
    monkeypatch.setenv("ALLOW_UNKNOWN_STOCK_POST", "true")
    with patch("dealbot.main.inspect_stock", return_value="unknown"):
        assert verify_and_enrich_deal(deal2, store) is True
    assert deal2.price_verified is False


def test_recheck_saves_the_real_price_and_time(store):
    _post(store)
    assert _row(store)[2] is None
    with patch("dealbot.expiry_checker.enrich_amazon_deal", return_value=_page(3600, mrp=4000)):
        assert reverify_active_deals(store, sleep_sec=0)["live"] == 1
    price, posted_price, verified_at, _ = _row(store)
    assert (price, posted_price) == (3600, 3382) and verified_at


def test_blocked_recheck_keeps_price_unconfirmed(store):
    _post(store)
    with patch("dealbot.expiry_checker.enrich_amazon_deal", return_value=dict(BLOCKED)):
        summary = reverify_active_deals(store, sleep_sec=0)
    assert summary["unknown"] == 1 and summary["live"] == 0
    assert _row(store)[2] is None


def test_price_rise_is_still_measured_from_the_posted_price(store):
    _post(store, verified=True)
    with patch("dealbot.expiry_checker.enrich_amazon_deal", return_value=_page(4516)):
        reverify_active_deals(store, sleep_sec=0)
        assert _row(store)[0] == 4516
        assert reverify_active_deals(store, sleep_sec=0)["spiked"] == 1
    assert _row(store)[3] == "expired"
    # The old feed price must not look like a new price drop
    assert store.is_posted(f"amz-{ASIN}", current_price=3382) is True


def test_feed_carries_the_real_check_time(store, tmp_path):
    now = datetime.now(timezone.utc)
    _post(store)
    raw = load_raw_active_deals(tmp_path / "state.sqlite3", tmp_path)
    assert transform_to_canonical_deal(raw[0], now)["price_verified_at_epoch"] == 0
    store.save_live_price(f"amz-{ASIN}", _page(3600, mrp=3650))
    out = transform_to_canonical_deal(load_raw_active_deals(tmp_path / "state.sqlite3", tmp_path)[0], now)
    # Price and MRP come from the same Amazon page (Milton set: site said MRP 3,878, Amazon 1,767)
    assert (out["effective_price"], out["mrp"]) == (3600, 3650)
    assert abs(out["price_verified_at_epoch"] - time.time()) < 120


def _amazon_html(own_price_block):
    return (
        '<div>Sponsored <span class="a-price"><span class="a-price-whole">3,625</span></span></div>'
        '<span id="productTitle">Milton Pro Cook Cookware Set</span>'
        + own_price_block + '<div id="other_feature_div"></div><input id="add-to-cart-button" value="Add to Cart">'
    )


@pytest.mark.parametrize("block, price, mrp", [
    ('<div id="corePriceDisplay_desktop_feature_div"><span class="a-price"><span class="a-price-whole">1,749</span></span>'
     '<span class="a-price a-text-price"><span class="a-offscreen">₹349.80</span></span> / count '
     'M.R.P.: <span class="a-price a-text-price"><span class="a-offscreen">₹1,767</span></span></div>', 1749, 1767),
    # Own price box missing and more than one price on the page: no price at all
    ('<span class="a-price"><span class="a-price-whole">1,749</span></span>', None, None),
])
def test_sponsored_product_price_is_never_used(block, price, mrp):
    page = MagicMock(status_code=200, text=_amazon_html(block))
    with patch("dealbot.expiry_checker.requests.get", return_value=page):
        out = enrich_amazon_deal("https://www.amazon.in/dp/B0CSYYQ82J")
    assert (out["live_price"], out["mrp"]) == (price, mrp)


def test_digest_lists_unconfirmed_deals_without_price(store):
    _post(store)
    deal = store.get_top_live_deals_today()[0]
    assert deal["price"] is None and deal["discount"] is None
    text = format_hinglish_whatsapp_top5([deal])
    assert "₹" not in text and "%" not in text

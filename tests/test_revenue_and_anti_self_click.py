"""Unit tests verifying anti-self-click guards, preview disabling, Cuelinks approval gating,
0%-commission exclusion, high-commission ranking, valid BharatBazaro URLs, and reverify_active_deals.

Compatible with both `pytest` (GitHub Actions) and stdlib `python3 -m unittest`.
"""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Allow running under bare Python 3 stdlib (when third-party `requests` or `dotenv` isn't installed)
if "requests" not in sys.modules:
    _req = types.ModuleType("requests")

    class _RequestException(Exception):
        pass

    _req.RequestException = _RequestException
    _req.Response = object
    _req.exceptions = types.SimpleNamespace(RequestException=_RequestException)
    _req.get = MagicMock()
    _req.post = MagicMock()
    _req.head = MagicMock()

    class _Session:
        def get(self, *a, **kw):
            return _req.get(*a, **kw)

        def post(self, *a, **kw):
            return _req.post(*a, **kw)

        def head(self, *a, **kw):
            return _req.head(*a, **kw)

    _req.Session = _Session
    sys.modules["requests"] = _req

if "dotenv" not in sys.modules:
    _dotenv = types.ModuleType("dotenv")
    _dotenv.load_dotenv = lambda *a, **kw: None
    sys.modules["dotenv"] = _dotenv

from dealbot.agent import DealAgent, score_deal
from dealbot.expiry_checker import (
    enrich_amazon_deal,
    inspect_stock,
    is_blocked_self_fetch_url,
    mark_telegram_deal_expired,
    mark_telegram_deal_price_spike,
    reverify_active_deals,
    strip_affiliate_tracking_for_fetch,
)
from dealbot.models import Deal
from dealbot.monetizer import monetize_url
from dealbot.publisher import StateStore, send_telegram_deal
from dealbot.sales_engine.bundles import generate_budget_bundle
from dealbot.sales_engine.twitter_bot import format_x_tweet
from dealbot.sales_engine.whatsapp_broadcaster import format_whatsapp_deal
from dealbot.scrapers.community import CommunityChannelScraper
from dealbot.web_exporter import sync_telegram_deals_from_dealdash


class TestAntiSelfClickAndMonetization(unittest.TestCase):
    def test_strip_affiliate_tracking_for_fetch_amazon_and_flipkart(self):
        amz_tagged = (
            "https://www.amazon.in/Sony-Headphones/dp/B0BS1QCFHX"
            "?tag=dammaiprasad-21&linkCode=ll1&ascsubtag=bb-telegram&utm_source=tg"
        )
        clean_amz = strip_affiliate_tracking_for_fetch(amz_tagged)
        self.assertEqual(clean_amz, "https://www.amazon.in/dp/B0BS1QCFHX")
        self.assertNotIn("tag=", clean_amz)
        self.assertNotIn("ascsubtag=", clean_amz)
        self.assertNotIn("linkCode=", clean_amz)

        fk_tagged = (
            "https://www.flipkart.com/item/p/itm123"
            "?pid=ACCELEC123&lid=LST123&affid=myaff&affExtParam1=sub&utm_medium=social"
        )
        clean_fk = strip_affiliate_tracking_for_fetch(fk_tagged)
        self.assertIn("pid=ACCELEC123", clean_fk)
        self.assertIn("lid=LST123", clean_fk)
        self.assertNotIn("affid=", clean_fk)
        self.assertNotIn("utm_medium=", clean_fk)

    def test_blocked_self_fetch_hosts(self):
        self.assertTrue(is_blocked_self_fetch_url("https://bharatbazaro.com/deal/B0BS1QCFHX.html"))
        self.assertTrue(is_blocked_self_fetch_url("https://www.bharatbazaro.com/"))
        self.assertTrue(is_blocked_self_fetch_url("https://linksredirect.com/?cid=341273&url=foo"))
        self.assertTrue(is_blocked_self_fetch_url("https://amzn.to/3xyz"))
        self.assertFalse(is_blocked_self_fetch_url("https://www.amazon.in/dp/B0BS1QCFHX"))

    def test_inspect_stock_and_enrich_never_fetch_tagged_or_self_urls(self):
        mock_resp = MagicMock(status_code=200, text="<html><body>Add to Cart In stock</body></html>")
        with patch("dealbot.expiry_checker.requests.get", return_value=mock_resp) as mock_get:
            status = inspect_stock("https://www.amazon.in/dp/B0BS1QCFHX?tag=dammaiprasad-21&linkCode=ll1")
            self.assertEqual(status, "in_stock")
            called_url = mock_get.call_args[0][0]
            self.assertEqual(called_url, "https://www.amazon.in/dp/B0BS1QCFHX")
            self.assertNotIn("tag=", called_url)

            mock_get.reset_mock()
            enrich_amazon_deal("https://www.amazon.in/dp/B0BS1QCFHX?tag=dammaiprasad-21&ascsubtag=tg")
            called_url_2 = mock_get.call_args[0][0]
            self.assertEqual(called_url_2, "https://www.amazon.in/dp/B0BS1QCFHX")

            # Must make ZERO HTTP calls for bharatbazaro.com
            mock_get.reset_mock()
            self.assertEqual(inspect_stock("https://bharatbazaro.com/deal/B0BS1QCFHX.html"), "unknown")
            mock_get.assert_not_called()

    def test_reverify_active_deals_uses_tag_free_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(str(Path(tmp) / "state.sqlite3"))
            store.mark_posted(
                deal_id="amz-B0BS1QCFHX",
                retailer="Amazon",
                chat_id="@test",
                message_id=101,
                caption="Test deal",
                price=1000,
                canonical_product_id="amazon:B0BS1QCFHX",
            )
            fake_enrich = {"stock_status": "in_stock", "live_price": 1000, "effective_price": 1000}
            with patch("dealbot.expiry_checker.enrich_amazon_deal", return_value=fake_enrich) as mock_enr:
                summary = reverify_active_deals(store, max_checks=5, sleep_sec=0, dry_run=True)
            self.assertEqual(summary["checked"], 1)
            self.assertEqual(summary["live"], 1)
            called_url = mock_enr.call_args[0][0]
            self.assertEqual(called_url, "https://www.amazon.in/dp/B0BS1QCFHX")
            self.assertNotIn("tag=", called_url)

    def test_telegram_previews_disabled_on_send_and_edit(self):
        deal = Deal(
            id="amz-B0BS1QCFHX",
            retailer="Amazon",
            title="Dove Refreshing Body Wash 1L",
            url="https://www.amazon.in/dp/B0BS1QCFHX?tag=dammaiprasad-21",
            current_price="₹389",
            original_price="₹799",
            discount_percent=51,
            category="beauty",
            image_url=None,
        )
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"result": {"message_id": 42}}
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "tok123", "TELEGRAM_CHAT_ID": "@chan"}), \
             patch("dealbot.publisher.safe_telegram_post", return_value=ok_resp) as mock_post:
            ok, msg_id, _ = send_telegram_deal(deal, dry_run=False)
            self.assertTrue(ok)
            self.assertEqual(msg_id, 42)
            payload = mock_post.call_args.kwargs.get("payload") or mock_post.call_args[1]["payload"]
            self.assertIs(payload.get("disable_web_page_preview"), True)
            # Inline BharatBazaro button should link to /deal/B0BS1QCFHX.html
            buttons_blob = str(payload.get("reply_markup"))
            self.assertIn("https://bharatbazaro.com/deal/B0BS1QCFHX.html", buttons_blob)

        with patch("dealbot.publisher.safe_telegram_post", return_value=ok_resp) as mock_edit:
            mark_telegram_deal_expired("tok123", "@chan", 42, "Caption", is_photo=False)
            p1 = mock_edit.call_args.kwargs.get("payload") or mock_edit.call_args[1]["payload"]
            self.assertIs(p1.get("disable_web_page_preview"), True)

            mark_telegram_deal_price_spike("tok123", "@chan", 42, "Caption", 999, is_photo=False)
            p2 = mock_edit.call_args.kwargs.get("payload") or mock_edit.call_args[1]["payload"]
            self.assertIs(p2.get("disable_web_page_preview"), True)

    def test_cuelinks_unapproved_channel_341273_is_blocked(self):
        fk_url = "https://www.flipkart.com/item/p/itm123"
        verified_url = "https://www.tatacliq.com/p-mp000000012345"
        with patch.dict(os.environ, {"CUELINKS_PUB_ID": "341273"}, clear=False):
            os.environ.pop("CUELINKS_CHANNEL_APPROVED", None)
            os.environ.pop("FLIPKART_AFFILIATE_ID", None)
            os.environ.pop("FLIPKART_AFFID", None)
            os.environ.pop("EARNKARO_ID", None)
            os.environ.pop("AFFILIATE_REDIRECT_TEMPLATE", None)
            res = monetize_url(verified_url, allow_unshorten=False)
            self.assertFalse(res.is_monetized)
            self.assertNotIn("linksredirect.com", res.monetized_url)

        with patch.dict(os.environ, {"CUELINKS_PUB_ID": "341273", "CUELINKS_CHANNEL_APPROVED": "true"}, clear=False):
            res_fk = monetize_url(fk_url, allow_unshorten=False)
            self.assertFalse(res_fk.is_monetized)
            self.assertNotIn("linksredirect.com", res_fk.monetized_url)

            res_ok = monetize_url(verified_url, allow_unshorten=False)
            self.assertTrue(res_ok.is_monetized)
            self.assertIn("linksredirect.com/?cid=341273", res_ok.monetized_url)

    def test_zero_commission_blocked_and_high_commission_ranked_higher(self):
        phone = Deal(
            id="amz-B0PHONE001",
            retailer="Amazon",
            title="Apple iPhone 15 (128 GB) - Black",
            url="https://www.amazon.in/dp/B0PHONE001",
            current_price="₹54,999",
            original_price="₹79,900",
            discount_percent=31,
            category="mobiles",
        )
        gift_card = Deal(
            id="amz-B0GIFTCARD",
            retailer="Amazon",
            title="Amazon Pay e-Gift Card ₹1,000",
            url="https://www.amazon.in/dp/B0GIFTCARD",
            current_price="₹950",
            original_price="₹1,000",
            discount_percent=5,
            category="gift_cards",
        )
        fashion = Deal(
            id="amz-B0FASHION1",
            retailer="Amazon",
            title="Puma Men Running Shoes",
            url="https://www.amazon.in/dp/B0FASHION1",
            current_price="₹1,999",
            original_price="₹4,999",
            discount_percent=60,
            category="fashion",
            image_url="https://img.example/shoes.jpg",
        )
        electronics = Deal(
            id="amz-B0ELECTRO1",
            retailer="Amazon",
            title="boAt Rockerz Bluetooth Headphones",
            url="https://www.amazon.in/dp/B0ELECTRO1",
            current_price="₹1,999",
            original_price="₹4,999",
            discount_percent=60,
            category="electronics",
            image_url="https://img.example/hp.jpg",
        )

        self.assertLess(score_deal(phone, [], slot="night").score, 0)
        self.assertLess(score_deal(gift_card, [], slot="night").score, 0)

        s_fash = score_deal(fashion, [], slot="night")
        s_elec = score_deal(electronics, [], slot="night")
        self.assertGreater(s_fash.score, s_elec.score)
        self.assertGreater(fashion.expected_commission, electronics.expected_commission)

        plan = DealAgent(copywriter=None, min_score=20).plan([phone, gift_card, fashion], [], max_posts=3)
        posted_ids = [item.deal.id for item in plan.posts]
        self.assertEqual(posted_ids, ["amz-B0FASHION1"])

        # Rechargeable products must NOT be falsely blocked by 'recharge' exclusion
        fan = Deal(
            id="amz-B0FAN00001",
            retailer="Amazon",
            title="Orient Rechargeable Pedestal Fan",
            url="https://www.amazon.in/dp/B0FAN00001",
            current_price="₹1,499",
            original_price="₹2,999",
            discount_percent=50,
            category="home",
        )
        self.assertGreater(score_deal(fan, [], slot="night").score, 20)

    def test_community_scraper_excludes_own_channel(self):
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "@Flash_Deals_Flipkart_Amazon"}, clear=False):
            os.environ.pop("COMMUNITY_DEAL_CHANNELS", None)
            scraper = CommunityChannelScraper()
            lowered = [c.lower() for c in scraper.telegram_channels]
            self.assertNotIn("flash_deals_flipkart_amazon", lowered)

    def test_valid_bharatbazaro_html_urls_in_twitter_whatsapp_and_bundles(self):
        deal = Deal(
            id="amz-B0BS1QCFHX",
            retailer="Amazon",
            title="Dove Body Wash 1L",
            url="https://www.amazon.in/dp/B0BS1QCFHX",
            current_price="₹149",
            original_price="₹499",
            discount_percent=70,
            canonical_product_id="amazon:B0BS1QCFHX",
            is_loot=True,
        )
        tweet = format_x_tweet(deal)
        wa = format_whatsapp_deal(deal)
        self.assertIn("https://bharatbazaro.com/deal/B0BS1QCFHX.html", tweet)
        self.assertNotIn("/deal/amazon:", tweet)
        self.assertIn("https://bharatbazaro.com/deal/B0BS1QCFHX.html", wa)
        self.assertNotIn("/deal/amazon:", wa)

        deal2 = Deal(
            id="amz-B0BS1QCFHY",
            retailer="Amazon",
            title="Tata Tea Gold 250g",
            url="https://www.amazon.in/dp/B0BS1QCFHY",
            current_price="₹110",
            original_price="₹170",
            discount_percent=35,
            category="grocery",
        )
        bundle = generate_budget_bundle([deal, deal2], max_price=199, count=5)
        self.assertIsNotNone(bundle)
        self.assertTrue(bundle.collection_url.endswith("/collections/under-199.html"))

    def test_web_exporter_skips_self_sync_in_bot_repo(self):
        root = Path(__file__).resolve().parent.parent
        with patch("urllib.request.urlopen") as mock_open:
            synced = sync_telegram_deals_from_dealdash(root)
            self.assertEqual(synced, 0)
            mock_open.assert_not_called()

    def test_cookie_safe_keyboard_preserves_subtag_variants_and_compliance_timestamp(self):
        from dealbot.publisher import format_caption

        deal = Deal(
            id="amz-B0BS1QCFHX",
            retailer="Amazon",
            title="Puma Men Running Shoes Size 9",
            url="https://www.amazon.in/dp/B0BS1QCFHX?tag=customtag-21&ascsubtag=bot_tg_fashion_B0BS1QCFHX&th=1&psc=1",
            current_price="₹1,999",
            original_price="₹4,999",
            discount_percent=60,
            category="fashion",
        )
        with patch.dict(os.environ, {"AMAZON_TAG": "customtag-21"}, clear=False):
            caption = format_caption(deal)
            self.assertIn("tag=customtag-21", caption)
            self.assertIn("ascsubtag=bot_tg_fashion_B0BS1QCFHX", caption)
            self.assertIn("th=1", caption)
            self.assertIn("psc=1", caption)
            self.assertIn("Product prices and availability are accurate as of", caption)
            self.assertIn("IST and are subject to change.", caption)
            # Foreign competitor tag must be overwritten by configured AMAZON_TAG
            foreign_deal = Deal(
                id="amz-B0BS1QCFHX",
                retailer="Amazon",
                title="Puma Men Running Shoes Size 9",
                url="https://www.amazon.in/dp/B0BS1QCFHX?tag=foreign-21&ascsubtag=bot_tg_fashion_B0BS1QCFHX&th=1&psc=1",
                current_price="₹1,999",
                original_price="₹4,999",
                discount_percent=60,
                category="fashion",
            )
            f_caption = format_caption(foreign_deal)
            self.assertIn("tag=customtag-21", f_caption)
            self.assertNotIn("foreign-21", f_caption)

        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"result": {"message_id": 77}}
        env = {"TELEGRAM_BOT_TOKEN": "tok123", "TELEGRAM_CHAT_ID": "@chan"}
        with patch.dict(os.environ, env, clear=False), \
             patch("dealbot.publisher.safe_telegram_post", return_value=ok_resp) as mock_post:
            os.environ.pop("INCLUDE_EXTERNAL_PRICE_TRACKERS", None)
            ok, msg_id, _ = send_telegram_deal(deal, dry_run=False)
            self.assertTrue(ok)
            self.assertEqual(msg_id, 77)
            payload = mock_post.call_args.kwargs.get("payload") or mock_post.call_args[1]["payload"]
            keyboard = payload["reply_markup"]["inline_keyboard"]
            all_urls = [btn.get("url", "") for row in keyboard for btn in row]
            self.assertFalse(any("keepa.com" in u for u in all_urls))
            self.assertTrue(any("bharatbazaro.com/deal/B0BS1QCFHX.html" in u for u in all_urls))
            self.assertTrue(any("bharatbazaro.com/collections/loot-of-the-day.html" in u for u in all_urls))

    def test_feed_exporter_excludes_zero_commission_and_expired_deals(self):
        import json
        from dealbot.feed_exporter import export_feeds

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "empty.sqlite3"
            live_deals = [
                {
                    "asin": "B0PHONE001",
                    "title": "Samsung Galaxy S24 5G Smartphone (8GB RAM, 128GB Storage)",
                    "category": "mobiles",
                    "mrp": 74999,
                    "effective_price": 52999,
                    "rating": 4.5,
                    "image_url": "https://m.media-amazon.com/images/I/phone.jpg",
                },
                {
                    "asin": "B0GIFTCARD",
                    "title": "Amazon Pay eGift Card ₹1000",
                    "category": "gift_cards",
                    "mrp": 1000,
                    "effective_price": 980,
                    "rating": 4.9,
                },
                {
                    "asin": "B0EXPIRED1",
                    "title": "Pigeon Electric Kettle 1.5L",
                    "category": "home",
                    "mrp": 1495,
                    "effective_price": 549,
                    "rating": 4.3,
                    "expired": True,
                },
                {
                    "asin": "B0BEAUTY01",
                    "title": "L'Oreal Paris Revitalift Serum 30ml",
                    "category": "beauty",
                    "mrp": 999,
                    "effective_price": 549,
                    "rating": 4.5,
                    "image_url": "https://m.media-amazon.com/images/I/real-serum.jpg",
                },
                {
                    "asin": "B0PLACEHLD",
                    "title": "Minimalist Skincare Combo Kit",
                    "category": "beauty",
                    "mrp": 1200,
                    "effective_price": 699,
                    "rating": 4.5,
                    "image_url": "https://m.media-amazon.com/images/P/B0PLACEHLD.jpg",
                },
            ]
            (data_dir / "live_deals.json").write_text(json.dumps(live_deals), encoding="utf-8")

            summary = export_feeds(db_path=str(db_path), output_dir=str(data_dir))
            self.assertEqual(summary["deals_feed_count"], 2)
            feed_items = json.loads((data_dir / "deals_feed.json").read_text(encoding="utf-8"))
            video_items = json.loads((data_dir / "video_queue.json").read_text(encoding="utf-8"))
            asins = [i["asin"] for i in feed_items]
            self.assertNotIn("B0PHONE001", asins)
            self.assertNotIn("B0GIFTCARD", asins)
            self.assertNotIn("B0EXPIRED1", asins)
            self.assertIn("B0BEAUTY01", asins)
            # Real Amazon image (/images/I/) must rank ahead of /images/P/ placeholder in video_queue
            self.assertEqual(video_items[0]["asin"], "B0BEAUTY01")

    def test_high_commission_amazon_seeds_and_evening_slot_boosts(self):
        from dealbot.agent import SLOT_BOOSTS
        from dealbot.sources import AMAZON_CATEGORY_SEEDS

        seed_keys = [k for k, _, _ in AMAZON_CATEGORY_SEEDS]
        seed_cats = [c for _, _, c in AMAZON_CATEGORY_SEEDS]
        self.assertNotIn("mobiles", seed_keys)
        self.assertNotIn("mobiles", seed_cats)
        self.assertIn("beauty_movers", seed_keys)
        self.assertIn("fashion_movers", seed_keys)
        self.assertIn("kitchen_movers", seed_keys)
        self.assertIn("watches", seed_keys)
        self.assertIn("toys", seed_keys)

        evening = SLOT_BOOSTS["evening"]
        self.assertGreater(evening["fashion"], evening["electronics"])
        self.assertGreater(evening["home"], evening["electronics"])
        self.assertGreater(evening["beauty"], evening["electronics"])

    def test_growth_advisor_reads_category_mix_telemetry_and_modern_titles(self):
        from dealbot.growth_advisor import build_advisor_prompt, get_deal_metrics

        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "advisor.sqlite3"
            store = StateStore(str(db_file))
            store.mark_posted(
                deal_id="amz-B0BEAUTY01",
                retailer="Amazon",
                chat_id="@chan",
                message_id=10,
                caption="<b>₹549</b> · <b>45% OFF</b>\n\n<b>L'Oreal Paris Revitalift Serum</b>\n🛒 <a href=\"#\"><b>Buy Now on Amazon</b></a>",
                category="beauty",
                discount=45,
                price=549,
            )
            store.log_telemetry(
                subid="bot_tg_beauty",
                canonical_id="amazon:B0BEAUTY01",
                merchant="Amazon",
                category="beauty",
                price=549.0,
                expected_payout=43.92,
                profit_score=82.5,
                deal_url="https://www.amazon.in/dp/B0BEAUTY01?tag=dammaiprasad-21",
            )
            metrics = get_deal_metrics(str(db_file))
            self.assertEqual(metrics["total_deals"], 1)
            self.assertEqual(metrics["categories"].get("beauty"), 1)
            self.assertEqual(metrics["high_commission_pct"], 100.0)
            self.assertAlmostEqual(metrics["total_expected_commission_inr"], 43.92, places=2)
            self.assertIn("L'Oreal Paris Revitalift Serum", metrics["sample_titles"])

            prompt = build_advisor_prompt(metrics, sale_mode="")
            self.assertIn("High-Commission Category Share", prompt)
            self.assertIn("43.92", prompt)


if __name__ == "__main__":
    unittest.main()

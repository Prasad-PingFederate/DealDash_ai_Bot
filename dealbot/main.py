import json
import re
import logging
import os
import sys
import time
import types
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse
from dotenv import load_dotenv


def _ensure_dealbot_package() -> None:
    """Allow importing `dealbot.*` when deployed from the `dealbot/` root directory."""
    if "dealbot" in sys.modules:
        return
    pkg_dir = Path(__file__).resolve().parent
    repo_root = pkg_dir.parent
    if (repo_root / "dealbot" / "__init__.py").exists():
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        return
    if (pkg_dir / "publisher.py").exists():
        pkg = types.ModuleType("dealbot")
        pkg.__path__ = [str(pkg_dir)]
        pkg.__file__ = str(pkg_dir / "__init__.py")
        pkg.__package__ = "dealbot"
        sys.modules["dealbot"] = pkg


_ensure_dealbot_package()

from dealbot.publisher import StateStore, price_note_for, send_admin_note, send_telegram_deal
from dealbot.sources import collect_all_deals
from dealbot.ai_copywriter import AICopywriter
from dealbot.agent import DealAgent, classify_category
from dealbot.models import Deal, parse_rupees
from dealbot.expiry_checker import (
    check_deal_is_active,
    inspect_stock,
    mark_telegram_deal_expired,
    enrich_amazon_deal,
    mark_telegram_deal_price_spike,
    strip_affiliate_tracking_for_fetch,
)
from dealbot.monetizer import can_publish_monetization, monetize_url
from dealbot.profit_ranker import is_zero_commission_item
from dealbot.pacing import get_recommended_sleep_seconds
from dealbot.listen import drain_updates, listen

def setup_logging():
    level = os.getenv("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

def sweep_expired_deals(store: StateStore, dry_run: bool = True, max_checks: int = 6, sleep_sec: float = 1.5):
    """Periodically check posted active deals and mark expired/OOS/Price-Spiked ones on Telegram after consecutive confirmation."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    active_deals = store.get_recent_active_deals(limit=max_checks)
    if not active_deals:
        return

    logger = logging.getLogger("dealbot.main")
    for idx, row in enumerate(active_deals[:max_checks]):
        if idx > 0 and sleep_sec > 0:
            time.sleep(sleep_sec)

        deal_id = row["deal_id"]
        chat_id = row["chat_id"]
        msg_id = row["message_id"]
        caption = row.get("caption") or ""
        posted_price = row.get("price")

        url = None
        if deal_id.startswith("amz-"):
            asin = deal_id.replace("amz-", "")
            url = f"https://www.amazon.in/dp/{asin}"
        elif deal_id.startswith("fk-"):
            pid = deal_id.replace("fk-", "")
            url = f"https://www.flipkart.com/p/itm?pid={pid}"

        if not url:
            continue

        clean_url = strip_affiliate_tracking_for_fetch(url)
        from dealbot.expiry_checker import (
            enrich_amazon_deal as _orig_enrich,
            inspect_stock as _orig_inspect,
        )
        is_amazon = "amazon." in clean_url.lower()
        single_fetch_amazon = is_amazon and (inspect_stock is _orig_inspect) and (enrich_amazon_deal is _orig_enrich)

        enrichment = None
        if single_fetch_amazon:
            enrichment = enrich_amazon_deal(clean_url)
            stock_status = enrichment.get("stock_status", "unknown")
        else:
            stock_status = inspect_stock(clean_url)

        if stock_status == "out_of_stock":
            consecutive = store.increment_oos_count(deal_id)
            # Require 2 consecutive checks to prevent transient page glitches
            if consecutive >= 2:
                logger.info(f"Deal {deal_id} confirmed OUT OF STOCK ({consecutive} consecutive checks). Updating Telegram message...")
                if not dry_run and token:
                    mark_telegram_deal_expired(token, chat_id, msg_id, caption)
                store.mark_expired(deal_id)
            else:
                logger.info(f"Deal {deal_id} first OOS signal detected. Awaiting 2nd confirmation before editing Telegram.")
        elif stock_status == "in_stock":
            store.reset_oos_count(deal_id)
            # In-Stock Price Spike detection: if effective price increased >= 25% while item remains in stock
            if is_amazon:
                if enrichment is None:
                    enrichment = enrich_amazon_deal(clean_url)
                live_price = enrichment.get("live_price")
                store.save_live_price(deal_id, enrichment)
                live_effective = enrichment.get("effective_price") or live_price
                if live_effective and posted_price and posted_price > 0 and live_effective >= int(posted_price * 1.25):
                    spikes = store.increment_spike_count(deal_id)
                    if spikes >= 2:
                        logger.info(
                            f"Deal {deal_id} confirmed PRICE SPIKE from ₹{posted_price:,} to ₹{live_effective:,} "
                            f"({spikes} consecutive checks). Updating Telegram message..."
                        )
                        if not dry_run and token:
                            mark_telegram_deal_price_spike(token, chat_id, msg_id, caption, live_effective)
                        store.mark_expired(deal_id)
                    else:
                        logger.info(
                            f"Deal {deal_id} first price spike signal (₹{posted_price:,} -> ₹{live_effective:,}). "
                            f"Awaiting 2nd confirmation."
                        )
                elif live_effective:
                    store.reset_spike_count(deal_id)
        else:
            store.touch_checked(deal_id)

def _recent_categories(store: StateStore) -> list:
    categories = []
    for row in store.get_recent_context(limit=8):
        category = (row.get("category") or "").strip().lower()
        if not category and row.get("caption"):
            category = classify_category(
                Deal(id=row["deal_id"], retailer=row.get("retailer") or "Amazon", title=row["caption"], url="https://example.com")
            )
        if category:
            categories.append(category)
    return categories


def _deal_richness(d: Deal) -> int:
    score = 0
    if d.image_url and d.image_url.startswith("http"):
        score += 10
    if d.original_price and parse_rupees(d.original_price):
        score += 5
    if d.current_price and parse_rupees(d.current_price):
        score += 5
    if d.discount_percent and d.discount_percent > 0:
        score += 3
    if getattr(d, "rating", None) and d.rating > 0:
        score += 3
    if getattr(d, "review_count", None) and d.review_count > 0:
        score += 2
    if len(d.title or "") > 20:
        score += 2
    return score


def deduplicate_deals_intra_cycle(deals: list) -> list:
    """Deduplicate candidates by canonical_id before Stage 1, keeping the richer metadata candidate
    and aggregating distinct source communities for viral consensus detection."""
    by_canon: dict = {}
    for d in deals:
        canon_id = getattr(d, "canonical_product_id", None) or d.id
        if not canon_id:
            continue
        if canon_id not in by_canon:
            if not getattr(d, "matched_sources", None):
                d.matched_sources = [d.source_platform or d.category or "feed"]
            d.source_count = max(1, len(d.matched_sources))
            by_canon[canon_id] = d
        else:
            existing = by_canon[canon_id]
            # Accumulate distinct source platforms
            sources = set(existing.matched_sources or [])
            sources.update(d.matched_sources or [])
            if getattr(d, "source_platform", None):
                sources.add(d.source_platform)
            if getattr(existing, "source_platform", None):
                sources.add(existing.source_platform)

            if _deal_richness(d) > _deal_richness(existing):
                winner = d
                donor = existing
            else:
                winner = existing
                donor = d

            if not winner.image_url and donor.image_url:
                winner.image_url = donor.image_url
            if not winner.original_price and donor.original_price:
                winner.original_price = donor.original_price
            if not winner.coupon_code and donor.coupon_code:
                winner.coupon_code = donor.coupon_code
            if not winner.bank_offer and donor.bank_offer:
                winner.bank_offer = donor.bank_offer
            if not getattr(winner, "rating", None) and getattr(donor, "rating", None):
                winner.rating = donor.rating
                winner.review_count = donor.review_count

            winner.matched_sources = sorted(list(sources))
            winner.source_count = max(len(winner.matched_sources), 1)
            by_canon[canon_id] = winner
    return list(by_canon.values())


def verify_and_enrich_deal(deal: Deal, store: StateStore, skip_tracker: dict | None = None) -> bool:
    """Check stock and enrich Amazon deals with live price, MRP, ratings, coupons, and images.
    Returns True if valid for posting, False if rejected (OOS, price jumped >20%, or poor rating)."""
    logger = logging.getLogger("dealbot.main")
    is_ai_web_deal = (
        getattr(deal, "requires_live_verification", False)
        or getattr(deal, "source_platform", "") == "AI Web Search"
        or (deal.id and deal.id.startswith("aiweb:"))
    )

    clean_fetch_url = strip_affiliate_tracking_for_fetch(deal.url)
    from dealbot.expiry_checker import (
        enrich_amazon_deal as _orig_enrich,
        inspect_stock as _orig_inspect,
    )
    is_amazon_url = "amazon." in (clean_fetch_url or "").lower()
    single_fetch_amazon = is_amazon_url and (inspect_stock is _orig_inspect) and (enrich_amazon_deal is _orig_enrich)

    enrichment = None
    if single_fetch_amazon:
        enrichment = enrich_amazon_deal(clean_fetch_url)
        status = enrichment.get("stock_status", "unknown")
        if skip_tracker is not None:
            d_reason = enrichment.get("diag_reason") or ("unknown" if status == "unknown" else status)
            diag_map = skip_tracker.setdefault("probe_diag", {})
            diag_map[d_reason] = diag_map.get(d_reason, 0) + 1
    else:
        status = inspect_stock(clean_fetch_url)

    if status == "out_of_stock":
        logger.info(f"Skipping {deal.id}: out of stock or gone.")
        if skip_tracker is not None:
            skip_tracker["oos"] = skip_tracker.get("oos", 0) + 1
        deal._verify_skip_reason = "oos"
        store.record_event(deal.id, "skipped_oos")
        return False
    if is_ai_web_deal and status != "in_stock":
        logger.info(f"Skipping AI Web Search deal {deal.id}: not verified in stock (status={status}).")
        if skip_tracker is not None:
            skip_tracker["unverified_stock"] = skip_tracker.get("unverified_stock", 0) + 1
        deal._verify_skip_reason = "unverified_stock"
        store.record_event(deal.id, "skipped_aiweb_unverified_stock")
        return False
    if status == "in_stock":
        deal.checked = True
        if is_amazon_url:
            if enrichment is None:
                enrichment = enrich_amazon_deal(clean_fetch_url)
                if skip_tracker is not None:
                    d_reason = enrichment.get("diag_reason") or ("unknown" if not enrichment.get("live_price") else "ok")
                    diag_map = skip_tracker.setdefault("probe_diag", {})
                    diag_map[d_reason] = diag_map.get(d_reason, 0) + 1
            live_price = enrichment.get("live_price")
            if is_ai_web_deal and (not live_price or live_price <= 0):
                logger.info(f"Skipping AI Web Search deal {deal.id}: missing verified live Amazon price.")
                if skip_tracker is not None:
                    skip_tracker["unverified_price"] = skip_tracker.get("unverified_price", 0) + 1
                deal._verify_skip_reason = "unverified_price"
                store.record_event(deal.id, "skipped_aiweb_unverified_price")
                return False
            feed_price = parse_rupees(deal.current_price)
            feed_mrp = parse_rupees(deal.original_price)
            is_unverified_source = (
                getattr(deal, "category", "") == "reddit"
                or (deal.id and "reddit" in deal.id.lower())
                or not feed_price
            )
            if live_price and feed_price and not is_unverified_source:
                # Amazon's own page always wins over the feed, also when it shows the full MRP.
                if live_price > int(feed_price * 1.20):
                    logger.info(
                        f"Skipping {deal.id}: price jumped from ₹{feed_price} to ₹{live_price} (>20% increase)."
                    )
                    if skip_tracker is not None:
                        skip_tracker["jump"] = skip_tracker.get("jump", 0) + 1
                    deal._verify_skip_reason = "jump"
                    store.record_event(deal.id, "skipped_price_jumped")
                    return False
            if live_price:
                deal.current_price = f"₹{live_price:,}"
                deal.price_verified = True
                # Both lines were written from feed prices nobody checked.
                deal.price_note = deal.price_trend_text = None

            # Live title & image backfill
            live_title = enrichment.get("live_title")
            if live_title and (not deal.title or deal.title.startswith("Amazon Deal") or len(deal.title) < 15):
                deal.title = live_title
                try:
                    from dealbot.enricher import detect_brand, detect_category
                    deal.brand = detect_brand(deal.title)
                    new_cat = detect_category(deal.title)
                    if new_cat:
                        deal.category = new_cat
                except Exception:
                    pass

            hi_res_image = enrichment.get("hi_res_image")
            if hi_res_image and (not getattr(deal, "image_url", None) or "/images/P/" in deal.image_url):
                deal.image_url = hi_res_image

            live_mrp = enrichment.get("mrp")
            if live_mrp:
                deal.original_price = f"₹{live_mrp:,}"

            rating = enrichment.get("rating")
            reviews = enrichment.get("review_count")
            if rating is not None and rating > 0:
                deal.rating = rating
                deal.review_count = reviews
                if rating < 3.6 or (reviews is not None and reviews > 0 and reviews < 15 and rating < 4.0):
                    logger.info(f"Skipping {deal.id}: low rating {rating}★ ({reviews} reviews).")
                    if skip_tracker is not None:
                        skip_tracker["low_rating"] = skip_tracker.get("low_rating", 0) + 1
                    deal._verify_skip_reason = "low_rating"
                    store.record_event(deal.id, "skipped_low_rating")
                    return False
            else:
                deal.rating = None
                deal.review_count = None

            # Coupon and Offer merging (Stage 2 Fallback)
            if enrichment.get("coupon_discount") is not None and enrichment.get("coupon_discount") > 0:
                deal.coupon_discount = enrichment["coupon_discount"]
                deal.coupon_text = enrichment.get("coupon_text") or enrichment.get("coupon") or f"Apply ₹{deal.coupon_discount:,} coupon"
                if not deal.coupon_code and enrichment.get("coupon"):
                    deal.coupon_code = enrichment["coupon"]
                deal.effective_price = enrichment.get("effective_price") or (max(1, live_price - deal.coupon_discount) if live_price else None)
            elif getattr(deal, "coupon_discount", None) and deal.coupon_discount > 0:
                # The feed promised a coupon that Amazon's page does not show: do not repeat it.
                deal.coupon_discount = deal.coupon_text = deal.effective_price = None
            elif enrichment.get("effective_price") is not None:
                deal.effective_price = enrichment["effective_price"]

            # Extra offers merging:
            merged_offers = list(getattr(deal, "extra_offers", []) or [])
            for off in enrichment.get("extra_offers", []) or []:
                if off not in merged_offers:
                    merged_offers.append(off)
            deal.extra_offers = merged_offers

            if enrichment.get("coupon") and not deal.coupon_code:
                deal.coupon_code = enrichment["coupon"]
            if enrichment.get("bank_offer") and not deal.bank_offer:
                deal.bank_offer = enrichment["bank_offer"]
            if enrichment.get("promo_code"):
                deal.promo_code = enrichment["promo_code"]
            if enrichment.get("bank_discount_amount"):
                deal.bank_discount_amount = enrichment["bank_discount_amount"]
            if enrichment.get("hi_res_image"):
                deal.image_url = enrichment["hi_res_image"]

            eff_price = deal.effective_price if deal.effective_price is not None else live_price
            effective_mrp = live_mrp or feed_mrp
            if effective_mrp and live_price and effective_mrp > live_price > 0:
                deal.discount_percent = int(round(((effective_mrp - live_price) / effective_mrp) * 100))
                deal.effective_discount_pct = int(round(((effective_mrp - eff_price) / effective_mrp) * 100))
            elif enrichment.get("discount_pct") is not None:
                deal.discount_percent = enrichment["discount_pct"]
                deal.effective_discount_pct = enrichment.get("effective_discount_pct", deal.discount_percent)
            elif deal.discount_percent is not None:
                deal.effective_discount_pct = deal.discount_percent

            # Enforce tiered discount threshold after enrichment (Requirement 2)
            from dealbot.agent import brand_tier, get_tiered_discount_requirement
            b_tier = brand_tier(deal.title)
            rating_val = getattr(deal, "rating", None) or enrichment.get("rating")
            savings_val = deal.savings_rupees()
            required_disc = get_tiered_discount_requirement(
                eff_price,
                brand_tier=b_tier,
                rating=rating_val,
                savings_inr=savings_val,
            )
            eff_disc = getattr(deal, "effective_discount_pct", None)
            if eff_disc is None:
                eff_disc = deal.discount_percent
            if eff_disc is not None and eff_disc < required_disc:
                # Also allow if significant absolute rupee drop (>= ₹1,500 savings on high-ticket)
                if not (eff_price and eff_price >= 3000 and savings_val and savings_val >= 1500 and eff_disc >= 15):
                    logger.info(
                        f"Skipping {deal.id}: effective discount {eff_disc}% is below tiered requirement {required_disc}% "
                        f"(Price: ₹{eff_price}, Tier-{b_tier} brand, Rating: {rating_val})."
                    )
                    if skip_tracker is not None:
                        skip_tracker["low_discount"] = skip_tracker.get("low_discount", 0) + 1
                    deal._verify_skip_reason = "low_discount"
                    store.record_event(deal.id, "skipped_low_discount")
                    return False

            if is_ai_web_deal:
                p_ctx = getattr(deal, "price_context", None)
                is_hist_drop = p_ctx in ("real_drop", "all_time_low") or getattr(deal, "is_further_price_drop", False)
                if (eff_disc is None or eff_disc < 25) and not is_hist_drop:
                    logger.info(
                        f"Skipping AI Web Search deal {deal.id}: effective discount {eff_disc}% is below required 25%."
                    )
                    if skip_tracker is not None:
                        skip_tracker["low_discount"] = skip_tracker.get("low_discount", 0) + 1
                    deal._verify_skip_reason = "low_discount"
                    store.record_event(deal.id, "skipped_aiweb_low_discount")
                    return False

            # Record verified price sighting into historical tracker
            canon_id = getattr(deal, "canonical_product_id", None) or deal.id
            verified_price = deal.effective_price if deal.effective_price is not None else live_price
            if verified_price and deal.price_verified:
                ctx = store.record_price_sighting(canon_id, verified_price)
                deal.price_context = ctx.get("status")
                avg_p = ctx.get("avg_price")
                max_p = ctx.get("max_price")
                if (avg_p and avg_p > verified_price) or (max_p and max_p > verified_price):
                    baseline = int(avg_p if avg_p and avg_p > verified_price else max_p)
                    from dealbot.regions import get_currency_symbol
                    curr_sym = get_currency_symbol()
                    deal.price_trend_text = f"📉 Price Trend: {curr_sym}{baseline:,} (Avg) ➔ {curr_sym}{verified_price:,} (Now!)"
            if deal.price_verified and not live_mrp:
                # MRP and discount came from the feed only, so they are not published.
                deal.original_price = deal.discount_percent = deal.effective_discount_pct = None
        return True
    else:
        if is_ai_web_deal:
            logger.info(f"Skipping AI Web Search deal {deal.id}: stock unknown, strict verification failed.")
            if skip_tracker is not None:
                skip_tracker["unverified_stock"] = skip_tracker.get("unverified_stock", 0) + 1
            deal._verify_skip_reason = "unverified_stock"
            store.record_event(deal.id, "skipped_aiweb_unverified_stock")
            return False
        if skip_tracker is not None:
            skip_tracker["stock_unknown"] = skip_tracker.get("stock_unknown", 0) + 1
        store.record_event(deal.id, "stock_unknown")
        # Do NOT post unverified Amazon URLs to Telegram when live product existence couldn't be confirmed
        # (prevents 404/invalid links from reaching subscribers).
        if is_amazon_url and os.getenv("ALLOW_UNKNOWN_STOCK_POST", "false").lower() not in ("true", "1", "yes"):
            logger.info(f"Skipping {deal.id}: Amazon product existence unverified (status=unknown).")
            deal._verify_skip_reason = "unverified_stock"
            return False
        return True


def run_once() -> int:
    setup_logging()
    logger = logging.getLogger("dealbot.main")

    dry_run = os.getenv("DRY_RUN", "true").lower() == "true"
    max_posts = int(os.getenv("MAX_POSTS_PER_CYCLE", "5"))
    post_delay = float(os.getenv("POST_DELAY_SECONDS", "2"))
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    agent_mode = os.getenv("AGENT_MODE", "true").lower() != "false"

    project_root = Path(__file__).resolve().parent.parent
    db_env = os.getenv("DATABASE_PATH", "data/state.sqlite3")
    db_path = Path(db_env)
    if not db_path.is_absolute():
        db_path = project_root / db_path

    store = StateStore(str(db_path))
    if (
        not dry_run
        and os.getenv("LISTEN_FOR_ENGAGEMENT", "false").lower() == "true"
    ):
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        caught = drain_updates(store, token)
        if caught:
            logger.info("Recorded %s Telegram engagement update(s).", caught)
    copywriter = AICopywriter()
    if copywriter.is_configured():
        logger.info("AI Copywriter ready: %s.", copywriter.describe())
    else:
        logger.info("AI Copywriter not configured. Using the caption template.")

    deals = collect_all_deals()
    logger.info(f"Fetched {len(deals)} active deals from sources.")
    for deal in deals:
        seen = parse_rupees(deal.current_price)
        if seen is None:
            continue
        previous, lowest_before = store.note_price(deal.id, seen)
        deal.price_note = price_note_for(previous, lowest_before, seen)
        canon_id = getattr(deal, "canonical_product_id", None) or deal.id
        ctx = store.get_price_context(canon_id, seen)
        deal.price_context = ctx.get("status")
        avg_p = ctx.get("avg_price")
        max_p = ctx.get("max_price")
        if (avg_p and avg_p > seen) or (max_p and max_p > seen):
            baseline = int(avg_p if avg_p and avg_p > seen else max_p)
            from dealbot.regions import get_currency_symbol
            curr_sym = get_currency_symbol()
            deal.price_trend_text = f"📉 Price Trend: {curr_sym}{baseline:,} (Avg) ➔ {curr_sym}{seen:,} (Now!)"

    fresh = []
    for deal in deals:
        if not deal.is_valid():
            continue
        price_num = getattr(deal, "effective_price", None) or parse_rupees(deal.current_price)
        canon_id = getattr(deal, "canonical_product_id", None) or deal.id
        if not store.is_posted(deal.id, canonical_product_id=canon_id, current_price=price_num):
            if store.is_price_drop(deal.id, canonical_product_id=canon_id, current_price=price_num):
                deal.is_further_price_drop = True
            fresh.append(deal)

    # Intra-cycle deduplication by canonical_id before Stage 1 pre-scoring
    fresh = deduplicate_deals_intra_cycle(fresh)

    # Upstream 0%-commission filter (blocks smartphones, gift cards, gold/silver coins, recharges)
    # before Stage 2 live Amazon fetches so zero fetches or post slots are wasted on ₹0 items.
    payable_fresh = []
    skipped_zero_comm = 0
    for d in fresh:
        cat_hint = getattr(d, "category", None) or classify_category(d)
        if is_zero_commission_phone(d.title, cat_hint) or is_zero_commission_item(
            d.title, cat_hint, mrp=d.original_price, price=d.current_price
        ):
            skipped_zero_comm += 1
            store.record_event(d.id, "skipped_zero_commission")
            continue
        payable_fresh.append(d)
    if skipped_zero_comm:
        logger.info(f"Filtered out {skipped_zero_comm} zero-commission item(s) before live verification.")
    fresh = payable_fresh

    recent_cats = _recent_categories(store)
    check_stock = (not dry_run) and os.getenv("CHECK_STOCK_BEFORE_POST", "true").lower() != "false"

    # Stage 1: Pre-score all feed candidates fast without network calls
    from dealbot.agent import score_deal
    fresh.sort(key=lambda d: score_deal(d, recent_cats).score, reverse=True)

    # Stage 2: Two-stage funnel with backfill loop
    # Iterate through Stage 1 ranked candidates until either max(max_posts * 2, 6) verified pass
    # OR at most 12 enrichment fetches attempted.
    target_verified = max(max_posts * 2, 8)
    max_fetches = max(max_posts * 4, 30)

    verified_candidates = []
    enriched_tried = 0
    enriched_ok = 0
    price_verified_ok = 0
    skip_tracker = {"oos": 0, "jump": 0, "low_rating": 0, "low_discount": 0, "stock_unknown": 0, "probe_diag": {}}

    if check_stock:
        for candidate in fresh:
            if len(verified_candidates) >= target_verified or enriched_tried >= max_fetches:
                break
            enriched_tried += 1
            if verify_and_enrich_deal(candidate, store, skip_tracker=skip_tracker):
                verified_candidates.append(candidate)
                enriched_ok += 1
                if getattr(candidate, "price_verified", False):
                    price_verified_ok += 1
    else:
        verified_candidates = fresh
        enriched_tried = len(verified_candidates)
        enriched_ok = len(verified_candidates)
        price_verified_ok = sum(1 for c in verified_candidates if getattr(c, "price_verified", False))

    # Stage 3: Re-score enriched survivors and pick final posts via DealAgent
    plan = None
    soft_floor_used = False
    if agent_mode:
        agent = DealAgent(copywriter=copywriter)
        plan = agent.plan(verified_candidates, recent_cats, max_posts=max_posts)
        queue = [item.deal for item in plan.posts]
        reasons = {item.deal.id: item for item in plan.posts}
        soft_floor_used = plan.soft_floor_used
    else:
        queue = verified_candidates[:max_posts]
        reasons = {}

    now_ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    ist_mins = now_ist.hour * 60 + now_ist.minute
    post_24x7 = os.getenv("TELEGRAM_24X7", "false").lower() == "true"
    is_daytime = post_24x7 or (510 <= ist_mins <= 1410)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    telegram_enabled = bool(token and token != "replace_me" and chat_id)

    posted_count = 0
    for deal in queue:
        if posted_count >= max_posts:
            break
        picked = reasons.get(deal.id)
        deal_score = picked.score if picked else (getattr(deal, "agent_score", None) or 50)
        is_loot = bool(getattr(deal, "is_loot", False) or (deal_score >= 85 and (getattr(deal, "effective_discount_pct", None) or deal.discount_percent or 0) >= 40))

        # Check if Telegram publishing is configured
        if not telegram_enabled:
            logger.info(
                f"Telegram publishing unconfigured/disabled. Recording {deal.id} "
                f"(score={deal_score}, loot={is_loot}) for 24/7 web radar on BharatBazaro.com."
            )
            if not dry_run:
                post_price = parse_rupees(deal.current_price)
                eff_price = getattr(deal, "effective_price", None)
                store.mark_posted(
                    deal.id,
                    deal.retailer,
                    chat_id=None,
                    message_id=None,
                    caption=None,
                    category=picked.category if picked else classify_category(deal),
                    discount=deal.discount_percent,
                    agent_score=deal_score,
                    agent_reason=picked.reason if picked else None,
                    canonical_product_id=getattr(deal, "canonical_product_id", None),
                    price=post_price,
                    price_verified=deal.price_verified,
                    mrp=parse_rupees(deal.original_price),
                    effective_price=eff_price,
                    rating=getattr(deal, "rating", None),
                    review_count=getattr(deal, "review_count", None),
                )
                posted_count += 1
            continue

        # Check if Telegram posting is allowed (daytime OR verified midnight loot alert)
        allow_telegram = is_daytime or is_loot
        if not allow_telegram:
            logger.info(
                f"Quiet hours (23:30-08:30 IST): Skipping Telegram post for {deal.id} "
                f"(score={deal_score}, loot={is_loot}). Deal will be available on BharatBazaro.com."
            )
            if not dry_run:
                post_price = parse_rupees(deal.current_price)
                eff_price = getattr(deal, "effective_price", None)
                store.mark_posted(
                    deal.id,
                    deal.retailer,
                    chat_id=None,
                    message_id=None,
                    caption=None,
                    category=picked.category if picked else classify_category(deal),
                    discount=deal.discount_percent,
                    agent_score=deal_score,
                    agent_reason=picked.reason if picked else None,
                    canonical_product_id=getattr(deal, "canonical_product_id", None),
                    price=post_price,
                    price_verified=deal.price_verified,
                    mrp=parse_rupees(deal.original_price),
                    effective_price=eff_price,
                    rating=getattr(deal, "rating", None),
                    review_count=getattr(deal, "review_count", None),
                )
            continue

        # Monetization gate: guarantee valid affiliate tag & SubID, block ALL unmonetized links (incl. non-ASIN Amazon URLs)
        mon_cat = picked.category if picked else classify_category(deal)
        raw_host = (urlparse(deal.url or "").netloc or "").lower().removeprefix("www.")
        from dealbot.monetizer import SHORTENER_DOMAINS
        should_unshorten = raw_host in SHORTENER_DOMAINS
        mon_res = monetize_url(
            deal.url,
            channel="tg",
            category=mon_cat,
            deal_id=deal.id,
            allow_unshorten=should_unshorten,
        )
        can_pub_mon, mon_reason = can_publish_monetization(mon_res, allow_unmonetized=False)
        if not can_pub_mon or not mon_res.monetized_url:
            logger.info(f"Skipping {deal.id}: {mon_reason}")
            store.record_event(deal.id, "skipped_unmonetized", (mon_reason or "")[:120])
            continue
        deal.url = mon_res.monetized_url

        success, msg_id, caption = send_telegram_deal(deal, dry_run=dry_run, copywriter=copywriter)
        if success:
            posted_count += 1
            if not dry_run:
                picked = reasons.get(deal.id)
                post_price = parse_rupees(deal.current_price)
                eff_price = getattr(deal, "effective_price", None)
                post_cat = picked.category if picked else classify_category(deal)
                store.mark_posted(
                    deal.id,
                    deal.retailer,
                    chat_id=chat_id,
                    message_id=msg_id,
                    caption=caption,
                    category=post_cat,
                    discount=deal.discount_percent,
                    agent_score=picked.score if picked else None,
                    agent_reason=picked.reason if picked else None,
                    canonical_product_id=getattr(deal, "canonical_product_id", None),
                    price=post_price,
                    price_verified=deal.price_verified,
                    mrp=parse_rupees(deal.original_price),
                    effective_price=eff_price,
                    rating=getattr(deal, "rating", None),
                    review_count=getattr(deal, "review_count", None),
                )
                if hasattr(store, "log_telemetry"):
                    try:
                        store.log_telemetry(
                            subid=(mon_res.subid if can_pub_mon else None) or f"bot_tg_{post_cat}",
                            canonical_id=getattr(deal, "canonical_product_id", None) or deal.id,
                            merchant=deal.retailer,
                            category=post_cat,
                            price=float(eff_price or post_price or 0),
                            expected_payout=float(getattr(deal, "expected_commission", 0) or 0),
                            profit_score=float(getattr(deal, "epc_score", picked.score if picked else 0) or 0),
                            deal_url=deal.url,
                        )
                    except Exception:
                        pass
                # Multi-channel viral broadcast for top loot / high-EPC deals (safe no-op if disabled)
                if deal.price_verified and (is_loot or deal_score >= 78):
                    try:
                        from dealbot.sales_engine.whatsapp_broadcaster import broadcast_loot_to_whatsapp
                        broadcast_loot_to_whatsapp(deal, dry_run=dry_run)
                    except Exception as _wa_exc:
                        logger.debug(f"WhatsApp broadcast skipped for {deal.id}: {_wa_exc}")
                    try:
                        from dealbot.sales_engine.twitter_bot import post_to_twitter
                        post_to_twitter(deal, dry_run=dry_run)
                    except Exception as _tw_exc:
                        logger.debug(f"Twitter/X broadcast skipped for {deal.id}: {_tw_exc}")
                time.sleep(post_delay)
                store.record_event(deal.id, "posted", "checked" if deal.price_verified else "unverified")
        elif not dry_run:
            store.record_event(deal.id, "send_failed")

    # Record last cycle posted count in SQLite metadata
    store.set_meta("last_cycle_posted_count", str(posted_count))
    if posted_count == 0:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        store.set_meta("last_cycle_empty_at", now_iso)
    store.checkpoint()

    # Update hourly pacing lock ONLY when deals were actually posted
    from dealbot.session import mark_cycle
    mark_cycle(posted_count=posted_count)

    diag_map = skip_tracker.get("probe_diag") or {}
    diag_str = ", ".join(f"{k}={v}" for k, v in sorted(diag_map.items())) if diag_map else "none"
    funnel_summary = (
        f"[FUNNEL] Raw: {len(deals)} | Unposted: {len(fresh)} | "
        f"Enriched: {enriched_ok}/{enriched_tried} (PriceVerified:{price_verified_ok}, "
        f"StockUnknown:{skip_tracker.get('stock_unknown', 0)}, OOS:{skip_tracker['oos']}, "
        f"PriceJump:{skip_tracker['jump']}, LowRating:{skip_tracker['low_rating']}, "
        f"LowDisc:{skip_tracker.get('low_discount', 0)}) | ProbeDiag: {diag_str} | "
        f"Selected: {len(queue)} (SoftFloor:{soft_floor_used}) | Posted: {posted_count}"
    )
    logger.info(funnel_summary)

    if plan is not None:
        decision_rows = [
            {
                "deal_id": item.deal.id,
                "action": "post" if item in plan.posts else "skip",
                "score": item.score,
                "category": item.category,
                "reason": item.reason,
            }
            for item in [*plan.posts, *plan.skips]
        ]
        if not dry_run:
            store.record_decisions(decision_rows)
        note = f"{plan.summary()}\n\n{funnel_summary}"
        extra = store.engagement_line()
        if extra:
            note = f"{note}\n{extra}"
        send_admin_note(note, dry_run=dry_run)
    else:
        note = funnel_summary
        send_admin_note(note, dry_run=dry_run)

    # Sweep and update previously posted deals that may have gone Out of Stock
    sweep_expired_deals(store, dry_run=dry_run)

    # Re-verify active existing deals against live Amazon prices & stock
    try:
        from dealbot.expiry_checker import reverify_active_deals
        reverify_active_deals(store, max_checks=20, sleep_sec=0.5)
    except Exception as e:
        logger.warning(f"Error in reverify_active_deals: {e}")

    # Daily Morning Rs 199 Cookie-Activator Budget Bundle (09:00-10:30 IST, once/day)
    # High-CTR under-Rs 199 impulse deals plant the 24h Amazon cookie for full-cart commissions later in the day.
    now_ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    today_str = now_ist.strftime("%Y-%m-%d")
    is_bundle_window = (now_ist.hour == 9) or (now_ist.hour == 10 and now_ist.minute <= 30)
    last_bundle_date = store.get_meta("last_daily_bundle_date")
    if is_bundle_window and last_bundle_date != today_str and telegram_enabled and not dry_run:
        try:
            from dealbot.sales_engine.bundles import generate_budget_bundle, format_bundle_telegram_message
            from dealbot.publisher import safe_telegram_post
            bundle = generate_budget_bundle([d for d in verified_candidates if d.price_verified], max_price=199, count=5)
            bundle_msg = format_bundle_telegram_message(bundle) if bundle else None
            if bundle_msg:
                b_resp = safe_telegram_post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    payload={
                        "chat_id": chat_id,
                        "text": bundle_msg,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                    timeout=15,
                )
                if getattr(b_resp, "status_code", 0) == 200:
                    store.set_meta("last_daily_bundle_date", today_str)
                    store.checkpoint()
                    logger.info("Sent daily Rs 199 Cookie-Activator Budget Bundle for %s.", today_str)
        except Exception as _b_exc:
            logger.warning(f"Daily budget bundle skipped: {_b_exc}")

    # Automated Nightly Top 5 Live Mega-Deals Digest (runs once per calendar day in 21:00-22:15 IST window)
    is_digest_window = (now_ist.hour == 21) or (now_ist.hour == 22 and now_ist.minute <= 15)
    last_digest_date = store.get_meta("last_daily_digest_date")
    if is_digest_window and last_digest_date != today_str:
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        from dealbot.publisher import send_top_live_deals_digest
        sent = send_top_live_deals_digest(store, chat_id=chat_id, token=token, dry_run=dry_run)
        if sent:
            store.set_meta("last_daily_digest_date", today_str)
            store.checkpoint()
            logger.info("Sent and pinned nightly Top Live Mega-Deals Digest for %s.", today_str)

    # 24/7 Web Feed Export to data/live_deals.json & data/stats.json (skip during pytest)
    if not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            from dealbot.web_exporter import export_web_feed
            export_web_feed(store, current_cycle_deals=verified_candidates)
        except Exception as e:
            logger.warning(f"Error exporting web feed: {e}")

        # Canonical EPC-ranked deals_feed.json & video_queue.json export
        try:
            from dealbot.feed_exporter import export_feeds
            export_feeds(store)
        except Exception as e:
            logger.warning(f"Error exporting canonical feeds: {e}")

    logger.info(f"Cycle complete. Posted {posted_count} new deal(s) (dry_run={dry_run}, agent={agent_mode}).")
    return posted_count

def main():
    load_dotenv()
    continuous = os.getenv("CONTINUOUS", "true").lower() == "true"
    poll_minutes = int(os.getenv("POLL_INTERVAL_MINUTES", "30"))

    if not continuous:
        run_once()
        return

    while True:
        run_once()
        sleep_sec = get_recommended_sleep_seconds(poll_minutes=poll_minutes)
        if os.getenv("LISTEN_FOR_ENGAGEMENT", "false").lower() == "true":
            listen(sleep_sec)
        else:
            time.sleep(sleep_sec)

def build_status_payload(path: str = "/") -> dict:
    """Return a lightweight health payload without running scraper loops."""
    return {
        "ok": True,
        "service": "dealbot",
        "status": "healthy",
        "runtime": "python",
        "path": path,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }


class handler(BaseHTTPRequestHandler):
    """HTTP entrypoint for Vercel Python runtime (`main.py:handler`)."""

    def _send_json(self, status_code: int, payload: dict, head_only: bool = False) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive")
        self.send_header("Strict-Transport-Security", "max-age=63072000; includeSubDomains; preload")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _handle_request(self, head_only: bool = False) -> None:
        route = urlparse(self.path or "/").path or "/"
        if route in ("/", "/health", "/healthz", "/api", "/api/index", "/api/health", "/api/status", "/main", "/main.py"):
            self._send_json(200, build_status_payload(route), head_only=head_only)
            return
        self._send_json(404, {"ok": False, "error": "Not found", "path": route}, head_only=head_only)

    def do_GET(self) -> None:
        self._handle_request(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_request(head_only=True)

    def log_message(self, format: str, *args) -> None:
        return


if __name__ == "__main__":
    main()


# GROK_UNIFIED_RANK_RULE
def website_composite_rank_score(deal) -> float:
    disc = float(getattr(deal, "discount_percent", 0) or 0)
    score = float(getattr(deal, "agent_score", 0) or 0)
    rating = float(getattr(deal, "rating", 0) or 0)
    if disc < 25 and not getattr(deal, "is_loot", False):
        return -999.0
    return round((disc * 1.6) + score + (rating * 4.0) + (25.0 if getattr(deal, "is_loot", False) else 0.0), 2)


# === ZERO-COMMISSION SMARTPHONE BLOCKER (canonical helper from dealbot.agent) ===
from dealbot.agent import is_zero_commission_phone  # noqa: E402

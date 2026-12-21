# dealbot/sales_engine/twitter_bot.py
"""Automated Twitter / X Deals Bot for Viral Loot Deals.

Posts 280-character high-conversion deal updates with hashtag optimization
and direct links back to BharatBazaro to capture free organic search traffic.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, Optional, Tuple

import requests

from dealbot.models import Deal, parse_rupees
from dealbot.monetizer import monetize_url

logger = logging.getLogger(__name__)


def format_x_tweet(deal: Deal, max_chars: int = 280) -> str:
    """Format high-impact tweet staying strictly within X's 280 weighted-char limit (t.co = 23 chars/URL).

    Always preserves disclosure (#ad + Affiliate) and NEVER truncates an affiliate URL mid-query.
    """
    retailer = deal.retailer or "Amazon"
    price = getattr(deal, "effective_price", None) or parse_rupees(deal.current_price)
    mrp = parse_rupees(deal.original_price)
    disc = deal.discount_percent or (int(round((mrp - price) / mrp * 100)) if mrp and price and mrp > price else None)

    from dealbot.monetizer import extract_asin
    clean_id = (deal.canonical_product_id or deal.id or "").strip()
    for prefix in ("amazon:", "amz-comm-", "amz-", "flipkart:", "fk-comm-", "fk-"):
        if clean_id.lower().startswith(prefix):
            clean_id = clean_id[len(prefix):]
    raw_url = deal.url or ""
    asin_cand = clean_id.upper() if (len(clean_id) == 10 and clean_id.isalnum()) else (extract_asin(raw_url) or "")

    bb_url = f"https://bharatbazaro.com/deal/{asin_cand}.html" if (retailer.lower() == "amazon" and len(asin_cand) == 10) else "https://bharatbazaro.com/"

    # Direct tracking URL — require is_monetized to prevent leaking unmonetized links
    res = monetize_url(raw_url, channel="x", category=getattr(deal, "category", "gen"), deal_id=deal.id, allow_unshorten=False)
    aff_url = res.monetized_url if res.is_monetized else ""

    hashtags = "#ad #LootDeal #IndiaDeals #PriceDrop"
    disclosure = "Affiliate link."

    price_info = f"₹{price:,}" if price else "Loot"
    if mrp and price and mrp > price:
        price_info += f" (MRP ₹{mrp:,} • {disc}% OFF)"
    elif disc:
        price_info += f" ({disc}% OFF)"

    header = "🚨 LOOT DEAL ALERT" if (disc and disc >= 50) else "⚡ HOT DEAL"

    # Build body keeping raw length <= max_chars (safe for both raw len checks and X t.co 23-char counting)
    # and NEVER slicing affiliate URL or disclosure mid-string.
    title = (deal.title or "Steal Deal").strip()
    url_block = f"🛒 {aff_url}\n📊 {bb_url}" if aff_url else f"📊 {bb_url}"
    template_without_title = f"{header}\n\n💰 {price_info}\n{url_block}\n{disclosure} {hashtags}"
    title_budget = max_chars - len(template_without_title) - 1
    if title_budget >= 12:
        if len(title) > title_budget:
            title = title[: title_budget - 3].rstrip() + "..."
        return f"{header}\n{title}\n💰 {price_info}\n{url_block}\n{disclosure} {hashtags}"

    # Fallback: drop secondary bb_url to guarantee full intact aff_url + #ad within max_chars
    compact_url_block = f"🛒 {aff_url}" if aff_url else f"📊 {bb_url}"
    compact_tpl = f"{header}\n\n💰 {price_info}\n{compact_url_block}\n{disclosure} {hashtags}"
    c_budget = max_chars - len(compact_tpl) - 1
    short_title = title[: max(8, c_budget - 3)].rstrip() + "..." if len(title) > max(8, c_budget) else title
    return f"{header}\n{short_title}\n💰 {price_info}\n{compact_url_block}\n{disclosure} {hashtags}"


def post_to_twitter(
    deal: Deal,
    dry_run: bool = False,
) -> Tuple[bool, str]:
    """Publish a deal tweet to X via API v2 (POST /2/tweets)."""
    tweet_text = format_x_tweet(deal)

    if dry_run:
        logger.info(f"[Twitter DRY RUN] Would post ({len(tweet_text)} chars):\n{tweet_text}")
        return True, "dry_run_success"

    # Check API v2 credentials
    api_key = os.getenv("TWITTER_API_KEY") or os.getenv("X_API_KEY")
    api_secret = os.getenv("TWITTER_API_SECRET") or os.getenv("X_API_SECRET")
    access_token = os.getenv("TWITTER_ACCESS_TOKEN") or os.getenv("X_ACCESS_TOKEN")
    access_token_secret = os.getenv("TWITTER_ACCESS_TOKEN_SECRET") or os.getenv("X_ACCESS_TOKEN_SECRET")

    if not (api_key and api_secret and access_token and access_token_secret):
        logger.debug("[Twitter/X] API credentials not configured in environment. Skipping.")
        return False, "unconfigured"

    # Try requests_oauthlib
    try:
        from requests_oauthlib import OAuth1

        auth = OAuth1(api_key, api_secret, access_token, access_token_secret)
        endpoint = "https://api.twitter.com/2/tweets"
        resp = requests.post(endpoint, json={"text": tweet_text}, auth=auth, timeout=12)

        if resp.status_code in (200, 201):
            data = resp.json().get("data", {})
            tweet_id = data.get("id", "posted")
            logger.info(f"[Twitter/X] Successfully posted tweet {tweet_id}")
            return True, f"tweet_{tweet_id}"

        logger.warning(f"[Twitter/X] Post failed ({resp.status_code}): {resp.text}")
        return False, f"http_{resp.status_code}"
    except ImportError:
        logger.warning("[Twitter/X] requests_oauthlib not installed; cannot compute OAuth 1.0a signatures.")
        return False, "requests_oauthlib_missing"
    except Exception as e:
        logger.warning(f"[Twitter/X] Post exception: {e}")
        return False, str(e)

"""Official Amazon Creators API getItems price client (replacement for HTML scraping).

Contract:
    fetch_prices(asins, ...) -> {ASIN: {"price": float, "mrp": float | None, "in_stock": bool, "fetched_at_epoch": float}}

Official Amazon Creators API references (2026):
- Endpoint: POST https://creatorsapi.amazon/catalog/v1/getItems
- Auth: Login with Amazon OAuth2 client_credentials (scope: creatorsapi::default)
  against https://api.amazon.com/auth/o2/token
- Required header: x-marketplace: www.amazon.in
- Batch limit: 1 to 10 ASINs per getItems call (1 transaction regardless of batch size)
- Default rate limit: 1 TPS / 8,640 TPD initially (scales dynamically with 30d shipped revenue)
- Eligibility: Associate account must qualify (10 qualifying referral sales); otherwise
  API returns HTTP 403 with AssociateNotEligible.

Safety invariant:
- Any ASIN without an explicit, positive price in the API response is omitted from the
  returned dict — never guessed, carried forward, or defaulted.
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Callable, Dict, Iterable, List, Optional

import requests

logger = logging.getLogger(__name__)

TOKEN_URL = "https://api.amazon.com/auth/o2/token"
GET_ITEMS_URL = "https://creatorsapi.amazon/catalog/v1/getItems"
DEFAULT_MARKETPLACE = "www.amazon.in"
MAX_ASINS_PER_BATCH = 10
DEFAULT_RESOURCES = [
    "offersV2.listings.price",
    "offersV2.listings.availability",
    "offersV2.listings.dealDetails",
]
ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")

_TOKEN_CACHE: Dict[str, object] = {"token": None, "expires_at": 0.0}


def clear_token_cache() -> None:
    """Reset the in-memory OAuth token cache (useful in tests)."""
    _TOKEN_CACHE["token"] = None
    _TOKEN_CACHE["expires_at"] = 0.0


def _normalize_asins(asins: Iterable[str]) -> List[str]:
    seen = set()
    clean: List[str] = []
    for raw in asins or []:
        asin = str(raw or "").strip().upper()
        if ASIN_RE.match(asin) and asin not in seen:
            seen.add(asin)
            clean.append(asin)
    return clean


def _get_oauth_token(
    client_id: str,
    client_secret: str,
    *,
    post_fn: Callable = requests.post,
    now_fn: Callable[[], float] = time.time,
    timeout: int = 10,
) -> Optional[str]:
    now = now_fn()
    cached_token = _TOKEN_CACHE.get("token")
    cached_exp = float(_TOKEN_CACHE.get("expires_at") or 0.0)
    if cached_token and cached_exp > now + 60:
        return str(cached_token)

    try:
        resp = post_fn(
            TOKEN_URL,
            json={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
                "scope": "creatorsapi::default",
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        logger.warning("Creators API OAuth request error: %s", exc)
        return None

    if resp.status_code != 200:
        logger.warning("Creators API OAuth refused (%s): %s", resp.status_code, str(getattr(resp, "text", ""))[:200])
        return None

    try:
        data = resp.json()
    except ValueError:
        logger.warning("Creators API OAuth returned invalid JSON")
        return None

    token = data.get("access_token")
    if not token:
        logger.warning("Creators API OAuth response missing access_token")
        return None

    expires_in = float(data.get("expires_in") or 3600)
    _TOKEN_CACHE["token"] = token
    _TOKEN_CACHE["expires_at"] = now + expires_in
    return str(token)


def _extract_amount(obj: object) -> Optional[float]:
    if not isinstance(obj, dict):
        return None
    val = obj.get("amount")
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    return num


def _parse_item_offer(item: dict, fetched_at_epoch: float) -> Optional[Dict[str, object]]:
    """Parse a single getItems entry. Returns None if price is missing or invalid."""
    if not isinstance(item, dict):
        return None

    offers_v2 = item.get("offersV2") or {}
    listings = offers_v2.get("listings") or []
    if not isinstance(listings, list) or not listings:
        return None

    listing = listings[0] if isinstance(listings[0], dict) else None
    if not listing:
        return None

    price_block = listing.get("price") or {}
    price = _extract_amount(price_block.get("money"))
    if price is None:
        # Fallback to plain OffersV2 amount shape if present
        price = _extract_amount(price_block)
    if price is None:
        return None

    saving_basis = price_block.get("savingBasis") or {}
    mrp = _extract_amount(saving_basis.get("money"))
    if mrp is None:
        mrp = _extract_amount(saving_basis)
    if mrp is not None and mrp < price:
        mrp = None

    avail = listing.get("availability") or {}
    avail_type = str(avail.get("type") or "").strip().upper()
    if avail_type in {"OUT_OF_STOCK", "UNAVAILABLE", "NOW_UNAVAILABLE"}:
        in_stock = False
    else:
        in_stock = True

    return {
        "price": round(price, 2),
        "mrp": round(mrp, 2) if mrp is not None else None,
        "in_stock": in_stock,
        "fetched_at_epoch": fetched_at_epoch,
    }


def fetch_prices(
    asins: Iterable[str],
    *,
    client_id: Optional[str] = None,
    client_secret: Optional[str] = None,
    partner_tag: Optional[str] = None,
    marketplace: str = DEFAULT_MARKETPLACE,
    min_interval_sec: float = 1.0,
    timeout: int = 12,
    post_fn: Callable = requests.post,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.time,
) -> Dict[str, Dict[str, object]]:
    """Fetch verified live prices from Amazon Creators API getItems.

    Any ASIN that is missing, lacks a clear positive price, or fails due to
    auth/eligibility/rate-limiting is omitted from the returned dict.
    """
    clean_asins = _normalize_asins(asins)
    if not clean_asins:
        return {}

    cid = (client_id if client_id is not None else os.getenv("AMAZON_CREATOR_CLIENT_ID", "")).strip()
    csec = (client_secret if client_secret is not None else os.getenv("AMAZON_CREATOR_CLIENT_SECRET", "")).strip()
    if partner_tag is None:
        try:
            from dealbot.monetizer import get_amazon_tag
            tag = get_amazon_tag(default="").strip()
        except Exception:
            tag = os.getenv("AMAZON_TAG", "").strip()
    else:
        tag = partner_tag.strip()

    if not cid or not csec or not tag:
        logger.info("Creators API credentials or partner tag missing; skipping live price lookup.")
        return {}

    token = _get_oauth_token(cid, csec, post_fn=post_fn, now_fn=now_fn, timeout=min(timeout, 10))
    if not token:
        return {}

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "x-marketplace": marketplace,
    }

    results: Dict[str, Dict[str, object]] = {}
    batches = [clean_asins[i : i + MAX_ASINS_PER_BATCH] for i in range(0, len(clean_asins), MAX_ASINS_PER_BATCH)]

    for idx, batch in enumerate(batches):
        if idx > 0 and min_interval_sec > 0:
            sleep_fn(min_interval_sec)

        body = {
            "itemIds": batch,
            "itemIdType": "ASIN",
            "partnerTag": tag,
            "marketplace": marketplace,
            "resources": DEFAULT_RESOURCES,
        }
        try:
            resp = post_fn(GET_ITEMS_URL, headers=headers, json=body, timeout=timeout)
        except requests.RequestException as exc:
            logger.warning("Creators API getItems request error for batch %d: %s", idx + 1, exc)
            continue

        resp_text = str(getattr(resp, "text", ""))
        if resp.status_code == 429:
            logger.warning("Creators API getItems rate limited (429); stopping remaining batches.")
            break
        if resp.status_code == 403 and "AssociateNotEligible" in resp_text:
            logger.info("Creators API getItems: AssociateNotEligible (pending 10 qualifying sales).")
            break
        if resp.status_code in (401, 403):
            logger.warning("Creators API getItems auth refused (%s): %s", resp.status_code, resp_text[:200])
            break
        if resp.status_code != 200:
            logger.warning("Creators API getItems unexpected status (%s): %s", resp.status_code, resp_text[:200])
            continue

        try:
            payload = resp.json()
        except ValueError:
            logger.warning("Creators API getItems returned invalid JSON")
            continue

        fetched_at = now_fn()
        items = (payload.get("itemsResult") or {}).get("items") or []
        for item in items:
            asin = str((item or {}).get("asin") or "").strip().upper()
            if not ASIN_RE.match(asin):
                continue
            parsed = _parse_item_offer(item, fetched_at)
            if parsed is not None:
                results[asin] = parsed

    return results

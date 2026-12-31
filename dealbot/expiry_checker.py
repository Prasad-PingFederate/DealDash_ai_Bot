import logging
import os
import random
import re
import time
import urllib.parse
from typing import Optional
import requests

logger = logging.getLogger(__name__)

CHROME_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]

USER_AGENT = CHROME_USER_AGENTS[0]

DEFAULT_STOCK_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "en-IN,en-GB;q=0.9,en-US;q=0.8,en;q=0.7",
    "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Upgrade-Insecure-Requests": "1",
    "Cookie": "i18n-prefs=INR; lc-acbin=en_IN",
}

CAPTCHA_PATTERNS = [
    re.compile(r"validateCaptcha", re.IGNORECASE),
    re.compile(r"api-services-support@amazon\.com", re.IGNORECASE),
    re.compile(r"Enter the characters you see below", re.IGNORECASE),
    re.compile(r"Type the characters you see in this image", re.IGNORECASE),
    re.compile(r"automated access", re.IGNORECASE),
    re.compile(r"robot check", re.IGNORECASE),
    re.compile(r"not a robot", re.IGNORECASE),
]

AMAZON_OOS_INDICATORS = [
    re.compile(r"currently unavailable", re.IGNORECASE),
    re.compile(r"temporarily out of stock", re.IGNORECASE),
    re.compile(r"we don't know when or if this item will be back in stock", re.IGNORECASE),
    re.compile(r"this item cannot be shipped", re.IGNORECASE),
    re.compile(r"out of stock", re.IGNORECASE),
]

FLIPKART_OOS_INDICATORS = [
    re.compile(r"\bsold out\b", re.IGNORECASE),
    re.compile(r"currently out of stock", re.IGNORECASE),
    re.compile(r"this product is currently out of stock", re.IGNORECASE),
    re.compile(r"item is out of stock", re.IGNORECASE),
]

OOS_INDICATORS = AMAZON_OOS_INDICATORS

_SELF_CLICK_BLOCKED_HOSTS = {
    "bharatbazaro.com",
    "www.bharatbazaro.com",
    "linksredirect.com",
    "www.linksredirect.com",
    "topdeal.app.link",
    "amzn.to",
    "fkrt.it",
    "bit.ly",
    "tinyurl.com",
    "cutt.ly",
    "rb.gy",
}

_TRACKING_PARAMS_FOR_FETCH = {
    "tag",
    "linkcode",
    "linkid",
    "ascsubtag",
    "camp",
    "creative",
    "creativeasin",
    "affid",
    "affextparam1",
    "affextparam2",
    "cid",
    "subid",
    "subid1",
    "subid2",
    "ref",
    "ref_",
    "fbclid",
    "gclid",
    "msclkid",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
}

_ASIN_PATH_RE = re.compile(r"/(?:dp|gp/product|gp/aw/d|exec/obidos/ASIN|d)/([A-Z0-9]{10})(?:[/?#]|$)", re.IGNORECASE)


def is_blocked_self_fetch_url(url: str) -> bool:
    """Return True if fetching this URL would self-click our own storefront or an affiliate redirector."""
    if not url:
        return True
    try:
        host = (urllib.parse.urlparse(url).netloc or "").lower().split(":")[0]
    except Exception:
        return True
    if not host:
        return True
    return host in _SELF_CLICK_BLOCKED_HOSTS or host.endswith(".bharatbazaro.com")


def strip_affiliate_tracking_for_fetch(url: str) -> str:
    """Strip all affiliate tags and tracking parameters before any bot HTTP fetch.

    Prevents bot stock/price checks from registering fake self-clicks in Amazon Associates
    or affiliate networks. For Amazon URLs with a valid ASIN, returns a clean canonical
    `https://{host}/dp/{ASIN}` URL with zero query parameters.
    """
    if not url:
        return ""
    raw = str(url).strip()
    try:
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.netloc or "").lower()
        if "amazon." in host:
            m = _ASIN_PATH_RE.search(parsed.path or "")
            if m:
                asin = m.group(1).upper()
                scheme = parsed.scheme or "https"
                clean_host = parsed.netloc if parsed.netloc else "www.amazon.in"
                return f"{scheme}://{clean_host}/dp/{asin}"
        # Strip tracking parameters while preserving essential variant keys (e.g. Flipkart pid/lid)
        filtered_qs = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
            if k.lower() not in _TRACKING_PARAMS_FOR_FETCH
            and not k.lower().startswith(("utm_", "pf_rd_", "pd_rd_", "aff"))
        ]
        return urllib.parse.urlunparse((
            parsed.scheme or "https",
            parsed.netloc,
            parsed.path,
            parsed.params,
            urllib.parse.urlencode(filtered_qs),
            "",
        ))
    except Exception:
        return raw


def _detect_amazon_stock_status(text: str) -> str:
    """Detect Amazon availability across targeted DOM blocks and full HTML (not just first 80KB)."""
    if not text:
        return "unknown"
    snippets = []
    for pat in (
        r'id=["\']availability["\'][^>]*>(.*?)</div>',
        r'id=["\']outOfStock["\'][^>]*>(.*?)</div>',
        r'id=["\'](?:add-to-cart-button|buy-now-button|addToCart)["\'][^>]*>',
    ):
        for m in re.finditer(pat, text, re.IGNORECASE | re.DOTALL):
            snippets.append(m.group(0))
    targeted = " ".join(snippets)
    if targeted:
        if re.search(r'id=["\'](?:add-to-cart-button|buy-now-button)["\']', targeted, re.IGNORECASE):
            return "in_stock"
        t_oos = any(p.search(targeted) for p in AMAZON_OOS_INDICATORS)
        t_buy = bool(re.search(r"add to cart|buy now|(?<!back )in stock", targeted, re.IGNORECASE))
        if t_oos and not t_buy:
            return "out_of_stock"
        if t_buy:
            return "in_stock"
    oos_matched = any(p.search(text) for p in AMAZON_OOS_INDICATORS)
    buyable = bool(re.search(r"add to cart|buy now|(?<!back )in stock", text, re.IGNORECASE))
    if oos_matched and not buyable:
        return "out_of_stock"
    if buyable:
        return "in_stock"
    return "unknown"


_PRICE_BLOCK_RE = re.compile(
    r'id="(?:corePriceDisplay_desktop_feature_div|corePriceDisplay_mobile_feature_div|apex_desktop|corePrice_feature_div)"'
)


def product_price_html(text: str) -> str:
    """The part of an Amazon page that holds this product's own price.

    Sponsored products use the same price tags. Without the product's price block, the page
    is only trusted when it shows one single price.
    """
    block = _PRICE_BLOCK_RE.search(text or "")
    if block:
        part = text[block.start():block.start() + 8000]
        next_block = re.search(r'id="(?!corePrice|apex)\w+_feature_div"', part)
        return part[:next_block.start()] if next_block else part
    prices = set(re.findall(r'class="a-price-whole"[^>]*>([\d,]+)', text or ""))
    return text if len(prices) <= 1 else ""


def inspect_stock(url: str, timeout: int = 8) -> str:
    """
    Return in_stock, out_of_stock, or unknown.
    Positive DOM signal is required for out_of_stock.
    CAPTCHA and soft-blocks strictly return unknown to prevent premature edits.
    Always strips affiliate tracking parameters before fetching to prevent self-clicks.
    """
    if not url:
        return "out_of_stock"
    if is_blocked_self_fetch_url(url):
        logger.debug("Skipping stock check for self/redirector host: %s", url)
        return "unknown"
    fetch_url = strip_affiliate_tracking_for_fetch(url)
    try:
        headers = dict(DEFAULT_STOCK_HEADERS)
        headers["User-Agent"] = random.choice(CHROME_USER_AGENTS)
        resp = requests.get(fetch_url, headers=headers, timeout=timeout, allow_redirects=True)
        if resp.status_code in [404, 410]:
            return "out_of_stock"
        # Soft blocks, rate limits, or server errors must never trigger false OOS
        if resp.status_code in [403, 429, 503] or resp.status_code != 200:
            return "unknown"

        full_text = resp.text
        # Explicit bot/CAPTCHA detection
        if any(p.search(full_text[:80000]) for p in CAPTCHA_PATTERNS):
            return "unknown"

        is_amazon = "amazon." in url.lower()
        is_flipkart = "flipkart." in url.lower()

        if is_amazon:
            return _detect_amazon_stock_status(full_text)
        text = full_text[:80000]
        if is_flipkart:
            oos_matched = any(p.search(text) for p in FLIPKART_OOS_INDICATORS)
        else:
            oos_matched = any(p.search(text) for p in OOS_INDICATORS)

        buyable = bool(re.search(r"add to cart|buy now|(?<!back )in stock", text, re.IGNORECASE))
        if oos_matched and not buyable:
            return "out_of_stock"
        if buyable:
            return "in_stock"
        return "unknown"
    except requests.RequestException as e:
        logger.warning(f"Availability check failed for {url}: {e}")
        return "unknown"


def check_deal_is_active(url: str, timeout: int = 8) -> bool:
    """False only when the page is clearly gone or out of stock. A block page stays active."""
    return inspect_stock(url, timeout=timeout) != "out_of_stock"


def extract_amazon_coupon(text: str, live_price: Optional[int] = None):
    """
    Extract any on-page Amazon coupon without minimum rupee threshold (capturing ₹10-₹50 or 2%-10% coupons).
    Checks DOM IDs/classes: #couponBadgeRegularVpc, #vpcButton, [id^="couponText"], [id*="couponBadge"],
    .newCouponBadge, #promoPriceBlockMessage_feature_div, .promoPriceBlockMessage, label[for*="checkbox"],
    #reinvent_price_desktop_newCouponBadge.
    """
    if not text:
        return None, None

    # Check targeted coupon blocks first
    coupon_blocks = []
    block_patterns = [
        r'id=["\'](?:couponBadgeRegularVpc|vpcButton|reinvent_price_desktop_newCouponBadge|promoPriceBlockMessage_feature_div)["\'][^>]*>(.*?)</div>',
        r'class=["\'][^"\']*(?:newCouponBadge|promoPriceBlockMessage)[^"\']*["\'][^>]*>(.*?)</div>',
        r'id=["\'](?:couponText[A-Za-z0-9_-]*)["\'][^>]*>(.*?)</span>',
        r'<label[^>]*for=["\'][^"\']*checkbox[^"\']*["\'][^>]*>(.*?)</label>',
    ]
    for b_pat in block_patterns:
        for m in re.finditer(b_pat, text, re.IGNORECASE | re.DOTALL):
            snippet = re.sub(r'<[^>]+>', ' ', m.group(1))
            snippet = re.sub(r'\s+', ' ', snippet).strip()
            if snippet:
                coupon_blocks.append(snippet)

    # Patterns for flat rupee and percentage coupons
    flat_patterns = [
        r'(?:Apply|Save|Extra|Collect)\s*(?:flat\s*)?(?:₹|Rs\.?|INR)\s*([\d,]+)\s*(?:off\s*)?(?:with\s*)?(?:coupon|voucher)',
        r'(?:Apply|Save|Extra)\s*(?:₹|Rs\.?)\s*([\d,]+)\s*coupon',
        r'(?:₹|Rs\.?)\s*([\d,]+)\s*coupon',
    ]
    pct_patterns = [
        r'(?:Apply|Save|Extra)\s*(\d{1,2})\s*%\s*(?:off\s*)?(?:with\s*)?coupon',
        r'(\d{1,2})\s*%\s*(?:off\s*)?(?:with\s*)?coupon',
    ]

    # Search in coupon blocks first, then fall back to full page text
    search_targets = coupon_blocks + [text]

    for target in search_targets:
        # Check flat
        for p in flat_patterns:
            m = re.search(p, target, re.IGNORECASE)
            if m:
                val = m.group(1).replace(",", "")
                try:
                    c_amt = int(val)
                    if 5 <= c_amt <= 25000:
                        c_text = f"Apply ₹{c_amt:,} coupon"
                        return c_amt, c_text
                except ValueError:
                    pass

        # Check percentage
        for p in pct_patterns:
            m = re.search(p, target, re.IGNORECASE)
            if m:
                try:
                    pct = float(m.group(1))
                    if 1 <= pct <= 70:
                        c_text = f"Apply {int(pct)}% coupon"
                        c_disc = int(round((live_price or 0) * pct / 100)) if live_price else None
                        return c_disc, c_text
                except ValueError:
                    pass

    return None, None


def extract_amazon_extra_offers(text: str):
    """
    Extract extra buying offers from Amazon offer boxes:
    #sopp_feature_div, #itembox-Cashback, #itembox-Partner, #snsAccordionRowMiddle,
    #ape_Detail_hero-quick-promo_Desktop_placement, #specialOffer_feature_div.
    - Amazon Pay / UPI Cashback
    - Subscribe & Save discount
    - Buy More Save More / Combo Offers
    """
    if not text:
        return []

    offers = []

    # 1. Amazon Pay / UPI / Rewards Cashback
    upi_patterns = [
        r'(?:Get|Flat|Earn)\s*(?:₹|Rs\.?|INR)\s*([\d,]+)\s*(?:back|cashback)\s*(?:with\s+Amazon\s+Pay\s+UPI)?',
        r'Flat\s*(?:₹|Rs\.?|INR)\s*([\d,]+)\s*cashback',
        r'Amazon\s+Pay\s+UPI[:\s]+(?:Get|Flat)?\s*(?:₹|Rs\.?|INR)\s*([\d,]+)\s*(?:back|cashback)?',
        r'Collect\s*(?:₹|Rs\.?|INR)\s*([\d,]+)\s*reward',
    ]
    for p in upi_patterns:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            amt = m.group(1).replace(",", "")
            try:
                amt_int = int(amt)
                if 10 <= amt_int <= 500:
                    offers.append(f"💸 ₹{amt_int} Cashback on Amazon Pay UPI")
                    break
            except ValueError:
                pass

    # 2. Subscribe & Save (S&S) Discount
    sns_patterns = [
        r'id=["\']snsAccordionRowMiddle["\']',
        r'Subscribe\s*&\s*Save',
        r'Save\s*(?:5%|10%|15%)\s*now\s+and\s+up\s+to\s+\d+%\s+on\s+repeat\s+deliveries',
        r'Save\s+up\s+to\s+\d+%\s+with\s+Subscribe\s*&\s*Save',
    ]
    if any(re.search(p, text, re.IGNORECASE) for p in sns_patterns):
        offers.append("🔄 Subscribe & Save: Extra 5%–10% Off")

    # 3. Buy More Save More / Combo Offers
    combo_patterns = [
        r'Buy\s+(\d+)\s+(?:Get|items,\s*get)\s+(\d+)%\s+Off',
        r'Buy\s+(\d+)\s+Save\s+(\d+)%',
        r'Save\s+(?:₹|Rs\.?)\s*(\d+)\s+when\s+you\s+buy\s+(\d+)',
    ]
    for p in combo_patterns:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            if "when you buy" in m.group(0).lower():
                offers.append(f"📦 Save ₹{m.group(1)} when you buy {m.group(2)}")
            else:
                offers.append(f"📦 Buy {m.group(1)} Get {m.group(2)}% Off")
            break

    # Deduplicate while preserving order
    unique_offers = []
    for off in offers:
        if off not in unique_offers:
            unique_offers.append(off)
    return unique_offers


def enrich_amazon_deal(url: str, timeout: int = 8) -> dict:
    """
    Fetch an Amazon product page and extract live stock status and enriched metadata:
    - stock_status: 'in_stock', 'out_of_stock', or 'unknown'
    - live_price: int or None
    - mrp: int or None
    - rating: float or None
    - review_count: int or None
    - coupon: str or None
    - bank_offer: str or None
    - hi_res_image: str or None
    """
    result = {
        "stock_status": "unknown",
        "live_price": None,
        "mrp": None,
        "rating": None,
        "review_count": None,
        "coupon": None,
        "coupon_text": None,
        "coupon_discount": None,
        "effective_price": None,
        "promo_code": None,
        "bank_offer": None,
        "bank_discount_amount": None,
        "extra_offers": [],
        "hi_res_image": None,
        "live_title": None,
        "blocked": False,
        "http_status": None,
        "diag_reason": None,
    }
    if not url:
        result["stock_status"] = "out_of_stock"
        result["diag_reason"] = "empty_url"
        return result
    if is_blocked_self_fetch_url(url):
        logger.debug("Skipping Amazon enrichment for self/redirector host: %s", url)
        result["diag_reason"] = "blocked_self_fetch"
        return result

    fetch_url = strip_affiliate_tracking_for_fetch(url)
    try:
        headers = dict(DEFAULT_STOCK_HEADERS)
        headers["User-Agent"] = random.choice(CHROME_USER_AGENTS)
        resp = requests.get(fetch_url, headers=headers, timeout=timeout, allow_redirects=True)
        result["http_status"] = resp.status_code
        if resp.status_code in [404, 410]:
            result["stock_status"] = "out_of_stock"
            result["diag_reason"] = f"http_{resp.status_code}"
            return result
        if resp.status_code in [403, 429, 503] or resp.status_code != 200:
            result["stock_status"] = "unknown"
            result["diag_reason"] = f"http_{resp.status_code}"
            return result

        text = resp.text
        text_head_lower = text[:80000].lower()
        # Explicit soft-404 / non-existent Amazon product page check
        if (
            "not a functioning page" in text_head_lower
            or "looking for something?" in text_head_lower
            or "dogs of amazon" in text_head_lower
        ):
            result["stock_status"] = "out_of_stock"
            result["diag_reason"] = "soft_404"
            return result
        # Explicit bot/CAPTCHA detection (never bypass — flag clearly for health diagnostics)
        if any(p.search(text[:80000]) for p in CAPTCHA_PATTERNS):
            result["stock_status"] = "unknown"
            result["blocked"] = True
            result["diag_reason"] = "captcha"
            return result

        # Check stock status across targeted availability DOM blocks & full HTML
        result["stock_status"] = _detect_amazon_stock_status(text)
        if result["stock_status"] == "out_of_stock":
            result["diag_reason"] = "oos"
            return result

        # 0. Live Product Title Extraction
        title_patterns = [
            r'<span id="productTitle"[^>]*>([^<]+)</span>',
            r'id="title"[^>]*>([^<]+)<',
            r'<meta property="og:title" content="([^"]+)"',
            r'<meta name="twitter:title" content="([^"]+)"',
            r'<meta name="title" content="([^"]+)"',
            r'<title>([^<]+)</title>',
        ]
        import html as html_lib
        for t_pat in title_patterns:
            t_m = re.search(t_pat, text, re.IGNORECASE)
            if t_m:
                raw_t = html_lib.unescape(t_m.group(1)).strip()
                clean_t = re.sub(r"^Amazon\.in:\s*Buy\s*", "", raw_t, flags=re.IGNORECASE)
                clean_t = re.sub(r"\s+at\s+Low\s+Prices\s+in\s+India.*$", "", clean_t, flags=re.IGNORECASE)
                clean_t = re.sub(r"\s*:\s*Amazon\.in.*$", "", clean_t, flags=re.IGNORECASE)
                clean_t = re.sub(r"\s*\|\s*Amazon\.in.*$", "", clean_t, flags=re.IGNORECASE)
                clean_t = re.sub(r"\s+", " ", clean_t).strip()
                if len(clean_t) >= 5 and "Robot Check" not in clean_t and "Page Not Found" not in clean_t and clean_t != "Amazon.in":
                    result["live_title"] = clean_t
                    break

        if not result["live_title"]:
            # Fallback to URL slug
            try:
                from dealbot.sources import extract_title_from_amazon_url_slug
                slug_t = extract_title_from_amazon_url_slug(url)
                if slug_t:
                    result["live_title"] = slug_t
            except Exception:
                pass

        if not result["live_title"] and os.getenv("KEEPA_API_KEY"):
            # Fallback to Keepa API
            try:
                m_asin = re.search(r"/(?:dp|d|gp/product)/([A-Z0-9]{10})", url)
                if m_asin:
                    k_asin = m_asin.group(1)
                    k_key = os.getenv("KEEPA_API_KEY")
                    k_resp = requests.get(f"https://api.keepa.com/product?key={k_key}&domain=10&asin={k_asin}", timeout=5)
                    if k_resp.status_code == 200:
                        k_data = k_resp.json()
                        if k_data.get("products"):
                            result["live_title"] = k_data["products"][0].get("title")
            except Exception:
                pass

        # 1. Live Price
        from dealbot.models import parse_rupees
        price_html = product_price_html(text)
        price_patterns = [
            r'class="a-price-whole"[^>]*>([\d,]+)',
            r'class="priceToPay"[^>]*>.*?class="a-offscreen"[^>]*>₹?\s*([\d,]+(?:\.\d+)?)',
            r'class="apexPriceToPay"[^>]*>.*?class="a-offscreen"[^>]*>₹?\s*([\d,]+(?:\.\d+)?)',
            r'id="corePriceDisplay_desktop_feature_div".*?class="a-price-whole"[^>]*>([\d,]+)',
            r'id="priceblock_dealprice"[^>]*>₹?\s*([\d,]+(?:\.\d+)?)',
            r'id="priceblock_ourprice"[^>]*>₹?\s*([\d,]+(?:\.\d+)?)',
        ]
        for pattern in price_patterns:
            m = re.search(pattern, price_html, re.IGNORECASE | re.DOTALL)
            if m:
                p = parse_rupees(m.group(1))
                if p and p > 0:
                    result["live_price"] = p
                    break

        # 2. MRP / Original Price
        mrp_patterns = [
            r'M\.R\.P\.?:.*?class="a-offscreen"[^>]*>₹?\s*([\d,]+(?:\.\d+)?)',
            r'class="basisPrice"[^>]*>.*?class="a-offscreen"[^>]*>₹?\s*([\d,]+(?:\.\d+)?)',
            r'class="a-price a-text-price"[^>]*>.*?class="a-offscreen"[^>]*>₹?\s*([\d,]+(?:\.\d+)?)',
            r'id="corePriceDisplay_desktop_feature_div".*?class="a-text-price"[^>]*>.*?class="a-offscreen"[^>]*>₹?\s*([\d,]+(?:\.\d+)?)',
        ]
        for pattern in mrp_patterns:
            m = re.search(pattern, price_html, re.IGNORECASE | re.DOTALL)
            if m:
                p = parse_rupees(m.group(1))
                # A smaller amount here is the unit price ("₹349.80 / count"), not the MRP
                if p and p >= (result["live_price"] or 1):
                    result["mrp"] = p
                    break

        # 3. Customer Rating
        rating_match = re.search(r'(?:id="acrPopover"[^>]*title="|class="a-icon-alt"[^>]*>)\s*([\d\.]+)\s*(?:out of 5|stars)', text, re.IGNORECASE)
        if rating_match:
            try:
                r_val = float(rating_match.group(1))
                if 1.0 <= r_val <= 5.0:
                    result["rating"] = round(r_val, 1)
            except ValueError:
                pass

        # 4. Review Count
        review_match = re.search(r'(?:id="acrCustomerReviewText"[^>]*>|id="averageCustomerReviews"[^>]*>[\s\S]*?>)\s*([\d,]+)\s*(?:ratings|reviews|customer reviews)', text, re.IGNORECASE)
        if review_match:
            try:
                result["review_count"] = int(review_match.group(1).replace(",", ""))
            except ValueError:
                pass

        if result["rating"] == 0 or result["rating"] == 0.0:
            result["rating"] = None
        if result["review_count"] == 0:
            result["review_count"] = None

        # 5. On-page Coupons & Effective Price (Requirement 1: Deep Small-Coupon Extractor)
        c_disc, c_txt = extract_amazon_coupon(text, result.get("live_price"))
        if c_disc is not None:
            result["coupon_discount"] = c_disc
        if c_txt is not None:
            result["coupon"] = c_txt
            result["coupon_text"] = c_txt

        # Fallback to legacy regex if helper missed anything
        if result["coupon_discount"] is None and result["coupon"] is None:
            coupon_patterns = [
                (r'Apply\s*(?:₹|Rs\.?)\s*(\d+)\s*coupon', "flat"),
                (r'Save\s*(?:₹|Rs\.?)\s*(\d+)\s*(?:with|at checkout|coupon)', "flat"),
                (r'Save\s*(\d+)\s*%\s*(?:with|at checkout|coupon)', "percent"),
                (r'Apply\s*(\d+)\s*%\s*coupon', "percent"),
                (r'id="couponBadge"[^>]*>([^<]+)', "badge"),
            ]
            for pattern, kind in coupon_patterns:
                m = re.search(pattern, text, re.IGNORECASE)
                if m:
                    raw_c = m.group(0).strip()
                    clean_c = re.sub(r"\s+", " ", raw_c)
                    if len(clean_c) <= 60:
                        result["coupon"] = clean_c
                        result["coupon_text"] = clean_c
                        if kind == "flat":
                            try:
                                c_amt = int(m.group(1))
                                if c_amt > 0:
                                    result["coupon_discount"] = c_amt
                            except (ValueError, IndexError):
                                pass
                        elif kind == "percent":
                            try:
                                pct = float(m.group(1))
                                if 0 < pct < 100 and result.get("live_price"):
                                    pct_disc = int(round(result["live_price"] * pct / 100))
                                    result["coupon_discount"] = min(pct_disc, 2000)
                            except (ValueError, IndexError):
                                pass
                        elif kind == "badge":
                            badge_txt = m.group(1)
                            flat_m = re.search(r'(?:₹|Rs\.?)\s*(\d+)', badge_txt)
                            pct_m = re.search(r'(\d+)\s*%', badge_txt)
                            if flat_m:
                                try:
                                    result["coupon_discount"] = int(flat_m.group(1))
                                except ValueError:
                                    pass
                            elif pct_m and result.get("live_price"):
                                try:
                                    pct_disc = int(round(result["live_price"] * float(pct_m.group(1)) / 100))
                                    result["coupon_discount"] = min(pct_disc, 2000)
                                except ValueError:
                                    pass
                        break

        # 6. Extra Buying Offers (UPI Cashback, S&S, Combo Offers)
        result["extra_offers"] = extract_amazon_extra_offers(text)

        if result.get("live_price") and result.get("coupon_discount"):
            disc = result["coupon_discount"]
            lp = result["live_price"]
            if disc < lp:
                result["effective_price"] = max(1, lp - disc)

        # Compute live discount_pct and effective_discount_pct
        lp = result.get("live_price")
        mrp = result.get("mrp")
        eff_p = result.get("effective_price") or lp
        if mrp and lp and mrp > lp > 0:
            result["discount_pct"] = int(round(((mrp - lp) / mrp) * 100))
            result["effective_discount_pct"] = int(round(((mrp - eff_p) / mrp) * 100))
        elif mrp and lp and mrp <= lp:
            result["discount_pct"] = 0
            result["effective_discount_pct"] = 0

        # 6. Promo Code Extraction
        promo_patterns = [
            r'(?:use|enter|apply)\s+code\s+([A-Za-z0-9_-]{3,20})\b',
            r'\bpromo\s+code\s*[:=]?\s*([A-Za-z0-9_-]{3,20})\b',
            r'\bcoupon\s+code\s*[:=]?\s*([A-Za-z0-9_-]{3,20})\b',
        ]
        ignored_codes = {"THE", "AND", "WITH", "FOR", "GET", "APPLY", "SAVE", "OFF", "FLAT", "AT", "CHECKOUT"}
        for p_pat in promo_patterns:
            p_m = re.search(p_pat, text, re.IGNORECASE)
            if p_m:
                cand = p_m.group(1).upper()
                if cand not in ignored_codes:
                    result["promo_code"] = cand
                    break

        # 7. Bank Offers & Flat Card Discount
        bank_match = re.search(
            r'(?:Flat\s*(?:₹|Rs\.?)\s*[\d,]+\s*(?:Instant\s+Discount|off)\s+on\s+[A-Za-z0-9 ]+|'
            r'Instant Discount up to ₹?[\d,]+ on [A-Za-z0-9 ]+|'
            r'Bank Offer: [^<]{5,80}|'
            r'10% Instant Discount on [A-Za-z0-9 ]+|'
            r'(?:₹|Rs\.?)\s*[\d,]+\s*(?:Instant Discount|off)\s+on\s+[A-Za-z0-9 ]+)',
            text,
            re.IGNORECASE,
        )
        if bank_match:
            b_text = re.sub(r"\s+", " ", bank_match.group(0).strip())[:80]
            result["bank_offer"] = b_text
            # Parse unambiguous flat rupee discount
            flat_m = re.search(r'(?:Flat\s*(?:₹|Rs\.?)\s*([\d,]+)|(?:₹|Rs\.?)\s*([\d,]+)\s*off|Instant Discount up to (?:₹|Rs\.?)\s*([\d,]+))', b_text, re.IGNORECASE)
            if flat_m:
                raw_amt = flat_m.group(1) or flat_m.group(2) or flat_m.group(3)
                try:
                    amt = int(raw_amt.replace(",", ""))
                    if 50 <= amt <= 25000:
                        result["bank_discount_amount"] = amt
                except ValueError:
                    pass

        # 8. High-Res Image
        hires_match = re.search(r'data-old-hires="([^"]+)"', text)
        if hires_match and hires_match.group(1).startswith("http"):
            result["hi_res_image"] = hires_match.group(1)
        else:
            dyn_match = re.search(r'data-a-dynamic-image=\'({[^}]+})\'', text)
            if dyn_match:
                try:
                    import json
                    img_dict = json.loads(dyn_match.group(1))
                    if isinstance(img_dict, dict) and img_dict:
                        best_img = max(img_dict.items(), key=lambda kv: kv[1][0] * kv[1][1] if isinstance(kv[1], list) and len(kv[1]) >= 2 else 0)
                        if best_img[0].startswith("http"):
                            result["hi_res_image"] = best_img[0]
                except Exception:
                    pass

        if result.get("live_price"):
            result["diag_reason"] = "ok" if result.get("mrp") else "ok_no_mrp"
        elif not price_html:
            result["diag_reason"] = "no_price_block"
        else:
            result["diag_reason"] = "no_price_match"

        return result
    except requests.RequestException as e:
        logger.warning(f"Enrichment request failed for {url}: {e}")
        result["diag_reason"] = "request_error"
        return result


def mark_telegram_deal_price_spike(
    token: str,
    chat_id: str,
    message_id: int,
    original_caption: str,
    new_price: int,
    is_photo: bool = True,
) -> bool:
    """
    Update a previously posted Telegram message to prepend:
    ⚠️ [DEAL ENDED — PRICE INCREASED TO ₹{new_price:,}]
    """
    if not token or not chat_id or not message_id:
        return False

    spike_prefix = f"⚠️ <b>[DEAL ENDED — PRICE INCREASED TO ₹{new_price:,}]</b>\n\n"
    cleaned_caption = re.sub(
        r"^(?:❌\s*<b>\[OFFER EXPIRED / OUT OF STOCK\]</b>|⚠️\s*<b>\[DEAL ENDED[^\]]*\]</b>)\s*",
        "",
        original_caption,
        flags=re.IGNORECASE,
    ).strip()
    spike_caption = f"{spike_prefix}{cleaned_caption}"
    if len(spike_caption) > 1024:
        spike_caption = spike_caption[:1020] + "..."

    endpoint = (
        f"https://api.telegram.org/bot{token}/editMessageCaption"
        if is_photo
        else f"https://api.telegram.org/bot{token}/editMessageText"
    )
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "parse_mode": "HTML",
    }
    if is_photo:
        payload["caption"] = spike_caption
    else:
        payload["text"] = spike_caption
        payload["disable_web_page_preview"] = True

    try:
        from dealbot.publisher import safe_telegram_post
        r = safe_telegram_post(endpoint, payload=payload, timeout=10)
        if r.status_code == 200:
            logger.info(f"Successfully updated Telegram message {message_id} as PRICE SPIKE (₹{new_price:,}).")
            return True
        else:
            logger.warning(f"Telegram edit message failed ({r.status_code}): {r.text}")
            return False
    except requests.RequestException as e:
        logger.error(f"Error calling Telegram edit message: {e}")
        return False


def mark_telegram_deal_expired(token: str, chat_id: str, message_id: int, original_caption: str, is_photo: bool = True) -> bool:
    """
    Update a previously posted Telegram message to prepend [OFFER EXPIRED / OUT OF STOCK].
    """
    if not token or not chat_id or not message_id:
        return False

    expired_caption = f"❌ <b>[OFFER EXPIRED / OUT OF STOCK]</b>\n\n{original_caption}"
    # Truncate if exceeds Telegram 1024 char caption limit
    if len(expired_caption) > 1024:
        expired_caption = expired_caption[:1020] + "..."

    endpoint = (
        f"https://api.telegram.org/bot{token}/editMessageCaption"
        if is_photo
        else f"https://api.telegram.org/bot{token}/editMessageText"
    )

    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "parse_mode": "HTML",
    }
    if is_photo:
        payload["caption"] = expired_caption
    else:
        payload["text"] = expired_caption
        payload["disable_web_page_preview"] = True

    try:
        from dealbot.publisher import safe_telegram_post
        r = safe_telegram_post(endpoint, payload=payload, timeout=10)
        if r.status_code == 200:
            logger.info(f"Successfully updated Telegram message {message_id} as EXPIRED.")
            return True
        else:
            logger.warning(f"Telegram edit message failed ({r.status_code}): {r.text}")
            return False
    except requests.RequestException as e:
        logger.error(f"Error calling Telegram edit message: {e}")
        return False


def reverify_active_deals(
    store,
    max_checks: int = 20,
    sleep_sec: float = 0.5,
    dry_run: bool = False,
) -> dict:
    """Re-verify active Amazon deals in StateStore using clean tag-free URLs (zero affiliate self-clicks).

    Saves the live price with its check time and flags confirmed OOS / >=25% price spikes.
    A page that shows no price (blocked, captcha) counts as "unknown", never as checked.
    """
    summary = {"checked": 0, "live": 0, "expired": 0, "spiked": 0, "unknown": 0}
    if store is None or not hasattr(store, "get_recent_active_deals"):
        return summary

    active_rows = store.get_recent_active_deals(limit=max_checks)
    if not active_rows:
        return summary

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    for idx, row in enumerate(active_rows[:max_checks]):
        if idx > 0 and sleep_sec > 0:
            time.sleep(sleep_sec)

        deal_id = str(row.get("deal_id") or "")
        canon_id = str(row.get("canonical_product_id") or "")
        asin = None
        for candidate in (canon_id, deal_id):
            m = re.search(r"\b(B0[A-Z0-9]{8}|[A-Z0-9]{10})\b", candidate.replace("amazon:", "").replace("amz-", ""), re.IGNORECASE)
            if m and len(m.group(1)) == 10:
                asin = m.group(1).upper()
                break
        if not asin:
            continue

        # Always fetch bare tag-free Amazon URL so zero affiliate clicks are logged
        clean_url = f"https://www.amazon.in/dp/{asin}"
        summary["checked"] += 1
        enrichment = enrich_amazon_deal(clean_url, timeout=8)
        stock_status = enrichment.get("stock_status", "unknown")

        chat_id = row.get("chat_id")
        msg_id = row.get("message_id")
        caption = row.get("caption") or ""
        posted_price = row.get("price")

        if stock_status == "out_of_stock":
            consecutive = store.increment_oos_count(deal_id) if hasattr(store, "increment_oos_count") else 2
            if consecutive >= 2:
                if not dry_run and token and chat_id and msg_id:
                    mark_telegram_deal_expired(token, chat_id, msg_id, caption)
                if hasattr(store, "mark_expired"):
                    store.mark_expired(deal_id)
                summary["expired"] += 1
        elif stock_status == "in_stock":
            if hasattr(store, "reset_oos_count"):
                store.reset_oos_count(deal_id)
            live_price = enrichment.get("effective_price") or enrichment.get("live_price")
            price_saved = store.save_live_price(deal_id, enrichment) if hasattr(store, "save_live_price") else bool(live_price)
            if live_price and posted_price and posted_price > 0 and live_price >= int(posted_price * 1.25):
                spikes = store.increment_spike_count(deal_id) if hasattr(store, "increment_spike_count") else 2
                if spikes >= 2:
                    if not dry_run and token and chat_id and msg_id:
                        mark_telegram_deal_price_spike(token, chat_id, msg_id, caption, live_price)
                    if hasattr(store, "mark_expired"):
                        store.mark_expired(deal_id)
                    summary["spiked"] += 1
                    continue
            else:
                if live_price and hasattr(store, "reset_spike_count"):
                    store.reset_spike_count(deal_id)
                if hasattr(store, "touch_checked"):
                    store.touch_checked(deal_id)
                summary["live" if price_saved else "unknown"] += 1
        else:
            if hasattr(store, "touch_checked"):
                store.touch_checked(deal_id)
            summary["unknown"] += 1

    return summary

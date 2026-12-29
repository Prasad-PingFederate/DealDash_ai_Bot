import copy
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

# "Rs.599 @ Amazon" at the end of a feed title: a price nobody checked.
_TITLE_PRICE_RE = re.compile(r"\s*(?:@|at|for|just|only)?\s*(?:₹|\brs\.?)\s*\d[\d,]*(?:\s*/-)?(?:\s*(?:@|on|at|-)\s*\w+)?\s*$", re.IGNORECASE)


def parse_rupees(value: Optional[str]) -> Optional[int]:
    """Pull a rupee amount out of strings like '₹1,499' or 'Rs. 799'."""
    if value is None:
        return None
    match = re.search(r"\d[\d,]*(?:\.\d+)?", str(value))
    if not match:
        return None
    try:
        amount = float(match.group(0).replace(",", ""))
    except ValueError:
        return None
    if amount <= 0 or amount > 500_000:
        return None
    return int(round(amount))


@dataclass
class Deal:
    id: str
    retailer: str
    title: str
    url: str
    description: Optional[str] = None
    current_price: Optional[str] = None
    original_price: Optional[str] = None
    discount_percent: Optional[int] = None
    category: Optional[str] = None
    image_url: Optional[str] = None
    expires_at: Optional[str] = None
    coupon_code: Optional[str] = None
    bank_offer: Optional[str] = None
    price_note: Optional[str] = None
    checked: bool = False
    # True only when current_price was read from the live Amazon page.
    price_verified: bool = False
    canonical_product_id: Optional[str] = None
    is_further_price_drop: bool = False
    rating: Optional[float] = None
    review_count: Optional[int] = None
    is_loot: bool = False
    coupon_discount: Optional[int] = None
    effective_price: Optional[int] = None
    effective_discount_pct: Optional[int] = None
    price_context: Optional[str] = None
    source_count: int = 1
    matched_sources: list = field(default_factory=list)
    source_platform: Optional[str] = None
    buy_confidence: Optional[int] = None
    price_trend_text: Optional[str] = None
    promo_code: Optional[str] = None
    bank_discount_amount: Optional[int] = None
    coupon_text: Optional[str] = None
    extra_offers: list = field(default_factory=list)
    claim_steps: list = field(default_factory=list)
    commission_rate: Optional[float] = None
    expected_commission: Optional[float] = None
    epc_score: Optional[float] = None

    def __post_init__(self):
        if not self.matched_sources:
            initial = self.source_platform or self.category or "feed"
            self.matched_sources = [initial]
        if self.source_count < len(self.matched_sources):
            self.source_count = len(self.matched_sources)

    @property
    def discount_pct(self) -> Optional[int]:
        return self.discount_percent

    @discount_pct.setter
    def discount_pct(self, val: Optional[int]) -> None:
        self.discount_percent = val

    def savings_rupees(self) -> Optional[int]:
        price = self.effective_price if self.effective_price is not None else parse_rupees(self.current_price)
        mrp = parse_rupees(self.original_price)
        if price is None or mrp is None or mrp <= price:
            return None
        return mrp - price

    def without_price(self) -> "Deal":
        """Copy with no price, discount, coupon or saving. Used to post a deal whose price is not confirmed."""
        plain = copy.copy(self)
        for name in ("current_price", "original_price", "discount_percent", "effective_price", "effective_discount_pct",
                     "coupon_code", "coupon_discount", "coupon_text", "promo_code", "bank_offer", "bank_discount_amount",
                     "price_note", "price_trend_text", "price_context", "buy_confidence"):
            setattr(plain, name, None)
        plain.extra_offers = []
        plain.checked = plain.is_loot = plain.is_further_price_drop = False
        plain._cached_ai_copy = None
        plain.title = _TITLE_PRICE_RE.sub("", self.title or "").strip() or self.title
        return plain

    def is_expired(self) -> bool:
        if not self.expires_at:
            return False
        try:
            exp = datetime.fromisoformat(self.expires_at.replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) >= exp
        except ValueError:
            return False

    def is_valid(self) -> bool:
        if not self.title or not self.url or not self.retailer:
            return False
        if not self.url.lower().startswith("https://"):
            return False
        if self.is_expired():
            return False
        return True

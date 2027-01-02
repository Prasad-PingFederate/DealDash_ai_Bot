from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import pytest

from dealbot.compliance import (
    IST,
    append_compliance_disclaimer,
    export_deal_to_bharatbazaro,
    format_compliance_disclaimer,
    to_bharatbazaro_schema,
)
from dealbot.profit_ranker import (
    compute_estimated_commission,
    compute_profit_score,
    get_category_commission_rate,
    get_verdict_multiplier,
    is_zero_commission_item,
    load_commission_config,
    normalize_category,
    should_publish,
)


def test_category_commission_rates():
    # Amazon India commission table, read on 2027-01-02
    assert get_category_commission_rate("beauty") == 0.0175
    assert get_category_commission_rate("watches") == 0.0175
    assert get_category_commission_rate("Fashion & Lifestyle") == 0.015
    assert get_category_commission_rate("toys") == 0.015
    assert get_category_commission_rate("Home & Kitchen") == 0.0125
    assert get_category_commission_rate("appliances") == 0.01
    assert get_category_commission_rate("books") == 0.01
    assert get_category_commission_rate("fitness") == 0.01
    assert get_category_commission_rate("Mobiles & Accessories") == 0.0075
    assert get_category_commission_rate("grocery") == 0.005
    assert get_category_commission_rate("electronics") == 0.005
    assert get_category_commission_rate("unknown_cat") == 0.0075


def test_no_rate_is_higher_than_amazon_pays():
    rates = [c["rate"] for c in load_commission_config()["categories"].values()]
    assert max(rates) == 0.0175


@pytest.mark.parametrize(
    "title, mrp, price, zero",
    [
        ("boAt Rockerz 255 Bluetooth Neckband", "₹2,990", "₹999", True),
        ("JBL Go 3 Portable Speaker", None, "₹2,499", True),
        ("boAt Airdopes 141 True Wireless Earbuds", "₹4,490", "₹999", False),
        ("Sony WH-CH520 Headphones", 5990, 3989, False),
        ("Noise Smart Watch with Speaker, Bluetooth Calling", "₹2,999", "₹1,299", False),
        ("Apple iPad 10th Gen 64GB WiFi", "₹39,900", "₹29,999", True),
        ("Apple 2025 MacBook Air, 16GB Memory, Backlit Keyboard, Touch ID", "₹99,900", "₹84,990", True),
        ("Apple Watch SE GPS 40mm Midnight Aluminium Case with Sport Band", "₹24,900", "₹22,900", True),
        ("Spigen Case for iPad Air 11 inch", "₹2,999", "₹1,499", False),
        ("Strap Compatible with Apple Watch Series 9", "₹999", "₹299", False),
        ("LG 20 L Solo Microwave Oven", "₹9,999", "₹6,490", True),
        ("Borosil Glass Mixing Bowl, Microwave Safe", "₹999", "₹549", False),
        ("Whirlpool 7 Kg Semi-Automatic Top Load Washing Machine", "₹13,000", "₹9,490", True),
        ("Whirlpool 7 Kg Fully Automatic Washing Machine", "₹19,000", "₹14,490", False),
        ("Amazon Pay eGift Card", None, "₹500", True),
        ("Milton Thermosteel Bottle 1 L", "₹1,200", "₹799", False),
    ],
)
def test_products_that_pay_nothing(title, mrp, price, zero):
    assert is_zero_commission_item(title, "", mrp=mrp, price=price) is zero


def test_compute_estimated_commission():
    # Fashion item: ₹1,500 @ 1.5% -> ₹22.50
    assert compute_estimated_commission(1500, "fashion") == 22.5

    # Electronics laptop: ₹40,000 @ 0.5% -> ₹200.0
    assert compute_estimated_commission(40000, "electronics") == 200.0

    # Home: ₹2,000 @ 1.25% -> ₹25.0
    assert compute_estimated_commission(2000, "home") == 25.0

    # Zero or negative
    assert compute_estimated_commission(0, "fashion") == 0.0
    assert compute_estimated_commission(-50, "fashion") == 0.0


def test_verdict_multipliers():
    # Screamer / All-Time Low -> 1.6
    assert get_verdict_multiplier({"badge_tier": "screamer"}) == 1.6
    assert get_verdict_multiplier("All-Time Low (25% below median)") == 1.6

    # Good buy -> 1.2
    assert get_verdict_multiplier({"badge_tier": "good"}) == 1.2
    assert get_verdict_multiplier("Good Buy deal") == 1.2

    # Newly tracked -> 0.9
    assert get_verdict_multiplier({"badge_tier": "neutral"}) == 0.9

    # Wait / normal price -> 0.0 (drops to zero)
    assert get_verdict_multiplier({"badge_tier": "wait"}) == 0.0
    assert get_verdict_multiplier("Normal price — wait for drop") == 0.0

    # Fake or inflated baseline -> 0.0
    assert get_verdict_multiplier("Fake MRP detected") == 0.0

    # Default fallback
    assert get_verdict_multiplier(None) == 1.0


def test_compute_profit_score():
    # ₹2,000 home deal (commission = ₹25) with Screamer verdict (x1.6) -> 40.0
    score = compute_profit_score(2000, "home", {"badge_tier": "screamer"})
    assert score == 40.0

    # Same deal with Wait verdict -> 0.0
    wait_score = compute_profit_score(2000, "home", {"badge_tier": "wait"})
    assert wait_score == 0.0


def test_should_publish_gate(monkeypatch):
    monkeypatch.setenv("MIN_EST_COMMISSION_INR", "8.0")
    monkeypatch.setenv("MIN_PROFIT_SCORE", "10.0")

    # Fashion deal: ₹1,000 @ 1.5% = ₹15 comm, Good Buy x1.2 = 18.0 score -> PASS
    passes, reason, metrics = should_publish(1000, "fashion", {"badge_tier": "good"})
    assert passes is True
    assert metrics["estimated_commission_inr"] == 15.0
    assert metrics["profit_score"] == 18.0

    # Low value electronics: ₹1,000 @ 0.5% = ₹5 comm (< 8 threshold) -> FAIL
    passes_low, reason_low, _ = should_publish(1000, "electronics", {"badge_tier": "screamer"})
    assert passes_low is False
    assert "below threshold" in reason_low

    # High commission but Normal price (wait tier -> multiplier 0.0 -> score 0 < 10) -> FAIL
    passes_wait, reason_wait, _ = should_publish(5000, "home", {"badge_tier": "wait"})
    assert passes_wait is False
    assert "Profit score 0.00 is below threshold" in reason_wait


def test_compliance_disclaimer():
    fixed_time = datetime(2026, 11, 19, 22, 0, tzinfo=IST)
    disclaimer = format_compliance_disclaimer(fixed_time)
    assert "Price & availability accurate as of 19 Nov, 22:00 IST" in disclaimer

    caption = "🔥 Super Deal: Boat Earbuds @ ₹999"
    full_caption = append_compliance_disclaimer(caption, fixed_time)
    assert caption in full_caption
    assert disclaimer in full_caption


def test_bharatbazaro_schema_export(tmp_path):
    deal_dict = {
        "asin": "B0BS1QCFHX",
        "title": "Sony WH-1000XM5",
        "brand": "Sony",
        "category": "electronics",
        "current_price": 19999,
        "original_price": 29999,
        "discount_percent": 33,
        "url": "https://www.amazon.in/dp/B0BS1QCFHX",
    }
    schema = to_bharatbazaro_schema(deal_dict, verdict={"badge_tier": "screamer", "verdict": "All-Time Low"})
    assert schema["asin"] == "B0BS1QCFHX"
    assert schema["effective_price"] == 19999.0
    assert schema["mrp"] == 29999.0
    assert schema["discount_pct"] == 33
    assert schema["badge_tier"] == "screamer"
    assert schema["verdict"] == "All-Time Low"

    # Export to JSON file in temporary directory
    export_dir = tmp_path / "data"
    export_deal_to_bharatbazaro(deal_dict, output_dir=export_dir)
    json_file = export_dir / "live_deals.json"
    assert json_file.exists()

    with open(json_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    assert len(data) == 1
    assert data[0]["asin"] == "B0BS1QCFHX"

"""
Autonomous AI Growth & Strategy Advisor ("Hermes Advisor").
Analyzes historical deal performance from SQLite, evaluates discounts, categories,
and stock stability, and uses Nous Hermes (or Gemini) to generate an actionable
growth strategy report for the channel administrator.
"""

import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
import requests

from dealbot.ai_copywriter import AICopywriter

logger = logging.getLogger("dealbot.growth_advisor")

HIGH_COMMISSION_CATEGORIES = {
    "beauty", "fashion", "home", "kitchen", "grocery", "kids", "toys", "baby", "watches", "luggage", "furniture",
}


def _extract_caption_title(caption: str) -> Optional[str]:
    """Extract product title from either legacy (🏷️ <b>...</b>) or modern format_caption HTML."""
    if not caption:
        return None
    legacy = re.search(r"🏷️\s*<b>(.*?)</b>", caption)
    if legacy:
        return legacy.group(1).strip()
    for m in re.finditer(r"<b>([^<]{8,140})</b>", caption):
        cand = m.group(1).strip()
        low = cand.lower()
        if any(
            skip in low
            for skip in (
                "buy now", "follow dealdash", "coupon trick", "bonus offer",
                "% off", "₹", "rs.", "★", "loot", "deal", "bank", "effective price",
            )
        ):
            continue
        return cand
    return None


def get_deal_metrics(db_path: str) -> Dict[str, Any]:
    """Extract quantitative performance, category commission mix, and revenue telemetry from SQLite state."""
    metrics: Dict[str, Any] = {
        "total_deals": 0,
        "deals_last_24h": 0,
        "deals_last_7d": 0,
        "active_deals": 0,
        "expired_deals": 0,
        "retailers": {},
        "categories": {},
        "high_commission_deals": 0,
        "high_commission_pct": 0.0,
        "total_expected_commission_inr": 0.0,
        "avg_expected_commission_inr": 0.0,
        "total_worth_it_votes": 0,
        "discounts": [],
        "sample_titles": [],
    }

    if not os.path.exists(db_path):
        return metrics

    now = datetime.now(timezone.utc)
    day_ago = (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")

    try:
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            cols = {row[1] for row in conn.execute("PRAGMA table_info(posted_deals)").fetchall()}
            select_cols = ["deal_id", "retailer", "caption", "status", "posted_at"]
            for opt in ("category", "discount", "effective_price", "price"):
                if opt in cols:
                    select_cols.append(opt)
            rows = conn.execute(
                f"SELECT {', '.join(select_cols)} FROM posted_deals ORDER BY posted_at DESC"
            ).fetchall()

            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "deal_telemetry" in tables:
                t_row = conn.execute(
                    "SELECT COUNT(*) AS cnt, COALESCE(SUM(expected_payout), 0) AS total_ep "
                    "FROM deal_telemetry"
                ).fetchone()
                if t_row and t_row["cnt"]:
                    metrics["total_expected_commission_inr"] = round(float(t_row["total_ep"] or 0.0), 2)
                    metrics["avg_expected_commission_inr"] = round(
                        float(t_row["total_ep"] or 0.0) / int(t_row["cnt"]), 2
                    )
            if "engagement" in tables:
                e_cols = {row[1] for row in conn.execute("PRAGMA table_info(engagement)").fetchall()}
                vote_col = "worth_taps" if "worth_taps" in e_cols else ("worth_it" if "worth_it" in e_cols else None)
                if vote_col:
                    e_row = conn.execute(f"SELECT COALESCE(SUM({vote_col}), 0) AS votes FROM engagement").fetchone()
                    if e_row:
                        metrics["total_worth_it_votes"] = int(e_row["votes"] or 0)
    except Exception as e:
        logger.warning(f"Could not query posted_deals table from {db_path}: {e}")
        return metrics

    metrics["total_deals"] = len(rows)
    for r in rows:
        r_keys = r.keys()
        posted = str(r["posted_at"] or "")
        status = r["status"] or "active"
        retailer = r["retailer"] or "Amazon"
        caption = r["caption"] or ""
        category = str(r["category"] or "other").strip().lower() if "category" in r_keys else "other"

        if status == "active":
            metrics["active_deals"] += 1
        else:
            metrics["expired_deals"] += 1

        if posted >= day_ago:
            metrics["deals_last_24h"] += 1
        if posted >= week_ago:
            metrics["deals_last_7d"] += 1

        metrics["retailers"][retailer] = metrics["retailers"].get(retailer, 0) + 1
        metrics["categories"][category] = metrics["categories"].get(category, 0) + 1
        if category in HIGH_COMMISSION_CATEGORIES:
            metrics["high_commission_deals"] += 1

        # Extract discount % from column or caption
        disc_val = r["discount"] if ("discount" in r_keys and r["discount"]) else None
        if disc_val:
            metrics["discounts"].append(int(disc_val))
        else:
            disc_match = re.search(r"(\d+)%\s*OFF", caption, re.IGNORECASE)
            if disc_match:
                metrics["discounts"].append(int(disc_match.group(1)))

        # Extract title from legacy or modern caption
        title = _extract_caption_title(caption)
        if title and len(metrics["sample_titles"]) < 10:
            metrics["sample_titles"].append(title)

    if metrics["total_deals"] > 0:
        metrics["high_commission_pct"] = round(
            (metrics["high_commission_deals"] / metrics["total_deals"]) * 100.0, 1
        )

    return metrics

def build_advisor_prompt(metrics: Dict[str, Any], sale_mode: str) -> str:
    total = metrics["total_deals"]
    d24 = metrics["deals_last_24h"]
    d7 = metrics["deals_last_7d"]
    active = metrics["active_deals"]
    expired = metrics["expired_deals"]
    retailers = metrics["retailers"]
    categories = metrics.get("categories", {})
    discounts = metrics["discounts"]
    high_comm_pct = metrics.get("high_commission_pct", 0.0)
    total_exp_comm = metrics.get("total_expected_commission_inr", 0.0)
    avg_exp_comm = metrics.get("avg_expected_commission_inr", 0.0)
    worth_votes = metrics.get("total_worth_it_votes", 0)

    avg_discount = round(sum(discounts) / len(discounts), 1) if discounts else 0
    max_discount = max(discounts) if discounts else 0
    deals_over_50 = sum(1 for d in discounts if d >= 50)
    oos_rate = round((expired / total * 100), 1) if total > 0 else 0

    sample_list = "\n".join(f"- {t}" for t in metrics["sample_titles"][:8]) if metrics["sample_titles"] else "None recorded yet."

    return (
        f"You are Nous Hermes, an autonomous AI Growth Strategist & Affiliate Revenue Auditor for an Indian Amazon Associates deal channel.\n"
        f"Audit the following channel metrics and produce an executive revenue & growth report with actionable recommendations.\n\n"
        f"CHANNEL TELEMETRY:\n"
        f"• Total Deals in Database: {total}\n"
        f"• Deals Posted (Last 24 Hours): {d24}\n"
        f"• Deals Posted (Last 7 Days): {d7}\n"
        f"• Active Deals: {active} | Expired / Out of Stock Deals: {expired} (OOS Rate: {oos_rate}%)\n"
        f"• Retailer Breakdown: {retailers}\n"
        f"• Category Mix: {categories}\n"
        f"• High-Commission Category Share (5%-8% Beauty/Fashion/Home/Kitchen/Grocery/Kids): {high_comm_pct}%\n"
        f"• Telemetry Expected Commission Potential: ₹{total_exp_comm:,.2f} total (Avg ₹{avg_exp_comm:,.2f}/order)\n"
        f"• Subscriber 'Worth it' Votes: {worth_votes}\n"
        f"• Average Deal Discount: {avg_discount}% | Highest Discount: {max_discount}% | 50%+ OFF Deals: {deals_over_50}\n"
        f"• Active Festive/Sale Mode: {sale_mode or 'Standard Operation'}\n\n"
        f"SAMPLE RECENT TITLES:\n{sample_list}\n\n"
        f"REPORT REQUIREMENTS:\n"
        f"Provide your analysis in clean GitHub-Flavored Markdown with the following sections:\n"
        f"### 1. 📊 Executive Performance Audit\n"
        f"(Assess discount quality, high-commission mix vs low-commission electronics, publishing volume, and out-of-stock rate)\n"
        f"### 2. 🎯 High-Commission Categories to Target This Week\n"
        f"(Focus on 6%-8% Amazon India commission categories: Beauty, Fashion, Watches, Luggage, Kitchen, Toys & impulse cookie-activators)\n"
        f"### 3. ⚠️ Critical Revenue Leaks & Improvements\n"
        f"(Identify gaps in category mix, timing, ticket size, or conversion friction)\n"
        f"### 4. 💡 Copywriting & Viral Hook Recommendations\n"
        f"(Suggest 3-4 punchy headline hooks and top trending hashtags e.g. #AmazonSteal, #LootDealIndia)\n"
        f"### 5. 🚀 Actionable Growth Playbook to Scale Commission & Subscribers\n"
        f"(Concrete tactical steps for Telegram, WhatsApp, X, Reels, and BharatBazaro.com this week)\n"
    )

def run_growth_advisor(db_path: str = "data/state.sqlite3", output_path: str = "reports/GROWTH_DIGEST.md") -> str:
    """Run the complete Growth Advisor audit and output a strategic briefing."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    logger.info("Initializing Autonomous AI Growth Advisor...")

    metrics = get_deal_metrics(db_path)
    sale_mode = os.getenv("SALE_MODE", "").strip().lower()

    copywriter = AICopywriter()
    provider_name = "Nous Hermes" if copywriter.provider in ["hermes", "nous-hermes", "openrouter"] else "Gemini AI"
    logger.info(f"Using AI Provider: {provider_name} ({copywriter.provider})")

    prompt = build_advisor_prompt(metrics, sale_mode)
    system_prompt = (
        "You are Nous Hermes, an elite autonomous e-commerce growth analyst. "
        "You deliver sharp, data-backed insights, constructive critiques, and high-ROI strategies for affiliate channels."
    )

    ai_analysis = copywriter.generate_text(prompt=prompt, system_prompt=system_prompt)
    if copywriter.last_engine == "gemma":
        provider_name = f"Gemma backup ({copywriter.hermes_model})"
    elif copywriter.last_engine == "gemini":
        provider_name = f"Gemini ({copywriter.model})"
    if not ai_analysis:
        logger.warning("AI generation failed or not configured. Generating standard quantitative digest.")
        ai_analysis = (
            "### 1. 📊 Executive Performance Audit\n"
            f"- Total Deals: {metrics['total_deals']} | Active: {metrics['active_deals']} | Expired: {metrics['expired_deals']}\n"
            f"- Last 24 Hours: {metrics['deals_last_24h']} posts\n"
            "- Discount Quality: Good average margin across active inventory.\n\n"
            "### 2. 🎯 Recommendations\n"
            "- Continue focusing on Amazon India verified lightning deals.\n"
            "- Ensure festive sale mode is active during major festival sales."
        )

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    report = (
        f"# 🧠 Autonomous DealDash AI Growth & Strategy Digest\n"
        f"*Generated on: {now_str} | Powered by: {provider_name}*\n\n"
        f"---\n\n"
        f"{ai_analysis}\n\n"
        f"---\n"
        f"*Autonomously generated by DealDash Growth Advisor.*"
    )

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(report, encoding="utf-8")
    logger.info(f"Saved growth report to {out_file.resolve()}")

    return report

if __name__ == "__main__":
    run_growth_advisor()

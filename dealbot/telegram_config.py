"""Single source of truth for the public Telegram channel link in DealDash_ai_Bot."""

from __future__ import annotations

import os

DEFAULT_TELEGRAM_CHANNEL_LINK = "https://t.me/Flash_Deals_Flipkart_Amazon"


def get_telegram_channel_link() -> str:
    """Return TELEGRAM_CHANNEL_LINK env var if set, else the single default URL."""
    val = (os.getenv("TELEGRAM_CHANNEL_LINK") or "").strip()
    return val or DEFAULT_TELEGRAM_CHANNEL_LINK

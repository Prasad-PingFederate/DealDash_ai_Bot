from __future__ import annotations

from pathlib import Path

from dealbot.telegram_config import DEFAULT_TELEGRAM_CHANNEL_LINK, get_telegram_channel_link


def test_default_and_env_override(monkeypatch):
    monkeypatch.delenv("TELEGRAM_CHANNEL_LINK", raising=False)
    assert get_telegram_channel_link() == DEFAULT_TELEGRAM_CHANNEL_LINK
    assert DEFAULT_TELEGRAM_CHANNEL_LINK.startswith("https://t.me/")

    monkeypatch.setenv("TELEGRAM_CHANNEL_LINK", "https://t.me/bharatbazaro_example")
    assert get_telegram_channel_link() == "https://t.me/bharatbazaro_example"

    monkeypatch.setenv("TELEGRAM_CHANNEL_LINK", "   ")
    assert get_telegram_channel_link() == DEFAULT_TELEGRAM_CHANNEL_LINK


def test_no_duplicate_hardcoded_channel_link_in_dealbot():
    root = Path(__file__).resolve().parents[1] / "dealbot"
    for name in ("publisher.py", "web_exporter.py", "ssg_engine.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert "t.me/Flash_Deals_Flipkart_Amazon" not in text, (
            f"Hardcoded Telegram link remains in dealbot/{name}; use get_telegram_channel_link()"
        )

"""Unit tests for dealbot.creators_price_client using fake HTTP responses (zero live calls)."""

from __future__ import annotations

import pytest

from dealbot import creators_price_client as client


class FakeResponse:
    def __init__(self, status_code: int, json_data=None, text: str = ""):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text

    def json(self):
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data


@pytest.fixture(autouse=True)
def _reset_cache():
    client.clear_token_cache()
    yield
    client.clear_token_cache()


def _oauth_ok():
    return FakeResponse(200, {"access_token": "tok-123", "expires_in": 3600})


def test_fetch_prices_normal_and_missing_item():
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append((url, headers, json))
        if url == client.TOKEN_URL:
            return _oauth_ok()
        return FakeResponse(
            200,
            {
                "itemsResult": {
                    "items": [
                        {
                            "asin": "B08X3Q32H6",
                            "offersV2": {
                                "listings": [
                                    {
                                        "price": {
                                            "money": {"amount": 4516.0, "currency": "INR"},
                                            "savingBasis": {"money": {"amount": 5995.0, "currency": "INR"}},
                                        },
                                        "availability": {"type": "IN_STOCK"},
                                    }
                                ]
                            },
                        },
                        {
                            # No price -> must be omitted, never guessed
                            "asin": "B000000002",
                            "offersV2": {"listings": [{}]},
                        },
                    ]
                }
            },
        )

    out = client.fetch_prices(
        ["b08x3q32h6", "B000000002", "B000000003", "INVALID"],
        client_id="cid",
        client_secret="csec",
        partner_tag="dammaiprasad-21",
        post_fn=fake_post,
        now_fn=lambda: 1700000000.0,
        sleep_fn=lambda _: None,
    )

    assert list(out.keys()) == ["B08X3Q32H6"]
    assert out["B08X3Q32H6"] == {
        "price": 4516.0,
        "mrp": 5995.0,
        "in_stock": True,
        "fetched_at_epoch": 1700000000.0,
    }
    assert len(calls) == 2
    assert calls[1][1]["x-marketplace"] == "www.amazon.in"
    assert calls[1][2]["itemIds"] == ["B08X3Q32H6", "B000000002", "B000000003"]


def test_fetch_prices_out_of_stock_with_price():
    def fake_post(url, headers=None, json=None, timeout=None):
        if url == client.TOKEN_URL:
            return _oauth_ok()
        return FakeResponse(
            200,
            {
                "itemsResult": {
                    "items": [
                        {
                            "asin": "B012345678",
                            "offersV2": {
                                "listings": [
                                    {
                                        "price": {"money": {"amount": 999.0}},
                                        "availability": {"type": "OUT_OF_STOCK"},
                                    }
                                ]
                            },
                        }
                    ]
                }
            },
        )

    out = client.fetch_prices(
        ["B012345678"],
        client_id="cid",
        client_secret="csec",
        partner_tag="dammaiprasad-21",
        post_fn=fake_post,
        now_fn=lambda: 1700000100.0,
    )
    assert out["B012345678"]["in_stock"] is False
    assert out["B012345678"]["mrp"] is None


def test_fetch_prices_rate_limit_stops_remaining_batches():
    get_items_calls = 0

    def fake_post(url, headers=None, json=None, timeout=None):
        nonlocal get_items_calls
        if url == client.TOKEN_URL:
            return _oauth_ok()
        get_items_calls += 1
        return FakeResponse(429, text="TooManyRequests")

    asins = [f"B0000000{i:02d}" for i in range(15)]
    out = client.fetch_prices(
        asins,
        client_id="cid",
        client_secret="csec",
        partner_tag="dammaiprasad-21",
        post_fn=fake_post,
        sleep_fn=lambda _: None,
    )
    assert out == {}
    assert get_items_calls == 1


def test_fetch_prices_login_refused_returns_empty():
    get_items_calls = 0

    def fake_post(url, headers=None, json=None, timeout=None):
        nonlocal get_items_calls
        if url == client.TOKEN_URL:
            return FakeResponse(401, text="invalid_client")
        get_items_calls += 1
        return FakeResponse(200, {})

    out = client.fetch_prices(
        ["B08X3Q32H6"],
        client_id="bad",
        client_secret="bad",
        partner_tag="dammaiprasad-21",
        post_fn=fake_post,
    )
    assert out == {}
    assert get_items_calls == 0


def test_fetch_prices_associate_not_eligible_returns_empty():
    def fake_post(url, headers=None, json=None, timeout=None):
        if url == client.TOKEN_URL:
            return _oauth_ok()
        return FakeResponse(403, text='{"message":"AssociateNotEligible"}')

    out = client.fetch_prices(
        ["B08X3Q32H6"],
        client_id="cid",
        client_secret="csec",
        partner_tag="dammaiprasad-21",
        post_fn=fake_post,
    )
    assert out == {}


def test_fetch_prices_batches_over_ten_with_pacing():
    batch_sizes = []
    sleeps = []

    def fake_post(url, headers=None, json=None, timeout=None):
        if url == client.TOKEN_URL:
            return _oauth_ok()
        batch_sizes.append(len(json["itemIds"]))
        return FakeResponse(200, {"itemsResult": {"items": []}})

    asins = [f"B0000000{i:02d}" for i in range(12)]
    out = client.fetch_prices(
        asins,
        client_id="cid",
        client_secret="csec",
        partner_tag="dammaiprasad-21",
        min_interval_sec=1.0,
        post_fn=fake_post,
        sleep_fn=sleeps.append,
    )
    assert out == {}
    assert batch_sizes == [10, 2]
    assert sleeps == [1.0]

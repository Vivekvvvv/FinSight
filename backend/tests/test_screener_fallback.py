from __future__ import annotations

import pytest

from backend.tools import screener, screener_providers


class _FakeFastInfo:
    last_price = 195.5
    market_cap = 3_000_000_000_000
    last_volume = 50_000_000


class _FakeTicker:
    fast_info = _FakeFastInfo()


@pytest.fixture(autouse=True)
def _isolate_providers(monkeypatch):
    monkeypatch.setattr(screener_providers, "ALPHA_VANTAGE_API_KEY", "")
    monkeypatch.setattr(screener_providers, "_CN_HK_LIVE_UNAVAILABLE_UNTIL", {})


@pytest.fixture(autouse=True)
def _eastmoney_full_market_offline(monkeypatch):
    """本文件测的是 CN/HK fallback 链（eastmoney_quote / 静态池 / 冷却）。

    固定东财全市场源返回 None，使回退验证独立于网络和测试顺序。"""
    import backend.tools.cn_screener as _cn_screener

    monkeypatch.setattr(_cn_screener, "eastmoney_screen_stocks", lambda **kwargs: None)


@pytest.fixture(autouse=True)
def _nasdaq_public_market_offline(monkeypatch):
    monkeypatch.setattr(screener, "nasdaq_screen_stocks", lambda **_kwargs: None)


def _fake_us_fallback(market, filters, limit, sort_by, sort_order):
    return {
        "success": True,
        "market": market,
        "items": [
            {
                "symbol": "AAPL",
                "name": "Apple",
                "price": 195.5,
                "market_cap": 3_000_000_000_000,
            }
        ][:limit],
        "count": 1,
        "source": "test_fallback",
        "sort": {"by": sort_by, "order": sort_order},
        "filters": filters or {},
    }


def test_screener_uses_fallback_without_fmp_key(monkeypatch):
    monkeypatch.setattr(screener, "FMP_API_KEY", "")

    def _fail_yfinance(*_args, **_kwargs):
        raise AssertionError("US no-key screener should not wait on yfinance")

    monkeypatch.setattr(screener, "_yfinance_screen_stocks", _fail_yfinance)

    result = screener.screen_stocks(market="US", limit=10)

    assert result["success"] is True
    assert {item["symbol"] for item in result["items"]} >= {"AAPL", "MSFT"}
    assert result["source"] == "static_market_demo"


def test_screener_prefers_nasdaq_public_market_without_fmp_key(monkeypatch):
    monkeypatch.setattr(screener, "FMP_API_KEY", "")
    expected = {
        "success": True,
        "market": "US",
        "items": [{"symbol": f"REAL{index:03d}"} for index in range(120)],
        "count": 120,
        "source": "nasdaq_public_screener",
    }
    monkeypatch.setattr(screener, "nasdaq_screen_stocks", lambda **_kwargs: expected)

    result = screener.screen_stocks(market="US", limit=120)

    assert result is expected
    assert result["count"] == 120


def test_screener_invalid_sort_falls_back(monkeypatch):
    monkeypatch.setattr(screener, "FMP_API_KEY", "")
    monkeypatch.setattr(screener, "_yfinance_screen_stocks", _fake_us_fallback)

    result = screener.screen_stocks(market="US", sort_by="bad", sort_order="bad")

    assert result["sort"] == {"by": "marketCap", "order": "desc"}


def test_screener_cn_without_key_uses_yfinance_popular(monkeypatch):
    monkeypatch.setattr(screener, "FMP_API_KEY", "")
    monkeypatch.setattr(
        screener_providers,
        "fetch_cn_hk_quote_metrics",
        lambda symbol, **_kwargs: {
            "symbol": symbol,
            "name": symbol,
            "last_price": 10,
            "market_cap": 1000,
        },
    )

    result = screener.screen_stocks(market="CN", limit=10)

    assert result["success"] is True
    assert result["market"] == "CN"
    assert result["items"]
    assert result["items"][0]["country"] == "CN"
    assert result["warning"] is None
    assert result["source"] == "eastmoney_quote"
    assert "免费行情源" in result["capability_note"]


def test_screener_hk_without_key_uses_yfinance_popular(monkeypatch):
    monkeypatch.setattr(screener, "FMP_API_KEY", "")
    monkeypatch.setattr(
        screener_providers,
        "fetch_cn_hk_quote_metrics",
        lambda symbol, **_kwargs: {
            "symbol": symbol,
            "name": symbol,
            "last_price": 20,
            "market_cap": 2000,
        },
    )

    result = screener.screen_stocks(market="HK", limit=10)

    assert result["success"] is True
    assert result["market"] == "HK"
    assert result["items"]
    assert result["items"][0]["country"] == "HK"
    assert result["warning"] is None
    assert result["source"] == "eastmoney_quote"


def test_screener_cn_uses_tencent_quote_when_available(monkeypatch):
    monkeypatch.setattr(screener, "FMP_API_KEY", "")
    monkeypatch.setattr(
        screener_providers,
        "fetch_cn_hk_quote_metrics",
        lambda symbol, **_kwargs: {
            "symbol": symbol,
            "name": symbol,
            "last_price": 10,
            "market_cap": 1000,
            "source": "tencent_quote",
        },
    )

    result = screener.screen_stocks(market="CN", limit=10)

    assert result["success"] is True
    assert result["source"] == "tencent_quote"
    assert result["warning"] is None


def test_screener_cn_static_pool_fills_first_page_when_live_source_is_slow(monkeypatch):
    monkeypatch.setattr(screener, "FMP_API_KEY", "")
    _live_until = {"CN": 0.0, "HK": 0.0}
    monkeypatch.setattr(screener_providers, "_CN_HK_LIVE_UNAVAILABLE_UNTIL", _live_until)
    monkeypatch.setattr(screener, "_CN_HK_LIVE_UNAVAILABLE_UNTIL", _live_until)
    monkeypatch.setattr(screener_providers, "fetch_cn_hk_quote_metrics", lambda *_args, **_kwargs: None)

    result = screener.screen_stocks(market="CN", limit=10)

    assert result["success"] is True
    assert result["market"] == "CN"
    assert result["source"] == "static_market_demo"
    assert result["count"] == 10
    assert len({item["symbol"] for item in result["items"]}) == 10
    assert screener._CN_HK_LIVE_UNAVAILABLE_UNTIL["CN"] > 0


@pytest.mark.parametrize(("market", "symbols"), [
    ("CN", ["600519.SS", "000001.SZ"]), ("HK", ["0700.HK", "9988.HK"]),
])
@pytest.mark.parametrize(("volume", "expected_count"), [(None, 0), (999, 0), (1000, 1)])
def test_screener_volume_filter_requires_observed_volume(monkeypatch, market, symbols, volume, expected_count):
    from backend.tools import cn_screener

    cooldown = {}
    monkeypatch.setattr(cn_screener, "eastmoney_screen_stocks", lambda **_kwargs: None)
    monkeypatch.setattr(screener_providers, "_POPULAR_TICKERS", {market: symbols})
    monkeypatch.setattr(screener_providers, "_CN_HK_LIVE_UNAVAILABLE_UNTIL", cooldown)
    monkeypatch.setattr(screener_providers, "fetch_cn_hk_quote_metrics", lambda symbol, **_kwargs: {
        "symbol": symbol, "last_price": 20, "market_cap": 2000,
        "volume": volume if symbol == symbols[0] else None,
    })
    monkeypatch.setattr(screener_providers, "_static_fallback_items", lambda *_args: [
        {"symbol": symbols[1], "volume": 10_000_000},
    ])

    result = screener.screen_stocks(market=market, filters={"volumeMoreThan": 1000}, limit=2)

    assert result["count"] == expected_count
    assert [item["volume"] for item in result["items"]] == ([1000] if expected_count else [])
    assert cooldown == {}


@pytest.mark.parametrize(("key", "field", "wrong"), [
    ("priceMoreThan", "last_price", 999),
    ("priceLowerThan", "last_price", 1001),
    ("marketCapMoreThan", "market_cap", 999),
    ("marketCapLowerThan", "market_cap", 1001),
])
def test_cn_hk_price_and_cap_filters_require_observations(monkeypatch, key, field, wrong):
    symbols = ["0700.HK", "9988.HK"]
    monkeypatch.setattr(screener_providers, "_POPULAR_TICKERS", {"HK": symbols})
    monkeypatch.setattr(screener_providers, "_CN_HK_LIVE_UNAVAILABLE_UNTIL", {})
    rows = {
        symbols[0]: {"last_price": 1000, "market_cap": 1000, field: None},
        symbols[1]: {"last_price": 1000, "market_cap": 1000, field: wrong},
    }
    monkeypatch.setattr(screener_providers, "fetch_cn_hk_quote_metrics", lambda symbol, **_kw: rows[symbol])
    monkeypatch.setattr(screener_providers, "_static_fallback_items", lambda *_args: [
        {"symbol": "0005.HK", "price": 1000, "market_cap": 1000},
    ])

    result = screener_providers._cn_hk_popular_stocks("HK", {key: 1000}, 2, "marketCap", "desc")
    assert result["items"] == []

    rows[symbols[1]][field] = 1000
    result = screener_providers._cn_hk_popular_stocks("HK", {key: 1000}, 2, "marketCap", "desc")
    assert [row["symbol"] for row in result["items"]] == [symbols[1]]
    assert result["capability_note"] == "当前仅返回满足数值条件且有实测数据的标的。"


def test_screener_hk_static_pool_fills_first_page_when_live_source_is_slow(monkeypatch):
    monkeypatch.setattr(screener, "FMP_API_KEY", "")
    _live_until = {"CN": 0.0, "HK": 0.0}
    monkeypatch.setattr(screener_providers, "_CN_HK_LIVE_UNAVAILABLE_UNTIL", _live_until)
    monkeypatch.setattr(screener, "_CN_HK_LIVE_UNAVAILABLE_UNTIL", _live_until)
    monkeypatch.setattr(screener_providers, "fetch_cn_hk_quote_metrics", lambda *_args, **_kwargs: None)

    result = screener.screen_stocks(market="HK", limit=10)

    assert result["success"] is True
    assert result["market"] == "HK"
    assert result["source"] == "static_market_demo"
    assert result["count"] == 10
    assert len({item["symbol"] for item in result["items"]}) == 10


@pytest.mark.parametrize(
    ("market", "expected_symbol"),
    [
        ("US", "ADBE"),
        ("CN", "601919.SS"),
        ("HK", "1928.HK"),
    ],
)
def test_static_fallback_pools_cover_at_least_thirty_named_symbols(market, expected_symbol):
    items = screener._static_fallback_items(market, {})

    assert len(items) >= 30
    assert len({item["symbol"] for item in items}) == len(items)
    assert expected_symbol in {item["symbol"] for item in items}
    assert all(item.get("name") and item["name"] != item["symbol"] for item in items)


def test_screener_cn_skips_live_source_during_cooldown(monkeypatch):
    monkeypatch.setattr(screener, "FMP_API_KEY", "")
    monkeypatch.setattr(screener_providers, "_CN_HK_LIVE_UNAVAILABLE_UNTIL", {"CN": 999999999.0, "HK": 0.0})

    def _fail_quote(*_args, **_kwargs):
        raise AssertionError("CN live source should be skipped while cooldown is active")

    monkeypatch.setattr(screener_providers, "fetch_cn_hk_quote_metrics", _fail_quote)

    result = screener.screen_stocks(market="CN", limit=10)

    assert result["success"] is True
    assert result["source"] == "static_market_demo"
    assert result["count"] == 10


def test_screener_fallback_result_keeps_items_and_results_alias(monkeypatch):
    monkeypatch.setattr(screener, "FMP_API_KEY", "")
    monkeypatch.setattr(screener_providers.yf, "Ticker", lambda _symbol: _FakeTicker())

    result = screener._yfinance_popular_stocks("US", {}, 1, "marketCap", "desc")

    assert "items" in result
    assert "results" in result
    assert result["items"] == result["results"]
    assert result["items"][0]["country"] == "US"

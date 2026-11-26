from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from backend.agents.price_agent import AllSourcesFailedError, PriceAgent


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"price": 999, "success": False}, {"price": 999, "error": "failed"},
    {"price": 999, "status": " Failed "}, {"price": 999, "ticker": "MSFT"},
    {"price": float("nan")}, {"price": True},
])
@pytest.mark.parametrize("cached", [False, True])
async def test_failed_quotes_are_not_used_or_cached(bad, cached):
    valid = {"ticker": "AAPL", "price": 123.0, "source": "finnhub", "as_of": "2026-11-26T03:00:00Z"}
    cache = MagicMock()
    cache.get.return_value = bad if cached else None
    tools = SimpleNamespace(
        _fetch_with_yfinance=MagicMock(return_value=bad),
        _fetch_with_finnhub=MagicMock(return_value=valid),
    )
    agent = PriceAgent(None, cache, tools)
    result = await agent._initial_search("AAPL price", "AAPL")
    assert result == valid
    tools._fetch_with_finnhub.assert_called_once_with("AAPL")
    cache.set.assert_called_once_with("AAPL:price:realtime", valid, agent.CACHE_TTL)


@pytest.mark.asyncio
async def test_failed_search_quote_produces_typed_unavailability():
    cache = MagicMock()
    cache.get.return_value = None
    tools = SimpleNamespace(_search_for_price=lambda _ticker: {"price": 999, "success": False})
    with pytest.raises(AllSourcesFailedError):
        await PriceAgent(None, cache, tools)._initial_search("AAPL price", "AAPL")


@pytest.mark.asyncio
async def test_legacy_quote_text_is_still_accepted():
    cache = MagicMock()
    cache.get.return_value = None
    # 与 backend/tools/price_providers.py 实际输出的文本格式保持一致
    text = "AAPL Current Price: $150.00 | Change: $1.00 (+0.67%)"
    tools = SimpleNamespace(_fetch_with_yfinance=lambda _ticker: text)
    assert await PriceAgent(None, cache, tools)._initial_search("AAPL price", "AAPL") == text

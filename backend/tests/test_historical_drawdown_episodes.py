from types import SimpleNamespace

import pandas as pd
import pytest

from backend.tools import price


@pytest.mark.parametrize("closes, drawdowns", [
    ([100, 90, 100, 80, 100, 70, 100], ["-10.00%", "-20.00%", "-30.00%"]),
    ([100, 90, 110, 88, 110], ["-10.00%", "-20.00%"]),
])
def test_recovered_drawdowns_are_reported_as_separate_episodes(monkeypatch, closes, drawdowns):
    history = pd.DataFrame({"Close": closes}, index=pd.date_range("2026-01-01", periods=len(closes)))
    monkeypatch.setattr(price.yf, "Ticker", lambda _ticker: SimpleNamespace(history=lambda **_kwargs: history))
    result = price.analyze_historical_drawdowns("AAPL")
    assert result.count("- Drawdown:") == len(drawdowns)
    assert all(value in result for value in drawdowns)


def test_ongoing_drawdown_remains_visible(monkeypatch):
    history = pd.DataFrame({"Close": [100, 90, 80]}, index=pd.date_range("2026-01-01", periods=3))
    monkeypatch.setattr(price.yf, "Ticker", lambda _ticker: SimpleNamespace(history=lambda **_kwargs: history))
    result = price.analyze_historical_drawdowns("AAPL")
    assert result.count("- Drawdown:") == 1
    assert "-20.00%" in result
    assert "Ongoing" in result

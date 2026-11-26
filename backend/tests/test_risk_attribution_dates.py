import numpy as np
import pandas as pd
import pytest

from backend.services import risk_attribution


def _rows():
    prices = 100 * np.cumprod(1 + np.random.default_rng(7).normal(0.001, 0.02, 45))
    return [
        {"time": day.strftime("%Y-%m-%d"), "close": float(price)}
        for day, price in zip(pd.date_range("2026-01-02", periods=45, freq="B"), prices)
    ]


@pytest.mark.parametrize("gap", ["missing_close", "missing_day"])
def test_identical_prices_with_a_gap_use_the_same_return_periods(monkeypatch, gap):
    import backend.tools
    rows = _rows()
    stock_rows = [dict(row) for row in rows]
    if gap == "missing_close":
        stock_rows[16]["close"] = None
    else:
        stock_rows.pop(16)
    monkeypatch.setattr(backend.tools, "get_stock_historical_data", lambda ticker, **_kwargs:
                        {"kline_data": rows if ticker == "MARKET" else stock_rows})
    result = risk_attribution.calculate_risk_attribution(
        [{"ticker": "AAA", "market_value": 1000}], market_ticker="MARKET",
    )
    assert result["positions"][0]["beta_estimated"] is True
    assert result["positions"][0]["beta"] == pytest.approx(1.0)
    assert result["idiosyncratic_risk_pct"] == 0.0


@pytest.mark.parametrize("dates", ["different_calendar", "unknown_calendar"])
def test_unaligned_calendars_do_not_claim_a_measured_beta(monkeypatch, dates):
    import backend.tools
    rows = _rows()
    stock_rows = [dict(row) for row in rows]
    for row in stock_rows:
        row["time"] = "2027" + row["time"][4:] if dates == "different_calendar" else None
    monkeypatch.setattr(backend.tools, "get_stock_historical_data", lambda ticker, **_kwargs:
                        {"kline_data": rows if ticker == "MARKET" else stock_rows})
    result = risk_attribution.calculate_risk_attribution(
        [{"ticker": "AAA", "market_value": 1000}], market_ticker="MARKET",
    )
    assert result["positions"][0]["beta_estimated"] is False
    assert result["beta_unavailable_tickers"] == ["AAA"]
    assert result["fallback_reason"] == "beta_unavailable"


def test_zero_variance_in_aligned_window_marks_beta_unavailable(monkeypatch):
    import backend.tools

    stock = _rows()[:35]
    market = _rows()
    for bar in market[:35]:
        bar["close"] = 100.0
    monkeypatch.setattr(
        backend.tools, "get_stock_historical_data",
        lambda ticker, **_kwargs: {"kline_data": market if ticker == "MARKET" else stock},
    )

    result = risk_attribution.calculate_risk_attribution(
        [{"ticker": "AAA", "market_value": 1000}], market_ticker="MARKET",
    )

    assert result["positions"][0]["beta"] == 1.0
    assert result["positions"][0]["beta_estimated"] is False
    assert result["beta_unavailable_tickers"] == ["AAA"]
    assert result["fallback_reason"] == "beta_unavailable"
    assert result["method"] == "simplified"

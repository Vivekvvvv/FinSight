import pytest

from backend.tools.price_portfolio import _normalize_positions


@pytest.mark.parametrize("invalid", [
    {"ticker": "AAPL", "success": False},
    {"ticker": "AAPL", "error": "unavailable"},
    {"ticker": "AAPL", "status": " Failed "},
    {"ticker": "AAPL", "symbol": "MSFT"},
    {"ticker": ["AAPL"]},
    {"ticker": 123, "symbol": "AAPL"},
])
def test_failed_or_conflicting_positions_cannot_distort_factor_weights(invalid):
    result = _normalize_positions([
        {**invalid, "weight": 1.0}, {"ticker": "MSFT", "weight": 1.0},
    ])
    assert result == [{"ticker": "MSFT", "weight": 1.0, "quantity": None}]


@pytest.mark.parametrize("identity", [{"symbol": " msft "}, {"ticker": "msft", "symbol": " MSFT "}])
def test_valid_position_aliases_still_normalize(identity):
    assert _normalize_positions([{**identity, "quantity": 10}]) == [
        {"ticker": "MSFT", "weight": 1.0, "quantity": 10.0},
    ]

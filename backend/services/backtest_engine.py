from __future__ import annotations

import logging
import math
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from backend.services.backtest_strategies import SUPPORTED_STRATEGIES, build_strategy_signals
from backend.tools import fetch_cn_hk_kline, get_stock_historical_data
from backend.tools.cn_hk_market import detect_market

logger = logging.getLogger(__name__)

_MIN_PRICE_POINTS = 40


@dataclass
class PricePoint:
    time: str
    close: float


class BacktestEngine:
    def __init__(self, *, default_fee_bps: float = 5.0, default_slippage_bps: float = 3.0) -> None:
        fee_bps = self._finite_number(default_fee_bps)
        slippage_bps = self._finite_number(default_slippage_bps)
        self.default_fee_bps = fee_bps if fee_bps is not None else 5.0
        self.default_slippage_bps = slippage_bps if slippage_bps is not None else 3.0

    @staticmethod
    def _finite_number(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return parsed if math.isfinite(parsed) else None

    @staticmethod
    def list_strategies() -> list[dict[str, Any]]:
        return deepcopy(SUPPORTED_STRATEGIES)

    @staticmethod
    def _parse_date(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
            return datetime(parsed.year, parsed.month, parsed.day)
        except Exception:
            return None

    @staticmethod
    def _filter_by_date(points: list[PricePoint], start_date: str | None, end_date: str | None) -> list[PricePoint]:
        start = BacktestEngine._parse_date(start_date)
        end = BacktestEngine._parse_date(end_date)
        if start is None and end is None:
            return points

        output: list[PricePoint] = []
        for point in points:
            dt = BacktestEngine._parse_date(point.time)
            if dt is None:
                continue
            if start and dt < start:
                continue
            if end and dt > end:
                continue
            output.append(point)
        return output

    @staticmethod
    def _normalize_points(raw: list[dict[str, Any]], ticker: str | None = None) -> list[PricePoint]:
        by_time: dict[str, PricePoint] = {}
        for item in raw:
            if (not isinstance(item, dict) or item.get("error") or item.get("success") is False
                or str(item.get("status") or "").strip().lower() in {"error", "failed", "unavailable"}):
                continue
            if ticker and any(value is not None and str(value).strip().upper() != ticker.strip().upper()
                              for value in (item.get("symbol"), item.get("ticker"))):
                continue
            close = BacktestEngine._finite_number(item.get("close"))
            if close is None or close <= 0:
                continue  # 停牌/脏数据的 0 价 bar：入回测会在买入路径 cash/(0*...) 除零 500
            ts = str(item.get("time") or "").strip()
            parsed_date = BacktestEngine._parse_date(ts)
            if parsed_date is None:
                continue
            ts = parsed_date.date().isoformat()
            by_time[ts] = PricePoint(time=ts, close=close)
        points = list(by_time.values())
        points.sort(key=lambda p: p.time)
        return points

    def _load_series(
        self, ticker: str, market: str | None = None, *,
        start_date: str | None = None, end_date: str | None = None,
    ) -> tuple[list[PricePoint], str]:
        primary_points: list[PricePoint] = []
        primary_source = "unavailable"
        try:
            payload = get_stock_historical_data(ticker, period="5y", interval="1d")
        except Exception:
            logger.warning("[Backtest] primary historical provider failed")
            payload = None
        if (isinstance(payload, dict) and payload.get("success") is not False and not payload.get("error")
            and str(payload.get("status") or "").strip().lower() not in {"error", "failed", "unavailable"} and not any(
            value is not None and str(value).strip().upper() != ticker.strip().upper()
            for value in (payload.get("symbol"), payload.get("ticker"))
        )):
            kline = payload.get("kline_data")
            if isinstance(kline, list):
                points = self._normalize_points(kline, ticker)
                if points:
                    primary_points = self._filter_by_date(points, start_date, end_date)
                    primary_source = str(payload.get("source") or "historical")
                    if len(primary_points) >= _MIN_PRICE_POINTS:
                        return primary_points, primary_source

        market_norm = str(market or "").strip().upper() or detect_market(ticker)
        if market_norm in {"CN", "HK"}:
            try:
                fallback = fetch_cn_hk_kline(ticker, limit=1200)
            except Exception:
                logger.warning("[Backtest] CN/HK historical provider failed")
                fallback = None
            if isinstance(fallback, list):
                points = self._normalize_points(fallback, ticker)
                if points:
                    fallback_points = self._filter_by_date(points, start_date, end_date)
                    if primary_source == "unavailable" or len(fallback_points) > len(primary_points):
                        return fallback_points, "eastmoney_kline"

        return primary_points, primary_source

    @staticmethod
    def _max_drawdown(equity_curve: list[dict[str, Any]], initial_equity: float | None = None) -> float:
        if not equity_curve:
            return 0.0
        peak = float(initial_equity) if initial_equity is not None else float(equity_curve[0]["equity"])
        worst = 0.0
        for item in equity_curve:
            equity = float(item["equity"])
            peak = max(peak, equity)
            if peak <= 0:
                continue
            dd = (equity - peak) / peak
            worst = min(worst, dd)
        return worst * 100.0

    def run(
        self,
        *,
        ticker: str,
        strategy: str,
        params: dict[str, Any] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_cash: float = 100000.0,
        fee_bps: float | None = None,
        slippage_bps: float | None = None,
        t_plus_one: bool = True,
        market: str | None = None,
    ) -> dict[str, Any]:
        symbol = str(ticker or "").strip().upper()
        if not symbol:
            return {"success": False, "error": "ticker is required"}
        strategy_norm = str(strategy or "").strip().lower()
        if strategy_norm not in {"ma_cross", "macd", "macd_strategy", "rsi", "rsi_mean_reversion", "rsi_mr"}:
            return {"success": False, "error": "unsupported_strategy"}

        start = self._parse_date(start_date)
        end = self._parse_date(end_date)
        if ((start_date is not None and start is None) or (end_date is not None and end is None)
                or (start is not None and end is not None and start > end)):
            return {"success": False, "error": "invalid_date_range"}

        points, source = self._load_series(symbol, market=market, start_date=start_date, end_date=end_date)
        if len(points) < _MIN_PRICE_POINTS:
            return {
                "success": False,
                "error": "insufficient_price_data",
                "ticker": symbol,
                "source": source,
                "points": len(points),
            }

        closes = [point.close for point in points]
        try:
            signal_payload = build_strategy_signals(strategy, closes, params)
        except ValueError:
            return {"success": False, "error": "invalid_strategy_params"}
        signals = signal_payload.get("signals") or []
        if len(signals) != len(points):
            return {"success": False, "error": "signal_length_mismatch"}

        fee_value = self._finite_number(self.default_fee_bps if fee_bps is None else fee_bps)
        slippage_value = self._finite_number(self.default_slippage_bps if slippage_bps is None else slippage_bps)
        cash = self._finite_number(initial_cash)
        if fee_value is None or slippage_value is None or cash is None or cash <= 0:
            return {"success": False, "error": "invalid_numeric_input"}
        if not (0 <= fee_value < 10000 and 0 <= slippage_value < 10000):
            return {"success": False, "error": "invalid_numeric_input"}
        fee_rate = max(0.0, fee_value) / 10000.0
        slippage_rate = max(0.0, slippage_value) / 10000.0
        initial_cash_value = cash

        shares = 0.0
        buy_index = -10**9
        equity_curve: list[dict[str, Any]] = []
        trades: list[dict[str, Any]] = []
        wins = 0
        closed_trades = 0

        for idx, point in enumerate(points):
            signal_idx = idx - 1 if t_plus_one else idx
            target_value = self._finite_number(signals[signal_idx]) if signal_idx >= 0 else 0.0
            if target_value not in (0.0, 1.0):
                return {"success": False, "error": "invalid_strategy_signals"}
            target = int(target_value)
            price = float(point.close)

            can_sell = True
            if t_plus_one and shares > 0 and idx <= buy_index:
                can_sell = False

            if target == 1 and shares <= 0 and cash > 0:
                buy_price = price * (1 + slippage_rate)
                qty = cash / (buy_price * (1 + fee_rate))
                cost = qty * buy_price
                fee = cost * fee_rate
                if qty <= 0 or not all(math.isfinite(value) for value in (buy_price, qty, cost, fee)):
                    return {"success": False, "error": "invalid_backtest_calculation"}
                cash -= cost + fee
                shares = qty
                buy_index = idx
                trades.append(
                    {
                        "type": "buy",
                        "time": point.time,
                        "price": buy_price,
                        "shares": qty,
                        "fee": fee,
                    }
                )

            elif target == 0 and shares > 0 and can_sell:
                sell_price = price * (1 - slippage_rate)
                proceeds = shares * sell_price
                fee = proceeds * fee_rate
                realized = proceeds - fee
                if not all(math.isfinite(value) for value in (sell_price, proceeds, fee, realized)):
                    return {"success": False, "error": "invalid_backtest_calculation"}

                buy_trade = next((item for item in reversed(trades) if item.get("type") == "buy"), None)
                if isinstance(buy_trade, dict):
                    invested = float(buy_trade.get("price") or 0) * float(buy_trade.get("shares") or 0) + float(
                        buy_trade.get("fee") or 0
                    )
                    pnl = realized - invested
                    closed_trades += 1
                    if pnl > 0:
                        wins += 1
                else:
                    pnl = None

                cash += realized
                trades.append(
                    {
                        "type": "sell",
                        "time": point.time,
                        "price": sell_price,
                        "shares": shares,
                        "fee": fee,
                        "pnl": pnl,
                    }
                )
                shares = 0.0

            equity = cash + shares * price
            if not math.isfinite(equity):
                return {"success": False, "error": "invalid_backtest_calculation"}
            equity_curve.append({"time": point.time, "equity": equity, "price": price, "position": int(shares > 0)})

        final_equity = float(equity_curve[-1]["equity"])
        total_return = (final_equity / initial_cash_value - 1.0) * 100.0
        if not math.isfinite(total_return):
            return {"success": False, "error": "invalid_backtest_calculation"}
        max_dd = self._max_drawdown(equity_curve, initial_cash_value)
        win_rate = (wins / closed_trades * 100.0) if closed_trades > 0 else 0.0

        return {
            "success": True,
            "ticker": symbol,
            "strategy": signal_payload.get("name") or strategy,
            "strategy_params": signal_payload.get("params") or {},
            "source": source,
            "period": {
                "start": points[0].time,
                "end": points[-1].time,
                "bars": len(points),
            },
            "settings": {
                "initial_cash": initial_cash_value,
                "fee_bps": float(fee_rate * 10000),
                "slippage_bps": float(slippage_rate * 10000),
                "t_plus_one": bool(t_plus_one),
            },
            "metrics": {
                "final_equity": final_equity,
                "total_return_pct": total_return,
                "max_drawdown_pct": max_dd,
                "trade_count": closed_trades,
                "win_rate_pct": win_rate,
            },
            "trades": trades,
            "equity_curve": equity_curve,
        }


__all__ = ["BacktestEngine", "PricePoint"]

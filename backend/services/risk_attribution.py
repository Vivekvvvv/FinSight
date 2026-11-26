# -*- coding: utf-8 -*-
"""
组合风险归因分析

基于 OLS 回归分解：市场风险（系统性）、个股特质风险、行业风险贡献度。
数据不足时返回仅基于权重的简化结果。
"""
from __future__ import annotations

import logging
import math
from datetime import date
from typing import Any

import numpy as np

from backend.utils.quote import safe_float
from backend.tools._item import iter_dict_items

logger = logging.getLogger(__name__)

_MARKET_TICKER = "000300.SS"   # 沪深300作为市场基准


class _DatedReturns(list[float]):
    def __init__(self, values: list[float], periods: list[tuple[str, str] | None]) -> None:
        super().__init__(values)
        self.periods = periods


def _aligned_returns(stock: list[float], market: list[float]) -> tuple[np.ndarray, np.ndarray] | None:
    """按收益起止日期配对，避免缺失交易日造成数组错位。"""
    if isinstance(stock, _DatedReturns) or isinstance(market, _DatedReturns):
        if not isinstance(stock, _DatedReturns) or not isinstance(market, _DatedReturns):
            return None
        stock_by_period = {key: value for key, value in zip(stock.periods, stock) if key is not None}
        market_by_period = {key: value for key, value in zip(market.periods, market) if key is not None}
        common = sorted(stock_by_period.keys() & market_by_period.keys())
        if len(common) < 30:
            return None
        stock = [stock_by_period[key] for key in common]
        market = [market_by_period[key] for key in common]
    return np.array(stock, dtype=float), np.array(market, dtype=float)


def _market_value(position: dict[str, Any]) -> float:
    value = safe_float(position.get("market_value"))
    if value is not None and value > 0:
        return value
    # get_positions 只给 shares/avg_cost——risk-attribution 端点直接喂存储行，
    # 缺 market_value 恒 0 会让 total_val<=0 永远返回 no_data。按 shares*avg_cost
    # 兜底（与 portfolio_risk_lens 同一口径）。
    shares = safe_float(position.get("shares"))
    avg_cost = safe_float(position.get("avg_cost"))
    if shares is not None and shares > 0 and avg_cost is not None and avg_cost > 0:
        value = shares * avg_cost
        # 乘积可溢出 inf（两有限大数相乘）——按本函数"无效值归 0"惯例处理，
        # 不让单个坏行把 total_val 拖成 inf 致整表 no_data。
        return value if math.isfinite(value) else 0.0
    return 0.0


def _fetch_returns(ticker: str, period: str = "1y") -> list[float] | None:
    ticker = str(ticker or "").strip().upper()
    if not ticker or len(ticker) > 32:
        return None
    try:
        from backend.tools import get_stock_historical_data
        payload = get_stock_historical_data(ticker, period=period, interval="1d")
        if not isinstance(payload, dict):
            return None
        if any(value is not None and str(value).strip().upper() != ticker
               for value in (payload.get("ticker"), payload.get("symbol"))):
            return None
        if (payload.get("success") is False or payload.get("error")
                or str(payload.get("status") or "").strip().lower() in {"error", "failed", "unavailable"}):
            return None
        kline: list = payload.get("kline_data") or []
        closes = []
        dates = []
        for point in kline:
            valid = (isinstance(point, dict) and not point.get("error") and point.get("success") is not False
                     and str(point.get("status") or "").strip().lower() not in {"error", "failed", "unavailable"})
            valid = valid and not any(value is not None and str(value).strip().upper() != ticker
                                      for value in (point.get("ticker"), point.get("symbol")))
            close = safe_float(point.get("close")) if valid else None
            closes.append(close if close is not None and close > 0 else None)
            raw_date = point.get("time") if isinstance(point, dict) else None
            try:
                dates.append(date.fromisoformat(raw_date.strip()[:10]).isoformat() if isinstance(raw_date, str) else None)
            except ValueError:
                dates.append(None)
        if len(closes) < 30:
            return None
        # 导出收益率也要过有限护栏：close 只保证有限且 >0，c0 为极小有限值
        # （如 1e-320）时 c1/c0 比值溢出 inf——带 inf 的 returns 进 np.std/cov
        # 产 nan，污染 beta/sigma/总量指标直出 API（json.dumps 吐 NaN 字面量）。
        returns, periods = [], []
        for i in range(1, len(closes)):
            if closes[i] is None or closes[i - 1] is None:
                continue
            value = (closes[i] - closes[i - 1]) / closes[i - 1]
            if math.isfinite(value):
                returns.append(value)
                periods.append((dates[i - 1], dates[i]) if dates[i - 1] and dates[i]
                               and dates[i - 1] < dates[i] else None)
        if len(returns) < 30:
            return None
        return _DatedReturns(returns, periods)
    except Exception as e:
        logger.debug("_fetch_returns failed: %s", type(e).__name__)
        return None


def _ols_beta(r_stock: np.ndarray, r_market: np.ndarray) -> tuple[float, float, bool]:
    """返回 Beta、特质波动率和回归是否成功。"""
    n = min(len(r_stock), len(r_market))
    rs, rm = r_stock[-n:], r_market[-n:]
    var_m = float(np.var(rm, ddof=1))
    # var_m 也会溢出 inf（收益率量级极端但有限，平方超 float64 上限）：
    # inf<1e-12 为 False 会漏进 np.cov → inf/inf → beta=nan。
    if not math.isfinite(var_m) or var_m < 1e-12:
        idio_fallback = float(np.std(rs, ddof=1))
        return 1.0, idio_fallback if math.isfinite(idio_fallback) else 0.0, False
    beta = float(np.cov(rs, rm, ddof=1)[0, 1] / var_m)
    residuals = rs - beta * rm
    idio_vol = float(np.std(residuals, ddof=1))
    if not (math.isfinite(beta) and math.isfinite(idio_vol)):
        return 1.0, 0.0, False
    return beta, idio_vol, True


def calculate_risk_attribution(
    positions: list[dict[str, Any]],
    market_ticker: str = _MARKET_TICKER,
    period: str = "1y",
) -> dict[str, Any]:
    """
    组合风险归因

    Returns:
        {
          total_portfolio_vol, market_risk_pct, idiosyncratic_risk_pct,
          positions: [...{ticker, weight, beta, market_risk_contrib, idio_risk_contrib}],
          sector_attribution: [...{sector, weight, risk_contribution}],
          method: "ols" | "simplified"
        }
    """
    positions = [position for position in iter_dict_items(positions)
                 if isinstance(position.get("ticker"), str) and position["ticker"].strip()
                 and not position.get("error") and position.get("success") is not False
                 and str(position.get("status") or "").strip().lower() not in {"error", "failed", "unavailable"}]
    if not positions:
        return _empty_result()

    # 先缩放再求和，避免多条有限大额市值求和溢出而丢掉整个组合。
    value_scale = max(_market_value(p) for p in positions)
    if value_scale <= 0:
        return _empty_result()
    total_val = sum(_market_value(p) / value_scale for p in positions)
    if not math.isfinite(total_val) or total_val <= 0:
        return _empty_result()

    # 拉取市场基准
    market_rets = _fetch_returns(market_ticker, period)
    sigma_market = float(np.std(market_rets, ddof=1)) if market_rets else 0.0
    # 收益率量级极端但有限时 np.std 平方溢出 inf——sigma=inf 经
    # weight*beta*sigma 链全量污染 market_risk_contrib/total_portfolio_vol，
    # 且 inf>0 会让 method 误标 "ols"；归 0 落 simplified。
    if not math.isfinite(sigma_market):
        sigma_market = 0.0

    pos_details: list[dict] = []
    sector_map: dict[str, float] = {}
    # 个股行情拉取失败或样本不足时 beta 会退回默认 1.0——这和"实测 beta 恰好
    # 等于 1.0"在返回体里完全同形，读起来像是一份完整的 OLS 归因。记下没估
    # 出来的标的，在返回体上显式标注降级（项目规则 2）。
    beta_unavailable: list[str] = []

    for p in positions:
        ticker = str(p.get("ticker") or "").strip().upper()
        mv = _market_value(p)
        weight = (mv / value_scale) / total_val if total_val > 0 else 0.0
        sector = str(p.get("sector") or "其他").strip() or "其他"

        sector_map[sector] = sector_map.get(sector, 0.0) + weight

        # 计算 beta
        beta = 1.0
        idio_vol = 0.0
        beta_estimated = False
        if market_rets and sigma_market > 0 and ticker and weight > 0:
            stock_rets = _fetch_returns(ticker, period)
            if stock_rets and len(stock_rets) >= 30:
                aligned = _aligned_returns(stock_rets, market_rets)
                if aligned is not None:
                    beta, idio_vol, beta_estimated = _ols_beta(*aligned)
        if not beta_estimated and weight > 0:
            beta_unavailable.append(ticker or "?")

        market_risk_contrib = weight * abs(beta) * sigma_market * np.sqrt(252)
        idio_risk_contrib = weight * idio_vol * np.sqrt(252)

        pos_details.append({
            "ticker": ticker,
            "weight": round(weight, 4),
            "beta": round(beta, 3),
            "beta_estimated": beta_estimated,
            "market_risk_contrib": round(float(market_risk_contrib), 4),
            "idio_risk_contrib": round(float(idio_risk_contrib), 4),
        })

    # 组合总指标
    total_market = sum(p["market_risk_contrib"] for p in pos_details)
    total_idio = sum(p["idio_risk_contrib"] for p in pos_details)
    total_vol = total_market + total_idio

    # total_vol==0 说明基准与个股行情一个都没估出来：此前的 50.0/50.0 是从
    # 缺失数据里补出来的"市场/特质风险对半"，读起来像一份实测结论（项目
    # 规则 2）。宁可为 None，也不给一个不存在的观测值。
    risk_metrics_available = total_vol > 0
    if risk_metrics_available:
        market_pct: float | None = round(total_market / total_vol * 100, 1)
        idio_pct: float | None = round(100 - market_pct, 1)
    else:
        market_pct = None
        idio_pct = None

    # 行业归因
    sector_attr = []
    for sec, w in sorted(sector_map.items(), key=lambda x: -x[1]):
        # 行业风险贡献 ≈ 行业权重 × 行业成员平均市场+特质风险。
        # pos_details 与 positions 同序等长，按 enumerate 下标对齐反查 sector——
        # 旧代码 pos_details.index(p) 按值相等匹配，两条完全相同的明细 dict
        # （同 ticker+同权重+同 beta，如重复导入行）恒命中第一条的下标，
        # 第二条的风险被错记到第一条的 sector。
        sec_risk = sum(
            p["market_risk_contrib"] + p["idio_risk_contrib"]
            for idx, p in enumerate(pos_details)
            if (str(positions[idx].get("sector") or "其他").strip() or "其他") == sec
        )
        sector_attr.append({
            "sector": sec,
            "weight": round(w, 4),
            "risk_contribution": round(float(sec_risk), 4),
        })

    method = "ols" if any(p["beta_estimated"] for p in pos_details) else "simplified"
    if not risk_metrics_available:
        fallback_reason: str | None = "risk_metrics_unavailable"
        note = "行情数据不足，无法估算市场/特质风险占比"
    else:
        fallback_reason = "beta_unavailable" if beta_unavailable else None
        note = "风险贡献为年化估算，OLS回归基于近1年日收益率" if method == "ols" else "数据不足，使用简化模型"
    return {
        "total_portfolio_vol": round(float(total_vol), 4),
        "market_risk_pct": market_pct,
        "idiosyncratic_risk_pct": idio_pct,
        "positions": pos_details,
        "sector_attribution": sector_attr,
        "method": method,
        "note": note,
        "fallback_reason": fallback_reason,
        "beta_unavailable_tickers": beta_unavailable,
    }


def _empty_result() -> dict[str, Any]:
    return {
        "total_portfolio_vol": 0.0,
        "market_risk_pct": None,
        "idiosyncratic_risk_pct": None,
        "positions": [],
        "sector_attribution": [],
        "method": "no_data",
        "note": "持仓数据不足",
    }

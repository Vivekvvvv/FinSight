"""
马科维茨均值方差组合优化
用numpy计算有效前沿，返回最大夏普比率组合和最小波动率组合
"""
from __future__ import annotations

import logging
import math
from datetime import date, datetime
from typing import Any

import numpy as np
from backend.utils.quote import safe_float

logger = logging.getLogger(__name__)

_TRADING_DAYS = 252


def daily_return_periods(kline: list[Any], ticker: str) -> dict[tuple[date, date], float]:
    closes: dict[date, float | None] = {}
    for point in kline:
        if not isinstance(point, dict) or not isinstance(point.get("time"), str):
            continue
        try:
            day = datetime.fromisoformat(point["time"].strip()).date()
        except ValueError:
            continue

        if (point.get("error") or point.get("success") is False
                or str(point.get("status") or "").strip().lower() in {"error", "failed", "unavailable"}
                or any(value is not None and str(value).strip().upper() != ticker
                       for value in (point.get("ticker"), point.get("symbol")))):
            closes.setdefault(day, None)
            continue
        close = safe_float(point.get("close"))
        if close is not None and close > 0:
            closes[day] = close
        else:
            closes.setdefault(day, None)

    observations = sorted(closes.items())
    periods = {}
    for (start, previous), (end, close) in zip(observations, observations[1:]):
        if previous is None or close is None:
            continue
        value = (close - previous) / previous
        if math.isfinite(value):
            periods[start, end] = value
    return periods


def _sharpe_ratio(expected_return: float, volatility: float, risk_free_rate: float) -> float:
    ratio = (expected_return - risk_free_rate) / volatility if volatility > 0 else 0.0
    if not math.isfinite(ratio):
        raise ValueError("夏普比率计算溢出")
    return ratio


def _correlation_matrix(arr: np.ndarray) -> list[list[float]]:
    """相关系数矩阵，零方差行（停牌/恒定价）的 NaN 按 0 占位、对角线补 1。"""
    corr = np.nan_to_num(np.corrcoef(arr), nan=0.0, posinf=0.0, neginf=0.0)
    np.fill_diagonal(corr, 1.0)
    return corr.round(3).tolist()


def optimize_portfolio(
    returns_matrix: list[list[float]],
    tickers: list[str],
    risk_free_rate: float = 0.02,
    n_simulations: int = 3000,
) -> dict[str, Any]:
    """
    马科维茨均值方差优化

    Args:
        returns_matrix: shape (n_tickers, n_days) 的日收益率矩阵
        tickers: 股票代码列表
        risk_free_rate: 无风险利率（年化，默认2%）
        n_simulations: 蒙特卡洛模拟次数

    Returns:
        efficient_frontier, max_sharpe_portfolio, min_vol_portfolio
    """
    if isinstance(n_simulations, bool) or not isinstance(n_simulations, int) or n_simulations <= 0:
        raise ValueError("模拟次数必须为正整数")
    if any(not isinstance(ticker, str) or not ticker.strip() for ticker in tickers):
        raise ValueError("股票代码必须为非空字符串")
    tickers = [ticker.strip().upper() for ticker in tickers]
    if len(set(tickers)) != len(tickers):
        raise ValueError("股票代码不能重复")
    for row in returns_matrix:
        if isinstance(row, (list, tuple, np.ndarray)) and any(isinstance(value, (bool, np.bool_)) for value in row):
            raise ValueError("收益率不能为布尔值")
    arr = np.array(returns_matrix, dtype=float)  # (n, T)
    risk_free_rate = safe_float(risk_free_rate)
    if risk_free_rate is None:
        raise ValueError("无风险利率必须是有限数值")
    n = len(tickers)

    if arr.ndim != 2 or n < 2 or arr.shape[0] != n:
        raise ValueError("收益率矩阵必须包含至少两只股票且与代码数量一致")

    if arr.shape[0] != n or arr.shape[1] < 20:
        raise ValueError(f"数据不足：需要至少20天历史数据，当前 {arr.shape[1]} 天")
    # 非有限输入（inf/nan 收益率）会让 np.cov/mean 产 nan——前沿点/最大
    # 夏普/相关系数全吐 NaN 进响应 JSON（前端 JSON.parse 崩）。入口拒收
    # 比产出畸形结果安全（路由侧已过滤，此处兜任何调用方）。
    if not np.isfinite(arr).all():
        raise ValueError("收益率矩阵含非有限值")

    mean_returns = arr.mean(axis=1) * _TRADING_DAYS           # 年化期望收益
    cov_matrix   = np.cov(arr) * _TRADING_DAYS                # 年化协方差矩阵
    if not np.isfinite(mean_returns * 100).all() or not np.isfinite(cov_matrix).all():
        raise ValueError("收益率或协方差计算溢出")

    # 蒙特卡洛模拟
    frontier: list[dict[str, Any]] = []
    for _ in range(n_simulations):
        w = np.random.dirichlet(np.ones(n))
        ret = float(w @ mean_returns)
        # 近完美负相关/共线输入让 np.cov 产浮点非半正定矩阵：真实协方差
        # 二次型 ≥0，w@cov@w 可落 ~-1e-18 → sqrt 出 nan → volatility 字段
        # 透传响应 JSON 成裸 NaN 字面量 → 前端 JSON.parse 崩（同入口处
        # np.isfinite 与 correlation NaN 修复类）。负数纯浮点噪声，钳 0。
        vol = float(np.sqrt(max(w @ cov_matrix @ w, 0.0)))
        sharpe = _sharpe_ratio(ret, vol, risk_free_rate)
        frontier.append({"weights": w.tolist(), "return": ret, "volatility": vol, "sharpe": sharpe})

    # 最大夏普组合
    max_sharpe = max(frontier, key=lambda x: x["sharpe"])
    # 最小波动率组合
    min_vol = min(frontier, key=lambda x: x["volatility"])

    # 等权基准
    eq_w = np.ones(n) / n
    eq_ret = float(eq_w @ mean_returns)
    eq_vol = float(np.sqrt(max(eq_w @ cov_matrix @ eq_w, 0.0)))

    def _fmt_portfolio(p: dict[str, Any], label: str) -> dict[str, Any]:
        return {
            "label": label,
            "weights": {t: round(w, 4) for t, w in zip(tickers, p["weights"])},
            "expected_annual_return": round(p["return"] * 100, 2),
            "annual_volatility": round(p["volatility"] * 100, 2),
            "sharpe_ratio": round(p["sharpe"], 3),
        }

    # 压缩有效前沿点（取300个代表点）
    frontier_pts = sorted(frontier, key=lambda x: x["volatility"])
    step = max(1, (len(frontier_pts) + 299) // 300)
    compact = frontier_pts[::step]

    return {
        "tickers": tickers,
        "efficient_frontier": [
            {"return": round(p["return"] * 100, 2), "volatility": round(p["volatility"] * 100, 2), "sharpe": round(p["sharpe"], 2)}
            for p in compact
        ],
        "max_sharpe_portfolio": _fmt_portfolio(max_sharpe, "最大夏普"),
        "min_vol_portfolio":    _fmt_portfolio(min_vol,    "最小波动"),
        "equal_weight_baseline": {
            "label": "等权基准",
            "expected_annual_return": round(eq_ret * 100, 2),
            "annual_volatility": round(eq_vol * 100, 2),
            "sharpe_ratio": round(_sharpe_ratio(eq_ret, eq_vol, risk_free_rate), 3),
        },
        "correlation_matrix": {
            "tickers": tickers,
            # 零方差行（停牌股恒定价 → 全 0 收益）让 corrcoef 产生 NaN，
            # 透传到响应 JSON 成为裸 NaN 字面量，前端 JSON.parse 直接抛错。
            # 无定义的相关性按 0 占位，自相关对角线补回 1。
            "data": _correlation_matrix(arr),
        },
    }

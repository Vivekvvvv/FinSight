"""
Minimal alert scheduling skeleton for price_change rule.

This keeps the logic small and testable:
- Pull subscriptions from SubscriptionService.
- For entries that opt into price_change and have a price_threshold, fetch a price snapshot.
- When absolute change_percent meets/exceeds the threshold, trigger EmailService.send_stock_alert
  and record last_alert_at.

This module is intentionally framework-light so it can later be wired to
APScheduler/Celery/async cron as needed.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple
import time
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from datetime import datetime, timedelta, timezone

from backend.agents.risk_agent import RiskAgent, RiskLevel
from backend.services.subscription_service import SubscriptionService
from backend.services.email_service import EmailService
from backend.tools._item import iter_dict_items
from backend.utils.quote import safe_float

from backend.services.alert_providers import (
    PriceSnapshot,
    _CACHE_TTL,
    _PRICE_CACHE,
    _fetch_with_stooq,
    _fetch_with_yahoo_chart,
    _fetch_with_yahoo_quote,
    _fetch_with_yfinance,
    _first_positive_finite,
    _get_cached_snapshot,
    _parse_pub_datetime,
    _positive_finite_float,
    _set_cache_snapshot,
    fetch_news_articles,
    fetch_price_snapshot,
)

logger = logging.getLogger(__name__)

_DELIVERY_ERROR_TYPES = {"transient", "permanent", "unknown"}
_TICKER_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.^=-")


def _normalize_delivery_error_type(value: object) -> str:
    normalized = str(value or "unknown").strip().lower()
    return normalized if normalized in _DELIVERY_ERROR_TYPES else "unknown"


def _subscription_ticker(subscription: object) -> Optional[str]:
    if not isinstance(subscription, dict):
        return None
    raw = subscription.get("ticker")
    if not isinstance(raw, str):
        return None
    ticker = raw.strip().upper()
    if not ticker or len(ticker) > 20:
        return None
    if ticker[0] not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789^":
        return None
    return ticker if all(char in _TICKER_CHARS for char in ticker) else None


def _positive_env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


class PriceChangeScheduler:
    """
    Execute price alerts once.
    Supports:
    - price_change_pct: abs(change_percent) threshold with cooldown.
    - price_target: one-shot absolute price target trigger.
    """

    def __init__(
        self,
        subscription_service: SubscriptionService,
        email_service: EmailService,
        price_fetcher: Callable[[str], Optional[PriceSnapshot]],
    ) -> None:
        self.subscription_service = subscription_service
        self.email_service = email_service
        self.price_fetcher = price_fetcher
        # 本轮报价获取失败的订阅计数。run_once 的返回值只有"已发出的告警"，
        # 拿不到这个信息："这一轮没有告警"因此同时意味着"没有订阅突破阈值"
        # 和"所有报价源都挂了"——静默无痕，事后无法区分（项目规则 2、
        # finsight-silent-success-forbidden）。计数留在实例上，调用方可读。
        self.last_price_unavailable = 0

    @staticmethod
    def _parse_dt(value: Optional[str]) -> Optional[datetime]:
        if not value:
            return None
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except Exception:
            return None

    def _is_cooling_down(self, sub: dict) -> bool:
        cooldown_minutes = _positive_env_int("PRICE_ALERT_COOLDOWN_MINUTES", 60)
        last_alert_at = self._parse_dt(sub.get("last_alert_at"))
        if last_alert_at is None:
            return False
        return (datetime.now(last_alert_at.tzinfo) - last_alert_at) < timedelta(minutes=cooldown_minutes)

    def run_once(self) -> List[Dict]:
        sent: List[Dict] = []
        subscriptions = self.subscription_service.get_subscriptions(allow_all=True)
        checked = 0
        # 报价拿不到 ≠ 阈值没突破。后者无需告警，前者是数据源故障却同样以
        # "本轮无告警"收场；计数让这一轮的返回值之外仍有痕迹可查。
        price_unavailable = 0

        for sub in subscriptions:
            ticker = _subscription_ticker(sub)
            if ticker is None:
                continue
            if ticker != sub.get("ticker"):
                sub = {**sub, "ticker": ticker}
            if sub.get("disabled"):
                continue
            alert_types = sub.get("alert_types") or []
            if "price_change" not in alert_types:
                continue
            checked += 1

            alert_mode = str(sub.get("alert_mode") or "price_change_pct").strip().lower()
            try:
                snapshot = self.price_fetcher(sub["ticker"])
            except Exception as exc:
                logger.warning('Price fetch failed')
                price_unavailable += 1
                continue
            if snapshot is None or str(getattr(snapshot, "ticker", "") or "").strip().upper() != ticker:
                price_unavailable += 1
                continue
            # bool 是 int 子类：True 会被 float() 收成 1.0 通过有限性/正数检查，
            # 在 price_target 模式里等于把价格当成 $1 比较——provider 返回布尔
            # 属于脏数据，按本条订阅跳过处理（同 TypeError/非有限值路径）。
            if isinstance(snapshot.price, bool):
                price_unavailable += 1
                continue
            try:
                snapshot_price = float(snapshot.price)
            except (TypeError, ValueError, OverflowError):
                price_unavailable += 1
                continue
            if not math.isfinite(snapshot_price) or snapshot_price <= 0:
                price_unavailable += 1
                continue
            snapshot.price = snapshot_price

            threshold_payload: Optional[float] = None
            price_target_payload: Optional[float] = None
            direction_payload: Optional[str] = None

            if alert_mode == "price_target":
                if bool(sub.get("price_target_fired")):
                    continue
                price_target = sub.get("price_target")
                # 存量/手工订阅行可能带 bool（schemas 只挡新写入）：True→1.0 会让
                # direction=above 的目标价几乎必然触发并永久置 fired。
                if price_target is None or isinstance(price_target, bool) or snapshot.price is None:
                    continue
                try:
                    price_target_payload = float(price_target)
                except Exception:
                    continue
                if not math.isfinite(price_target_payload) or price_target_payload <= 0:
                    continue
                direction_payload = str(sub.get("direction") or "").strip().lower()
                if direction_payload not in {"above", "below"}:
                    continue
                if direction_payload == "below":
                    triggered = snapshot.price <= price_target_payload
                else:
                    triggered = snapshot.price >= price_target_payload
                if not triggered:
                    continue
                snapshot.change_percent = safe_float(snapshot.change_percent)
                message = (
                    f"{sub['ticker']} reached target price {price_target_payload:.2f} "
                    f"({direction_payload}), current={snapshot.price:.2f}."
                )
            else:
                threshold = sub.get("price_threshold")
                # 同上：存量 bool 阈值 True→1.0 会把告警灵敏度改成 1%。
                if threshold is None or isinstance(threshold, bool):
                    continue
                try:
                    threshold_payload = float(threshold)
                except Exception:
                    continue
                if not math.isfinite(threshold_payload) or threshold_payload <= 0:
                    continue
                if self._is_cooling_down(sub):
                    continue
                if snapshot.change_percent is None or isinstance(snapshot.change_percent, bool):
                    continue
                try:
                    change_percent = float(snapshot.change_percent)
                except (TypeError, ValueError, OverflowError):
                    continue
                if not math.isfinite(change_percent):
                    continue
                snapshot.change_percent = change_percent
                if abs(snapshot.change_percent) < threshold_payload:
                    continue
                message = (
                    f"{sub['ticker']} price moved {snapshot.change_percent:+.2f}% "
                    f"(threshold {threshold_payload:.2f}%)."
                )

            if not self.subscription_service.is_valid_email(sub.get("email", "")):
                self.subscription_service.record_alert_attempt(
                    sub["email"],
                    sub["ticker"],
                    success=False,
                    error="invalid_email",
                    disable=True,
                    expected_updated_at=sub.get("updated_at"),
                )
                continue

            try:
                result = self.email_service.send_stock_alert(
                    to_email=sub["email"],
                    ticker=sub["ticker"],
                    alert_type="price_target" if alert_mode == "price_target" else "price_change",
                    message=message,
                    current_price=snapshot.price,
                    change_percent=snapshot.change_percent,
                )
            except Exception as exc:
                logger.warning('Email send raised')
                self.subscription_service.record_alert_attempt(
                    sub["email"],
                    sub["ticker"],
                    success=False,
                    error="send_failed",
                    expected_updated_at=sub.get("updated_at"),
                )
                continue
            if isinstance(result, tuple):
                success, error_type, error_msg = result
            else:
                success, error_type, error_msg = result, "unknown", None
            error_type = _normalize_delivery_error_type(error_type)

            if not success:
                logger.warning("Email send failed")
                self.subscription_service.record_alert_attempt(
                    sub["email"],
                    sub["ticker"],
                    success=False,
                    error=error_msg or "send_failed",
                    is_transient_error=(error_type == "transient"),
                    expected_updated_at=sub.get("updated_at"),
                )
                continue

            self.subscription_service.record_alert_attempt(
                sub["email"], sub["ticker"], success=True, expected_updated_at=sub.get("updated_at"),
            )
            if alert_mode == "price_target":
                self.subscription_service.set_price_target_fired(
                    sub["email"], sub["ticker"], expected_updated_at=sub.get("updated_at"),
                )

            severity = "medium"
            if alert_mode != "price_target" and threshold_payload is not None and snapshot.change_percent is not None:
                severity = "high" if abs(snapshot.change_percent) >= threshold_payload * 2 else "medium"

            self.subscription_service.record_alert_event(
                sub["email"],
                sub["ticker"],
                "price_target" if alert_mode == "price_target" else "price_change",
                expected_created_at=sub.get("created_at"),
                severity=severity,
                title=(
                    f"{sub['ticker']} 到价触发 {snapshot.price:.2f}"
                    if alert_mode == "price_target"
                    else f"{sub['ticker']} 价格异动 {snapshot.change_percent:+.2f}%"
                ),
                message=message,
                metadata={
                    "alert_mode": alert_mode,
                    "threshold": threshold_payload,
                    "price_target": price_target_payload,
                    "direction": direction_payload,
                    "change_percent": snapshot.change_percent,
                    "current_price": snapshot.price,
                },
            )

            sent.append(
                {
                    "email": sub["email"],
                    "ticker": sub["ticker"],
                    "alert_mode": alert_mode,
                    "change_percent": snapshot.change_percent,
                    "threshold": threshold_payload,
                    "price_target": price_target_payload,
                    "message": message,
                }
            )

        self.last_price_unavailable = price_unavailable
        if price_unavailable:
            # 有订阅因为拿不到报价被跳过：这一轮"无告警"不是干净的"无告警"。
            logger.warning('Price alert cycle skipped subscriptions with no quote')
        logger.info("price_change run completed")
        return sent


class NewsAlertScheduler:
    """
    News alert: fetch recent articles and notify when related to subscribed ticker.
    """

    def __init__(
        self,
        subscription_service: SubscriptionService,
        email_service: EmailService,
        news_fetcher: Callable[[str], List[Dict]],
    ) -> None:
        self.subscription_service = subscription_service
        self.email_service = email_service
        self.news_fetcher = news_fetcher

    def run_once(self) -> List[Dict]:
        sent: List[Dict] = []
        subs = self.subscription_service.get_subscriptions(allow_all=True)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        lookback = now - timedelta(hours=24)
        checked = 0

        for sub in subs:
            ticker = _subscription_ticker(sub)
            if ticker is None:
                continue
            if ticker != sub.get("ticker"):
                sub = {**sub, "ticker": ticker}
            if sub.get("disabled"):
                continue
            alert_types = sub.get("alert_types") or []
            if "news" not in alert_types:
                continue
            checked += 1

            last_news_at = sub.get("last_news_at")
            try:
                last_dt = datetime.fromisoformat(str(last_news_at)) if last_news_at else None
            except (TypeError, ValueError):
                last_dt = None
            # 统一 naive-UTC 基准（审计 C3）：与 lookback / 文章 published_at 同基准比较
            if last_dt is not None and last_dt.tzinfo is not None:
                try:
                    last_dt = last_dt.astimezone(timezone.utc).replace(tzinfo=None)
                except (ValueError, OverflowError):
                    logger.warning("News subscription skipped: invalid UTC watermark")
                    continue

            try:
                articles = self.news_fetcher(sub["ticker"])
            except Exception as exc:
                logger.warning('News fetch failed')
                continue
            if not articles:
                continue

            fetched_at = datetime.now(timezone.utc).replace(tzinfo=None)
            # 相关性：优先 related_tickers 命中，其次标题出现 ticker 型 token
            related: List[Dict] = []
            for art in iter_dict_items(articles):
                pub_dt = art.get("published_at")
                if isinstance(pub_dt, str):
                    try:
                        pub_dt = datetime.fromisoformat(pub_dt)
                    except Exception:
                        pub_dt = None
                if not isinstance(pub_dt, datetime):
                    continue
                # 带时区的 aware 值归一到 naive-UTC，避免与 naive 的 lookback 比较抛 TypeError
                if pub_dt.tzinfo is not None:
                    try:
                        pub_dt = pub_dt.astimezone(timezone.utc).replace(tzinfo=None)
                    except (ValueError, OverflowError):
                        continue
                if pub_dt < lookback or pub_dt > fetched_at:
                    continue
                if last_dt and pub_dt <= last_dt:
                    continue

                raw_related = art.get("related_tickers") or []
                rel = {
                    str(value).strip().upper()
                    for value in raw_related
                    if isinstance(value, str) and value.strip()
                } if isinstance(raw_related, (list, tuple, set)) else set()
                title = str(art.get("title") or "")[:512]
                ticker_upper = sub["ticker"].upper()
                # 标题命中必须是「ticker 型 token」：原文大写 + 边界（前无字母数字/点，
                # 后无字母数字）。裸子串会让 T/ON/SO/ALL 这类英文单词代码撞上几乎
                # 每篇标题（"T" ⊂ "MARKETS"，"ON" ⊂ "HORIZON"），订阅者收到无关
                # 提醒邮件。单字母代码（A/I 与冠词同形）跳过标题匹配，仅靠
                # related_tickers 精确命中；尾随 "." 不算边界（句尾标点）。
                title_hit = len(ticker_upper) >= 2 and re.search(
                    rf"(?<![A-Za-z0-9.]){re.escape(ticker_upper)}(?![A-Za-z0-9])",
                    title,
                ) is not None
                if ticker_upper in rel or (not rel and title_hit):
                    related.append({
                        "title": title,
                        "source": str(art.get("source") or "")[:128],
                        "url": str(art.get("url") or "")[:2048],
                        "published_at": pub_dt,
                    })

            if not related:
                continue

            # 先发送较早的新闻，避免去重时间越过未发送的稿件。
            related.sort(key=lambda article: article["published_at"])
            batch_end = related[min(2, len(related) - 1)]["published_at"]
            # 同一发布时间的稿件必须随同一批次发送。
            related = [article for article in related if article["published_at"] <= batch_end]
            related.sort(key=lambda article: article["published_at"], reverse=True)
            lines = []
            for art in related:
                ts = art["published_at"].strftime("%Y-%m-%d %H:%M UTC")
                lines.append(f"[{ts}] {art.get('title','')} ({art.get('source','')}) {art.get('url','')}")
            message = "\n".join(lines)

            # 与 PriceChangeScheduler/RiskAlertScheduler 同款守卫：坏邮箱订阅
            # 只含 news 时另两个调度器的 alert_types 过滤根本看不到它，这里不
            # 校验就会每轮重复 SMTP 永久失败、永不 disable 自愈。
            if not self.subscription_service.is_valid_email(sub.get("email", "")):
                self.subscription_service.record_alert_attempt(
                    sub["email"],
                    sub["ticker"],
                    success=False,
                    error="invalid_email",
                    disable=True,
                    expected_updated_at=sub.get("updated_at"),
                )
                continue

            try:
                result = self.email_service.send_stock_alert(
                    to_email=sub["email"],
                    ticker=sub["ticker"],
                    alert_type="news",
                    message=message,
                    current_price=None,
                    change_percent=None,
                )
            except Exception as exc:
                logger.warning('News email send raised')
                self.subscription_service.record_alert_attempt(
                    sub["email"],
                    sub["ticker"],
                    success=False,
                    error="send_failed",
                    expected_updated_at=sub.get("updated_at"),
                )
                continue
            
            if isinstance(result, tuple):
                success, error_type, error_msg = result
            else:
                success, error_type, error_msg = result, 'unknown', None
            error_type = _normalize_delivery_error_type(error_type)

            # Only update last_news_at if email was actually sent
            if not success:
                logger.warning("News email send failed")
                self.subscription_service.record_alert_attempt(
                    sub["email"],
                    sub["ticker"],
                    success=False,
                    error=error_msg or "send_failed",
                    is_transient_error=(error_type == 'transient'),
                    expected_updated_at=sub.get("updated_at"),
                )
                continue
            self.subscription_service.record_alert_attempt(
                sub["email"], sub["ticker"], success=True, update_price_cooldown=False,
                expected_updated_at=sub.get("updated_at"),
            )
            self.subscription_service.update_last_news(
                sub["email"], sub["ticker"], published_at=related[0]["published_at"],
                expected_updated_at=sub.get("updated_at"),
            )
            self.subscription_service.record_alert_event(
                sub["email"],
                sub["ticker"],
                "news",
                expected_created_at=sub.get("created_at"),
                severity="high" if len(related) >= 2 else "medium",
                title=f"{sub['ticker']} 相关新闻触发 ({len(related)} 条)",
                message=message,
                metadata={
                    "article_count": len(related),
                    "latest_article": related[0].get("title") if related else "",
                },
            )

            sent.append(
                {
                    "email": sub["email"],
                    "ticker": sub["ticker"],
                    "articles": lines,
                }
            )

        logger.info("news run completed")
        return sent


class RiskAlertScheduler:
    """Execute risk alerts once with dependency injection."""

    _RISK_LEVEL_ORDER: dict[RiskLevel, int] = {
        RiskLevel.LOW: 1,
        RiskLevel.MEDIUM: 2,
        RiskLevel.HIGH: 3,
        RiskLevel.CRITICAL: 4,
    }

    def __init__(
        self,
        subscription_service: SubscriptionService,
        email_service: EmailService,
        price_fetcher: Callable[[str], Optional[PriceSnapshot]],
    ) -> None:
        self.subscription_service = subscription_service
        self.email_service = email_service
        self.price_fetcher = price_fetcher
        # 与价格异动调度器同口径：报价拿不到 ≠ 阈值没触发。本轮因取数失败
        # 被跳过的订阅数留在实例上，否则"本轮没有风险告警"同时意味着
        # "风险都低于阈值"和"报价全挂了"（项目规则 2）。
        self.last_price_unavailable = 0

    @staticmethod
    def _parse_dt(value: Optional[str]) -> Optional[datetime]:
        if not value:
            return None
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except Exception:
            return None

    @classmethod
    def _normalize_threshold(cls, value: Optional[str]) -> RiskLevel:
        raw = str(value or "high").strip().lower()
        try:
            return RiskLevel(raw)
        except Exception:
            return RiskLevel.HIGH

    @classmethod
    def _meets_threshold(cls, actual: RiskLevel, threshold: RiskLevel) -> bool:
        return cls._RISK_LEVEL_ORDER[actual] >= cls._RISK_LEVEL_ORDER[threshold]

    def _is_cooling_down(self, sub: dict) -> bool:
        cooldown_minutes = _positive_env_int("RISK_ALERT_COOLDOWN_MINUTES", 180)
        last_risk_at = self._parse_dt(sub.get("last_risk_at"))
        if last_risk_at is None:
            return False
        return (datetime.now(last_risk_at.tzinfo) - last_risk_at) < timedelta(minutes=cooldown_minutes)

    def run_once(self) -> List[Dict]:
        sent: List[Dict] = []
        subscriptions = self.subscription_service.get_subscriptions(allow_all=True)
        checked = 0
        # 报价拿不到 ≠ 风险低于阈值：后者无需告警，前者是数据源故障却同样以
        # "本轮无告警"收场。计数让这一轮的返回值之外仍有痕迹可查。
        price_unavailable = 0

        for sub in subscriptions:
            ticker = _subscription_ticker(sub)
            if ticker is None:
                continue
            if ticker != sub.get("ticker"):
                sub = {**sub, "ticker": ticker}
            if sub.get("disabled"):
                continue

            alert_types = sub.get("alert_types") or []
            if "risk" not in alert_types:
                continue
            checked += 1

            if self._is_cooling_down(sub):
                continue

            try:
                snapshot = self.price_fetcher(sub["ticker"])
            except Exception as exc:
                logger.warning('Risk price fetch failed')
                price_unavailable += 1
                continue
            if snapshot is None or str(getattr(snapshot, "ticker", "") or "").strip().upper() != ticker:
                price_unavailable += 1
                continue

            price = safe_float(snapshot.price)
            change_percent = safe_float(snapshot.change_percent)
            if price is None or price <= 0 or change_percent is None:
                price_unavailable += 1
                continue
            snapshot.price = price
            snapshot.change_percent = change_percent

            assessment = RiskAgent.evaluate_ticker_risk_lightweight(
                str(sub["ticker"]).strip().upper(),
                snapshot,
            )
            threshold = self._normalize_threshold(sub.get("risk_threshold"))

            if not self._meets_threshold(assessment.risk_level, threshold):
                continue

            message = (
                f"{assessment.ticker} risk score {assessment.risk_score:.1f}/100, "
                f"level {assessment.risk_level.value}. {assessment.summary}"
            )

            if not self.subscription_service.is_valid_email(sub.get("email", "")):
                self.subscription_service.record_alert_attempt(
                    sub["email"],
                    sub["ticker"],
                    success=False,
                    error="invalid_email",
                    disable=True,
                    expected_updated_at=sub.get("updated_at"),
                )
                continue

            try:
                result = self.email_service.send_stock_alert(
                    to_email=sub["email"],
                    ticker=sub["ticker"],
                    alert_type="risk",
                    message=message,
                    current_price=snapshot.price,
                    change_percent=snapshot.change_percent,
                )
            except Exception as exc:
                logger.warning('Risk email send raised')
                self.subscription_service.record_alert_attempt(
                    sub["email"],
                    sub["ticker"],
                    success=False,
                    error="send_failed",
                    expected_updated_at=sub.get("updated_at"),
                )
                continue

            if isinstance(result, tuple):
                success, error_type, error_msg = result
            else:
                success, error_type, error_msg = result, "unknown", None
            error_type = _normalize_delivery_error_type(error_type)

            if not success:
                logger.warning("Risk email send failed")
                self.subscription_service.record_alert_attempt(
                    sub["email"],
                    sub["ticker"],
                    success=False,
                    error=error_msg or "send_failed",
                    is_transient_error=(error_type == "transient"),
                    expected_updated_at=sub.get("updated_at"),
                )
                continue

            self.subscription_service.record_alert_attempt(
                sub["email"], sub["ticker"], success=True, update_price_cooldown=False,
                expected_updated_at=sub.get("updated_at"),
            )
            self.subscription_service.update_last_risk(
                sub["email"], sub["ticker"], expected_updated_at=sub.get("updated_at"),
            )
            self.subscription_service.record_alert_event(
                sub["email"],
                sub["ticker"],
                "risk",
                expected_created_at=sub.get("created_at"),
                severity=assessment.risk_level.value,
                title=f"{assessment.ticker} 风险等级 {assessment.risk_level.value}",
                message=message,
                metadata={
                    "risk_score": assessment.risk_score,
                    "risk_level": assessment.risk_level.value,
                    "risk_threshold": threshold.value,
                    "change_percent": snapshot.change_percent,
                },
            )

            sent.append(
                {
                    "email": sub["email"],
                    "ticker": sub["ticker"],
                    "risk_score": assessment.risk_score,
                    "risk_level": assessment.risk_level.value,
                    "risk_threshold": threshold.value,
                    "message": message,
                }
            )

        self.last_price_unavailable = price_unavailable
        if price_unavailable:
            # 有订阅因拿不到报价被跳过：这一轮"无风险告警"不是干净的"无风险"。
            logger.warning('Risk alert cycle skipped subscriptions with no quote')
        logger.info("risk run completed")
        return sent


# --- Convenience helpers ---

def run_price_change_cycle() -> List[Dict]:
    """
    One-shot price_change sweep using default services and fetcher.
    This can be hooked to APScheduler/cron; kept synchronous for simplicity.
    """
    from backend.services.subscription_service import get_subscription_service
    from backend.services.email_service import get_email_service

    scheduler = PriceChangeScheduler(
        subscription_service=get_subscription_service(),
        email_service=get_email_service(),
        price_fetcher=fetch_price_snapshot,
    )
    res = scheduler.run_once()
    # 返回值只有已发出的告警："[] 本轮无告警"既可能是没订阅突破阈值，也可能是
    # 每条订阅都拿不到报价。调度线程（APScheduler）丢弃返回值，所以这里把被
    # 跳过的订阅数补进完成日志，让"一轮空跑"与"报价源全挂"在日志里可区分。
    if scheduler.last_price_unavailable:
        logger.warning('Price alert cycle completed with unavailable quotes')
    return res


def run_news_alert_cycle() -> List[Dict]:
    """
    One-shot news sweep using default services and fetcher.
    """
    from backend.services.subscription_service import get_subscription_service
    from backend.services.email_service import get_email_service

    scheduler = NewsAlertScheduler(
        subscription_service=get_subscription_service(),
        email_service=get_email_service(),
        news_fetcher=lambda ticker: fetch_news_articles(ticker, lookback_hours=24),
    )
    res = scheduler.run_once()
    return res


def run_risk_alert_cycle() -> List[Dict]:
    """One-shot risk sweep using default services and price fetcher."""
    from backend.services.subscription_service import get_subscription_service
    from backend.services.email_service import get_email_service

    scheduler = RiskAlertScheduler(
        subscription_service=get_subscription_service(),
        email_service=get_email_service(),
        price_fetcher=fetch_price_snapshot,
    )
    res = scheduler.run_once()
    return res


LOG_DIR = Path(os.getenv("ALERT_LOG_DIR", Path(__file__).resolve().parent.parent.parent / "logs"))
LOG_DIR.mkdir(parents=True, exist_ok=True)

def _get_logger() -> logging.Logger:
    logger = logging.getLogger("alerts")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    log_path = LOG_DIR / "alerts.log"
    handler = RotatingFileHandler(log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    if str(os.getenv("ALERT_LOG_STDOUT_ENABLED", "false")).strip().lower() in {"1", "true", "yes", "on"}:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)
    return logger

logger = _get_logger()

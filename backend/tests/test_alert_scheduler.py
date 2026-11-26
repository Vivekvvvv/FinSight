# -*- coding: utf-8 -*-
"""
Alert scheduler tests:
- pct threshold mode
- cooldown guard
- price_target one-shot mode
"""

import logging
from types import SimpleNamespace
from typing import List

import pytest

from backend.services import subscription_service as subs
from backend.services import alert_scheduler as alert_scheduler_module
from backend.services.alert_scheduler import PriceChangeScheduler, PriceSnapshot
from backend.services.subscription_service import SubscriptionService

# alerts logger 自带 RotatingFileHandler 且 propagate=False（from backend.logging_config），
# 日志不会冒泡到 root，caplog 抓不到。测日志的用例必须自己挂 handler。
def _capture_warnings(monkeypatch):
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    monkeypatch.setattr(alert_scheduler_module.logger, "propagate", True, raising=False)
    monkeypatch.setattr(alert_scheduler_module.logger, "handlers", [handler], raising=False)
    return records


@pytest.fixture
def subscription_service_tmp(tmp_path) -> SubscriptionService:
    """
    Point subscriptions to a tmp file and reset singleton for isolation.
    Restore globals after each test to avoid side effects.
    """
    original_path = subs.SUBSCRIPTIONS_FILE
    subs.SUBSCRIPTIONS_FILE = tmp_path / "subscriptions_scheduler.json"
    subs._subscription_service = None  # type: ignore[attr-defined]
    service = SubscriptionService()
    try:
        yield service
    finally:
        subs._subscription_service = None  # type: ignore[attr-defined]
        subs.SUBSCRIPTIONS_FILE = original_path


class FakeEmailService:
    def __init__(self) -> None:
        self.sent: List[dict] = []

    def send_stock_alert(
        self,
        to_email: str,
        ticker: str,
        alert_type: str,
        message: str,
        current_price=None,
        change_percent=None,
    ) -> tuple[bool, str, str | None]:
        self.sent.append(
            {
                "to_email": to_email,
                "ticker": ticker,
                "alert_type": alert_type,
                "message": message,
                "current_price": current_price,
                "change_percent": change_percent,
            }
        )
        return True, "none", None


class FailingEmailService(FakeEmailService):
    def send_stock_alert(self, *args, **kwargs) -> tuple[bool, str, str | None]:
        super().send_stock_alert(*args, **kwargs)
        return False, "transient", "PRIVATE provider failure"


@pytest.mark.parametrize("value", [None, "", " ", ".AAPL", "BAD TICKER", "A" * 21])
def test_subscription_ticker_rejects_invalid_stored_values(value):
    assert alert_scheduler_module._subscription_ticker({"ticker": value}) is None


def test_subscription_ticker_normalizes_valid_stored_value():
    assert alert_scheduler_module._subscription_ticker({"ticker": " aapl "}) == "AAPL"


@pytest.mark.parametrize("value", ["", "bad", "1.5"])
def test_invalid_cooldown_environment_uses_default(monkeypatch, value):
    monkeypatch.setenv("PRICE_ALERT_COOLDOWN_MINUTES", value)
    assert alert_scheduler_module._positive_env_int("PRICE_ALERT_COOLDOWN_MINUTES", 60) == 60


def test_price_change_scheduler_triggers_when_threshold_met(subscription_service_tmp):
    service = subscription_service_tmp
    email = FakeEmailService()

    service.subscribe(
        email="user@example.com",
        ticker="AAPL",
        alert_types=["price_change"],
        price_threshold=5.0,
    )

    def fake_price_fetcher(_ticker: str):
        return PriceSnapshot(ticker=_ticker, price=105.0, change_percent=6.2)

    scheduler = PriceChangeScheduler(service, email, fake_price_fetcher)
    sent = scheduler.run_once()

    assert len(sent) == 1
    assert len(email.sent) == 1
    payload = sent[0]
    assert payload["email"] == "user@example.com"
    assert payload["ticker"] == "AAPL"
    assert payload["change_percent"] == 6.2

    # last_alert_at should be updated
    subs_list = service.get_subscriptions("user@example.com")
    assert subs_list[0].get("last_alert_at") is not None


def test_price_change_scheduler_skips_when_below_threshold(subscription_service_tmp):
    service = subscription_service_tmp
    email = FakeEmailService()

    service.subscribe(
        email="user@example.com",
        ticker="MSFT",
        alert_types=["price_change"],
        price_threshold=5.0,
    )

    def fake_price_fetcher(_ticker: str):
        return PriceSnapshot(ticker=_ticker, price=305.0, change_percent=2.0)

    scheduler = PriceChangeScheduler(service, email, fake_price_fetcher)
    sent = scheduler.run_once()

    assert sent == []
    assert email.sent == []

    subs_list = service.get_subscriptions("user@example.com")
    assert subs_list[0].get("last_alert_at") is None


@pytest.mark.parametrize("mode", ["price_change_pct", "price_target"])
def test_price_scheduler_rejects_unrelated_quote_before_marking_alert(subscription_service_tmp, mode):
    service = subscription_service_tmp
    email = FakeEmailService()
    assert service.subscribe(
        "user@example.com", "AAPL", alert_types=["price_change"],
        alert_mode=mode, price_threshold=3.0, price_target=100.0, direction="above",
    )
    before = service.subscriptions_file.read_bytes()
    scheduler = PriceChangeScheduler(
        service, email,
        lambda _ticker: PriceSnapshot(ticker="TSLA", price=120.0, change_percent=6.0),
    )

    assert scheduler.run_once() == []
    assert email.sent == []
    assert scheduler.last_price_unavailable == 1
    assert service.subscriptions_file.read_bytes() == before


def test_price_scheduler_accepts_normalized_quote_ticker(subscription_service_tmp):
    service = subscription_service_tmp
    email = FakeEmailService()
    assert service.subscribe("user@example.com", "AAPL", alert_types=["price_change"], price_threshold=3.0)
    scheduler = PriceChangeScheduler(
        service, email,
        lambda _ticker: PriceSnapshot(ticker=" aapl ", price=120.0, change_percent=6.0),
    )

    assert len(scheduler.run_once()) == 1
    assert scheduler.last_price_unavailable == 0


@pytest.mark.parametrize("threshold", ["nan", "inf", "-inf", 0, -1, True, False])
def test_price_change_scheduler_rejects_invalid_stored_threshold(
    subscription_service_tmp,
    threshold,
):
    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(
        email="user@example.com",
        ticker="AAPL",
        alert_types=["price_change"],
        price_threshold=5.0,
    )
    service.subscriptions["user@example.com"][0]["price_threshold"] = threshold
    service._save_subscriptions()

    scheduler = PriceChangeScheduler(
        service,
        email,
        lambda ticker: PriceSnapshot(ticker=ticker, price=105.0, change_percent=6.0),
    )

    assert scheduler.run_once() == []
    assert email.sent == []


@pytest.mark.parametrize(
    "field, value",
    [("price", True), ("price", False), ("change_percent", True)],
)
def test_price_change_scheduler_rejects_boolean_snapshot_fields(
    subscription_service_tmp, field, value
):
    """bool 是 int 子类：price=True 会被 float() 收成 1.0 通过正数检查，
    在 price_target 模式等于把现价当成 $1 比较；change_percent=True→1.0
    在低阈值下会发出 "+1.00%" 的假告警。"""
    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(
        email="user@example.com",
        ticker="AAPL",
        alert_types=["price_change"],
        price_threshold=0.5,
    )
    snapshot = PriceSnapshot(ticker="AAPL", price=105.0, change_percent=6.0)
    setattr(snapshot, field, value)
    scheduler = PriceChangeScheduler(service, email, lambda _ticker: snapshot)

    assert scheduler.run_once() == []
    assert email.sent == []


def test_price_change_scheduler_rejects_boolean_stored_price_target(subscription_service_tmp):
    """存量/手工订阅行可能带 bool price_target（schemas 只挡新写入）：
    True→1.0 时 direction=above 几乎必然触发并永久置 fired。"""
    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(
        email="user@example.com",
        ticker="AAPL",
        alert_types=["price_change"],
        alert_mode="price_target",
        price_target=100.0,
        direction="above",
    )
    service.subscriptions["user@example.com"][0]["price_target"] = True
    service._save_subscriptions()

    scheduler = PriceChangeScheduler(
        service,
        email,
        lambda _ticker: PriceSnapshot(ticker="AAPL", price=101.0, change_percent=0.2),
    )

    assert scheduler.run_once() == []
    assert email.sent == []
    stored = service.get_subscriptions("user@example.com")[0]
    assert stored.get("price_target_fired") is not True


@pytest.mark.parametrize(
    "snapshot",
    [
        PriceSnapshot(ticker="AAPL", price=float("nan"), change_percent=1.0),
        PriceSnapshot(ticker="AAPL", price=100.0, change_percent=float("inf")),
    ],
)
def test_price_change_scheduler_rejects_non_finite_snapshot(subscription_service_tmp, snapshot):
    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(
        email="user@example.com",
        ticker="AAPL",
        alert_types=["price_change"],
        price_threshold=1.0,
    )
    scheduler = PriceChangeScheduler(service, email, lambda _ticker: snapshot)

    assert scheduler.run_once() == []
    assert email.sent == []


def test_price_scheduler_isolates_fetch_failure_per_subscription(subscription_service_tmp, monkeypatch):
    service = subscription_service_tmp
    email = FakeEmailService()
    messages = []
    monkeypatch.setattr(
        alert_scheduler_module,
        "logger",
        SimpleNamespace(
            warning=lambda message, *args: messages.append(message % args),
            info=lambda *_args, **_kwargs: None,
        ),
    )
    for ticker in ("AAPL", "MSFT"):
        service.subscribe(
            email="user@example.com",
            ticker=ticker,
            alert_types=["price_change"],
            price_threshold=1.0,
        )
    secret = "PRIVATE price provider failure"

    def fetcher(ticker):
        if ticker == "AAPL":
            raise RuntimeError(secret)
        return PriceSnapshot(ticker=ticker, price=105.0, change_percent=5.0)

    sent = PriceChangeScheduler(service, email, fetcher).run_once()

    assert [item["ticker"] for item in sent] == ["MSFT"]
    log_text = "\n".join(messages)
    assert secret not in log_text
    assert "Price fetch failed" in log_text


def test_price_scheduler_isolates_email_exception(subscription_service_tmp, monkeypatch):
    class _RaisingEmailService(FakeEmailService):
        def send_stock_alert(self, *args, **kwargs):
            if kwargs["ticker"] == "AAPL":
                raise RuntimeError("PRIVATE email failure")
            return super().send_stock_alert(*args, **kwargs)

    service = subscription_service_tmp
    email = _RaisingEmailService()
    messages = []
    monkeypatch.setattr(
        alert_scheduler_module,
        "logger",
        SimpleNamespace(
            warning=lambda message, *args: messages.append(message % args),
            info=lambda *_args, **_kwargs: None,
        ),
    )
    for ticker in ("AAPL", "MSFT"):
        service.subscribe(
            email="user@example.com",
            ticker=ticker,
            alert_types=["price_change"],
            price_threshold=1.0,
        )

    sent = PriceChangeScheduler(
        service,
        email,
        lambda ticker: PriceSnapshot(ticker=ticker, price=105.0, change_percent=5.0),
    ).run_once()

    assert [item["ticker"] for item in sent] == ["MSFT"]
    aapl = next(item for item in service.get_subscriptions("user@example.com") if item["ticker"] == "AAPL")
    assert aapl["last_alert_error"] == "delivery_error"
    log_text = "\n".join(messages)
    assert "PRIVATE email failure" not in log_text
    assert "Email send raised" in log_text


def test_alert_failure_log_omits_email_and_error_message(subscription_service_tmp, monkeypatch):
    service = subscription_service_tmp
    private_email = "private-alert-recipient@example.com"
    messages = []
    monkeypatch.setattr(
        alert_scheduler_module,
        "logger",
        SimpleNamespace(
            warning=lambda message, *args: messages.append(message % args),
            info=lambda *_args, **_kwargs: None,
        ),
    )
    service.subscribe(
        email=private_email,
        ticker="AAPL",
        alert_types=["price_change"],
        price_threshold=1.0,
    )
    scheduler = PriceChangeScheduler(
        service,
        FailingEmailService(),
        lambda ticker: PriceSnapshot(ticker=ticker, price=105.0, change_percent=5.0),
    )
    scheduler.run_once()

    log_text = "\n".join(messages)
    assert private_email not in log_text
    assert "PRIVATE provider failure" not in log_text
    assert "AAPL" not in log_text
    assert "Email send failed" in log_text
    assert "transient" not in log_text


def test_alert_failure_normalizes_untrusted_error_fields(subscription_service_tmp, monkeypatch):
    class _UntrustedErrorEmailService(FakeEmailService):
        def send_stock_alert(self, *args, **kwargs):
            super().send_stock_alert(*args, **kwargs)
            return False, "PRIVATE provider category", "PRIVATE provider detail"

    service = subscription_service_tmp
    messages = []
    monkeypatch.setattr(
        alert_scheduler_module,
        "logger",
        SimpleNamespace(
            warning=lambda message, *args: messages.append(message % args),
            info=lambda *_args, **_kwargs: None,
        ),
    )
    service.subscribe(
        email="user@example.com",
        ticker="AAPL",
        alert_types=["price_change"],
        price_threshold=1.0,
    )
    scheduler = PriceChangeScheduler(
        service,
        _UntrustedErrorEmailService(),
        lambda ticker: PriceSnapshot(ticker=ticker, price=105.0, change_percent=5.0),
    )

    scheduler.run_once()

    log_text = "\n".join(messages)
    stored = service.get_subscriptions("user@example.com")[0]
    assert "PRIVATE" not in log_text
    assert "AAPL" not in log_text
    assert "Email send failed" in log_text
    assert "unknown" not in log_text
    assert stored["last_alert_error"] == "delivery_error"


def test_price_change_scheduler_respects_cooldown(subscription_service_tmp, monkeypatch):
    service = subscription_service_tmp
    email = FakeEmailService()
    monkeypatch.setenv("PRICE_ALERT_COOLDOWN_MINUTES", "120")

    service.subscribe(
        email="user@example.com",
        ticker="AAPL",
        alert_types=["price_change"],
        price_threshold=2.0,
        alert_mode="price_change_pct",
    )

    def fake_price_fetcher(_ticker: str):
        return PriceSnapshot(ticker=_ticker, price=110.0, change_percent=3.5)

    scheduler = PriceChangeScheduler(service, email, fake_price_fetcher)
    first = scheduler.run_once()
    second = scheduler.run_once()

    assert len(first) == 1
    assert second == []
    assert len(email.sent) == 1


def test_price_delivery_preserves_subscription_disabled_while_sending(subscription_service_tmp):
    service = subscription_service_tmp
    assert service.subscribe("user@example.com", "AAPL", alert_types=["price_change"], price_threshold=3.0)

    class DisablingEmailService(FakeEmailService):
        def send_stock_alert(self, **kwargs):
            assert service.toggle_subscription(kwargs["to_email"], kwargs["ticker"], enabled=False)
            return super().send_stock_alert(**kwargs)

    email = DisablingEmailService()
    scheduler = PriceChangeScheduler(
        service, email,
        lambda ticker: PriceSnapshot(ticker=ticker, price=105.0, change_percent=5.0),
    )

    assert len(scheduler.run_once()) == 1
    assert service.get_subscriptions("user@example.com")[0]["disabled"] is True
    assert scheduler.run_once() == []
    assert len(email.sent) == 1


@pytest.mark.parametrize("change_percent,expected", [
    (None, None), ("bad", None), (True, None), (float("nan"), None),
    (float("inf"), None), ("-5", -5.0), (5.0, 5.0),
])
def test_price_target_delivery_normalizes_optional_percentage(subscription_service_tmp, monkeypatch, change_percent, expected):
    from backend.services.email_service import EmailService

    service = subscription_service_tmp
    assert service.subscribe(
        "user@example.com", "AAPL", alert_types=["price_change"],
        alert_mode="price_target", price_target=100.0, direction="above",
    )
    monkeypatch.setattr(subs, "ALERT_FAILURE_LIMIT", 1)
    email = EmailService()
    messages = []
    monkeypatch.setattr(email, "send_email", lambda *args: messages.append(args) or (True, "none", None))
    scheduler = PriceChangeScheduler(service, email, lambda ticker: PriceSnapshot(ticker, 105.0, change_percent))

    sent = scheduler.run_once()

    assert len(sent) == 1
    assert sent[0]["change_percent"] == expected
    assert len(messages) == 1
    saved = service.get_subscriptions("user@example.com")[0]
    assert saved["price_target_fired"] is True
    assert saved["disabled"] is False
    assert saved["alert_failures"] == 0
    assert saved["recent_events"][0]["metadata"]["change_percent"] == expected


def test_price_target_scheduler_triggers_once(subscription_service_tmp):
    service = subscription_service_tmp
    email = FakeEmailService()

    service.subscribe(
        email="user@example.com",
        ticker="AAPL",
        alert_types=["price_change"],
        alert_mode="price_target",
        price_target=100.0,
        direction="above",
    )

    def fake_price_fetcher(_ticker: str):
        return PriceSnapshot(ticker=_ticker, price=101.0, change_percent=0.2)

    scheduler = PriceChangeScheduler(service, email, fake_price_fetcher)
    first = scheduler.run_once()
    second = scheduler.run_once()

    assert len(first) == 1
    assert second == []
    assert len(email.sent) == 1
    stored = service.get_subscriptions("user@example.com")[0]
    assert stored.get("price_target_fired") is True


@pytest.mark.parametrize("target,direction,second_price", [
    (120.0, "above", 125.0), (80.0, "below", 75.0), (100.0, "above", 110.0),
])
def test_old_target_delivery_cannot_mark_new_settings_as_fired(
    subscription_service_tmp, target, direction, second_price,
):
    service = subscription_service_tmp
    assert service.subscribe(
        "user@example.com", "AAPL", alert_types=["price_change"],
        alert_mode="price_target", price_target=100.0, direction="above",
    )

    class UpdatingEmailService(FakeEmailService):
        def send_stock_alert(self, **kwargs):
            if not self.sent:
                assert service.subscribe(
                    "user@example.com", "AAPL", alert_types=["price_change"],
                    alert_mode="price_target", price_target=target, direction=direction,
                )
            return super().send_stock_alert(**kwargs)

    email = UpdatingEmailService()
    prices = iter((110.0, second_price))
    scheduler = PriceChangeScheduler(
        service, email,
        lambda ticker: PriceSnapshot(ticker=ticker, price=next(prices), change_percent=1.0),
    )

    assert len(scheduler.run_once()) == 1
    saved = service.get_subscriptions("user@example.com")[0]
    assert saved["price_target"] == target
    assert saved["direction"] == direction
    assert saved["price_target_fired"] is False
    assert len(scheduler.run_once()) == 1
    assert service.get_subscriptions("user@example.com")[0]["price_target_fired"] is True
    assert len(email.sent) == 2


@pytest.mark.parametrize("other_alert", ["news", "risk"])
def test_target_delivery_does_not_invalidate_other_inflight_alert(subscription_service_tmp, other_alert):
    from datetime import timedelta

    service = subscription_service_tmp
    address = "user@example.com"
    assert service.subscribe(
        address, "AAPL", alert_types=["price_change", other_alert],
        alert_mode="price_target", price_target=100.0, direction="above", risk_threshold="high",
    )
    settings_version = service.get_subscriptions(address)[0]["updated_at"]
    target_email = FakeEmailService()
    target_scheduler = PriceChangeScheduler(
        service, target_email, lambda ticker: PriceSnapshot(ticker, 110.0, -9.0),
    )

    class OverlappingEmail(FakeEmailService):
        def send_stock_alert(self, **kwargs):
            if not self.sent:
                assert len(target_scheduler.run_once()) == 1
            return super().send_stock_alert(**kwargs)

    email = OverlappingEmail()
    if other_alert == "news":
        published = _utcnow_naive() - timedelta(minutes=1)
        scheduler = alert_scheduler_module.NewsAlertScheduler(service, email, lambda ticker: [{
            "title": "Earnings release", "published_at": published, "related_tickers": [ticker],
        }])
    else:
        scheduler = alert_scheduler_module.RiskAlertScheduler(
            service, email, lambda ticker: PriceSnapshot(ticker, 110.0, -9.0),
        )

    assert len(scheduler.run_once()) == 1
    saved = service.get_subscriptions(address)[0]
    assert saved[f"last_{other_alert}_at"] is not None
    assert saved["price_target_fired"] is True
    assert saved["updated_at"] == settings_version
    assert {event["event_type"] for event in saved["recent_events"]} == {"price_target", other_alert}
    assert scheduler.run_once() == []
    assert len(email.sent) == len(target_email.sent) == 1


@pytest.mark.parametrize("mode", ["price_change_pct", "price_target", "news", "risk"])
@pytest.mark.parametrize("success", [False, True])
def test_delivery_attempt_cannot_overwrite_settings_updated_while_sending(
    subscription_service_tmp, monkeypatch, mode, success,
):
    service = subscription_service_tmp
    monkeypatch.setattr(subs, "ALERT_FAILURE_LIMIT", 1)
    alert_types = [mode] if mode in {"news", "risk"} else ["price_change"]
    price_mode = mode if mode in {"price_change_pct", "price_target"} else "price_change_pct"
    assert service.subscribe(
        "user@example.com", "AAPL", alert_types=alert_types,
        alert_mode=price_mode, price_threshold=3.0, price_target=100.0, direction="above",
    )

    class UpdatingEmail(FakeEmailService):
        def send_stock_alert(self, **kwargs):
            assert service.subscribe(
                "user@example.com", "AAPL", alert_types=alert_types,
                alert_mode=price_mode, price_threshold=5.0, price_target=120.0, direction="above",
            )
            super().send_stock_alert(**kwargs)
            return success, "permanent", "old delivery outcome"

    email = UpdatingEmail()
    if mode == "news":
        from datetime import timedelta

        scheduler = alert_scheduler_module.NewsAlertScheduler(
            service, email, lambda _ticker: [{
                "title": "AAPL earnings", "published_at": _utcnow_naive() - timedelta(minutes=1),
                "related_tickers": ["AAPL"],
            }],
        )
    elif mode == "risk":
        scheduler = alert_scheduler_module.RiskAlertScheduler(
            service, email, lambda ticker: PriceSnapshot(ticker, 110.0, -9.0),
        )
    else:
        scheduler = PriceChangeScheduler(
            service, email, lambda ticker: PriceSnapshot(ticker, 110.0, 10.0),
        )
    scheduler.run_once()

    assert len(email.sent) == 1
    saved = service.get_subscriptions("user@example.com")[0]
    assert saved["price_threshold"] == 5.0
    assert saved["disabled"] is False
    assert saved["alert_failures"] == 0
    assert saved["last_alert_error"] is None
    assert saved["last_alert_attempt_at"] is None
    assert saved["last_alert_at"] is None
    if mode in {"news", "risk"}:
        assert saved[f"last_{mode}_at"] is None


@pytest.mark.parametrize("mode", ["news", "risk"])
def test_old_delivery_cannot_set_cooldown_on_recreated_subscription(subscription_service_tmp, mode):
    from datetime import timedelta

    service = subscription_service_tmp
    email_address = "user@example.com"
    assert service.subscribe(email_address, "AAPL", alert_types=[mode])

    class RecreatingEmail(FakeEmailService):
        def send_stock_alert(self, **kwargs):
            assert service.unsubscribe(email_address, "AAPL")
            assert service.subscribe(email_address, "AAPL", alert_types=[mode])
            return super().send_stock_alert(**kwargs)

    email = RecreatingEmail()
    if mode == "news":
        scheduler = alert_scheduler_module.NewsAlertScheduler(service, email, lambda _ticker: [{
            "title": "Earnings release", "published_at": _utcnow_naive() - timedelta(minutes=1),
            "related_tickers": ["AAPL"],
        }])
    else:
        scheduler = alert_scheduler_module.RiskAlertScheduler(service, email, lambda ticker: PriceSnapshot(ticker, 110.0, -9.0))

    assert len(scheduler.run_once()) == 1
    saved = service.get_subscriptions(email_address)[0]
    assert saved[f"last_{mode}_at"] is None
    assert saved["last_alert_attempt_at"] is None


@pytest.mark.parametrize("mode", ["price_change_pct", "price_target", "news", "risk"])
def test_old_delivery_event_cannot_enter_recreated_subscription(subscription_service_tmp, mode):
    from datetime import timedelta

    service = subscription_service_tmp
    email_address = "user@example.com"
    options = {
        "alert_types": [mode] if mode in {"news", "risk"} else ["price_change"],
        "alert_mode": mode if mode in {"price_change_pct", "price_target"} else "price_change_pct",
        "price_threshold": 3.0, "price_target": 100.0, "direction": "above",
    }
    assert service.subscribe(email_address, "AAPL", **options)

    class RecreatingEmail(FakeEmailService):
        def send_stock_alert(self, **kwargs):
            assert service.unsubscribe(email_address, "AAPL")
            assert service.subscribe(email_address, "AAPL", **options)
            return super().send_stock_alert(**kwargs)

    email = RecreatingEmail()
    if mode == "news":
        scheduler = alert_scheduler_module.NewsAlertScheduler(service, email, lambda _ticker: [{
            "title": "Earnings release", "published_at": _utcnow_naive() - timedelta(minutes=1),
            "related_tickers": ["AAPL"],
        }])
    elif mode == "risk":
        scheduler = alert_scheduler_module.RiskAlertScheduler(service, email, lambda ticker: PriceSnapshot(ticker, 110.0, -9.0))
    else:
        scheduler = PriceChangeScheduler(service, email, lambda ticker: PriceSnapshot(ticker, 110.0, 9.0))

    assert len(scheduler.run_once()) == 1
    saved = service.get_subscriptions(email_address)[0]
    assert saved["recent_events"] == []
    assert saved["last_alert_attempt_at"] is None
    assert saved["price_target_fired"] is False


@pytest.mark.parametrize("direction", [None, "", "sideways"])
def test_stored_target_without_valid_direction_cannot_send_or_fire(
    subscription_service_tmp, direction,
):
    service = subscription_service_tmp
    assert service.subscribe(
        "user@example.com", "AAPL", alert_types=["price_change"],
        alert_mode="price_target", price_target=100.0, direction="above",
    )
    service.subscriptions["user@example.com"][0]["direction"] = direction
    service._save_subscriptions()
    email = FakeEmailService()
    scheduler = PriceChangeScheduler(
        service, email, lambda ticker: PriceSnapshot(ticker, 110.0, 10.0),
    )

    assert scheduler.run_once() == []
    saved = service.get_subscriptions("user@example.com")[0]
    assert email.sent == []
    assert saved["price_target_fired"] is False
    assert saved["last_alert_at"] is None
    assert saved["recent_events"] == []


@pytest.mark.parametrize("other_alert", ["news", "risk"])
@pytest.mark.parametrize("previous_price_alert", [False, True])
def test_other_alert_delivery_does_not_reset_price_cooldown(
    subscription_service_tmp, other_alert, previous_price_alert,
):
    service = subscription_service_tmp
    assert service.subscribe(
        "user@example.com", "AAPL", alert_types=["price_change", other_alert],
        price_threshold=3.0, risk_threshold="high",
    )
    if previous_price_alert:
        service.update_last_alert("user@example.com", "AAPL")
    before = service.get_subscriptions("user@example.com")[0]["last_alert_at"]
    email = FakeEmailService()
    if other_alert == "news":
        from datetime import datetime, timezone

        scheduler = alert_scheduler_module.NewsAlertScheduler(
            service, email, lambda ticker: [{
                "title": "Fresh earnings news", "url": "https://example.invalid/news",
                "published_at": datetime.now(timezone.utc), "related_tickers": [ticker],
            }],
        )
    else:
        scheduler = alert_scheduler_module.RiskAlertScheduler(
            service, email, lambda ticker: PriceSnapshot(ticker, 100.0, -9.0),
        )

    assert len(scheduler.run_once()) == 1
    saved = service.get_subscriptions("user@example.com")[0]
    assert saved["last_alert_at"] == before
    assert saved[f"last_{other_alert}_at"] is not None
    price_scheduler = PriceChangeScheduler(
        service, email, lambda ticker: PriceSnapshot(ticker, 110.0, 10.0),
    )
    assert len(price_scheduler.run_once()) == (0 if previous_price_alert else 1)
    assert [item["alert_type"] for item in email.sent] == (
        [other_alert] if previous_price_alert else [other_alert, "price_change"]
    )


def test_unavailable_quotes_are_not_reported_as_a_quiet_cycle(subscription_service_tmp):
    """报价拿不到时至今只 continue：run_once 返回空列表，和"没有订阅突破阈值"
    完全同形——监控方看到"本轮无告警"无法判断其实是报价源全挂了
    （项目规则 2、finsight-silent-success-forbidden）。"""
    service = subscription_service_tmp
    email = FakeEmailService()

    service.subscribe(
        email="user@example.com",
        ticker="AAPL",
        alert_types=["price_change"],
        price_threshold=2.0,
    )

    scheduler = PriceChangeScheduler(service, email, lambda _ticker: None)
    sent = scheduler.run_once()

    assert sent == []
    assert scheduler.last_price_unavailable == 1
    assert email.sent == []


def test_available_quote_keeps_the_quiet_cycle_clean(subscription_service_tmp):
    """报价正常但没突破阈值：这一轮就该是干净的空转，计数不能虚报。"""
    service = subscription_service_tmp
    email = FakeEmailService()

    service.subscribe(
        email="user@example.com",
        ticker="AAPL",
        alert_types=["price_change"],
        price_threshold=5.0,
    )

    def fake_price_fetcher(_ticker: str):
        return PriceSnapshot(ticker=_ticker, price=100.0, change_percent=0.1)

    scheduler = PriceChangeScheduler(service, email, fake_price_fetcher)
    sent = scheduler.run_once()

    assert sent == []
    assert scheduler.last_price_unavailable == 0


def test_price_cycle_warns_when_quotes_were_unavailable(subscription_service_tmp, monkeypatch):
    """APScheduler 会丢弃 run_price_change_cycle 的返回值：被跳过的订阅数必须
    在日志里留下痕迹，否则调度器日志只能看到一句"完成"。"""
    records = _capture_warnings(monkeypatch)
    service = subscription_service_tmp
    email = FakeEmailService()

    service.subscribe(
        email="user@example.com",
        ticker="AAPL",
        alert_types=["price_change"],
        price_threshold=2.0,
    )

    monkeypatch.setattr(alert_scheduler_module, "fetch_price_snapshot", lambda _ticker: None)
    monkeypatch.setattr(
        "backend.services.subscription_service.get_subscription_service",
        lambda: service,
    )
    monkeypatch.setattr("backend.services.email_service.get_email_service", lambda: email)

    sent = alert_scheduler_module.run_price_change_cycle()

    assert sent == []
    assert any("unavailable quotes" in r.getMessage() for r in records)


def test_price_cycle_stays_quiet_when_quotes_are_available(subscription_service_tmp, monkeypatch):
    """报价正常时不应该刷出降级告警，否则日志会退化成噪音而失效。"""
    records = _capture_warnings(monkeypatch)
    service = subscription_service_tmp
    email = FakeEmailService()

    service.subscribe(
        email="user@example.com",
        ticker="AAPL",
        alert_types=["price_change"],
        price_threshold=5.0,
    )

    monkeypatch.setattr(
        alert_scheduler_module,
        "fetch_price_snapshot",
        lambda ticker: PriceSnapshot(ticker=ticker, price=100.0, change_percent=0.1),
    )
    monkeypatch.setattr(
        "backend.services.subscription_service.get_subscription_service",
        lambda: service,
    )
    monkeypatch.setattr("backend.services.email_service.get_email_service", lambda: email)

    alert_scheduler_module.run_price_change_cycle()

    assert not any("unavailable quotes" in r.getMessage() for r in records)


# ── C3 回归：新闻告警时间窗/去重统一 naive-UTC 基准 ──────────────────────────


def _utcnow_naive():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(tzinfo=None)


def test_c3_news_window_and_dedup_use_utc_basis(subscription_service_tmp):
    """三篇文章：晚于 last_news_at 的入选；早于它的去重；超 24h 窗的丢弃。
    last_news_at 与 published_at 均为 naive-UTC——本地时区机器上若任一侧
    仍是本地基准（旧 bug），窗口/去重边界会偏移导致断言失败。"""
    from datetime import timedelta

    from backend.services.alert_scheduler import NewsAlertScheduler

    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(email="user@example.com", ticker="AAPL", alert_types=["news"])

    now = _utcnow_naive()
    service.subscriptions["user@example.com"][0]["last_news_at"] = (now - timedelta(hours=2)).isoformat()
    with service._lock:
        service._save_subscriptions()

    def fake_news_fetcher(_ticker: str):
        return [
            {"title": "AAPL fresh news", "url": "u1", "source": "s",
             "published_at": now - timedelta(hours=1), "related_tickers": ["AAPL"]},
            {"title": "AAPL already alerted", "url": "u2", "source": "s",
             "published_at": now - timedelta(hours=3), "related_tickers": ["AAPL"]},
            {"title": "AAPL stale news", "url": "u3", "source": "s",
             "published_at": now - timedelta(hours=30), "related_tickers": ["AAPL"]},
        ]

    scheduler = NewsAlertScheduler(service, email, fake_news_fetcher)
    sent = scheduler.run_once()

    assert len(sent) == 1
    assert len(email.sent) == 1
    message = email.sent[0]["message"]
    assert "AAPL fresh news" in message
    assert "already alerted" not in message
    assert "stale news" not in message


def test_news_digest_keeps_unsent_articles_eligible(subscription_service_tmp):
    from datetime import timedelta

    from backend.services.alert_scheduler import NewsAlertScheduler

    service = subscription_service_tmp
    assert service.subscribe("user@example.com", "AAPL", alert_types=["news"])
    now = _utcnow_naive()
    articles = [
        {
            "title": f"Headline {index}",
            "published_at": now - timedelta(minutes=minutes),
            "related_tickers": ["AAPL"],
        }
        for index, minutes in enumerate([6, 5, 4, 4, 3, 2])
    ]
    email = FakeEmailService()
    scheduler = NewsAlertScheduler(service, email, lambda _ticker: list(reversed(articles)))

    first = scheduler.run_once()[0]["articles"]
    assert [line.split("Headline ")[1].split()[0] for line in first] == ["3", "2", "1", "0"]
    assert service.get_subscriptions("user@example.com")[0]["last_news_at"] == articles[3]["published_at"].isoformat()

    second = scheduler.run_once()[0]["articles"]
    assert [line.split("Headline ")[1].split()[0] for line in second] == ["5", "4"]
    assert scheduler.run_once() == []


def test_news_published_during_delivery_is_not_lost(subscription_service_tmp, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from backend.services.alert_scheduler import NewsAlertScheduler

    clock = {"now": datetime(2026, 11, 7, 8, tzinfo=timezone.utc)}

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            current = clock["now"]
            return current.astimezone(tz) if tz is not None else current.replace(tzinfo=None)

    clock["now"] = FixedDatetime(2026, 11, 7, 8, tzinfo=timezone.utc)
    monkeypatch.setattr(alert_scheduler_module, "datetime", FixedDatetime)
    monkeypatch.setattr(subs, "datetime", FixedDatetime)
    service = subscription_service_tmp
    assert service.subscribe("user@example.com", "AAPL", alert_types=["news"])
    first_time = clock["now"] - timedelta(minutes=30)
    second_time = clock["now"] + timedelta(minutes=1)
    articles = [{
        "title": "AAPL first news", "published_at": first_time, "related_tickers": ["AAPL"],
    }]

    class DelayedEmail(FakeEmailService):
        def send_stock_alert(self, **kwargs):
            if not self.sent:
                articles.append({
                    "title": "AAPL arrived during delivery", "published_at": second_time,
                    "related_tickers": ["AAPL"],
                })
                clock["now"] += timedelta(minutes=2)
            return super().send_stock_alert(**kwargs)

    email = DelayedEmail()
    scheduler = NewsAlertScheduler(service, email, lambda _ticker: list(articles))
    assert len(scheduler.run_once()) == 1
    assert service.get_subscriptions("user@example.com")[0]["last_news_at"] == first_time.replace(tzinfo=None).isoformat()
    assert len(scheduler.run_once()) == 1
    assert "arrived during delivery" in email.sent[1]["message"]
    assert "first news" not in email.sent[1]["message"]
    assert scheduler.run_once() == []


def test_older_news_batch_cannot_rewind_newer_delivered_timestamp(subscription_service_tmp):
    from datetime import timedelta
    from backend.services.alert_scheduler import NewsAlertScheduler

    service = subscription_service_tmp
    assert service.subscribe("user@example.com", "AAPL", alert_types=["news"])
    now = _utcnow_naive()
    old_time, new_time = now - timedelta(hours=2), now - timedelta(hours=1)
    old_article = {"title": "AAPL old batch", "published_at": old_time, "related_tickers": ["AAPL"]}
    new_article = {"title": "AAPL new batch", "published_at": new_time, "related_tickers": ["AAPL"]}
    newer_email = FakeEmailService()
    newer_scheduler = NewsAlertScheduler(service, newer_email, lambda _ticker: [new_article])

    class OlderDelayedEmail(FakeEmailService):
        def send_stock_alert(self, **kwargs):
            assert len(newer_scheduler.run_once()) == 1
            return super().send_stock_alert(**kwargs)

    older_email = OlderDelayedEmail()
    assert len(NewsAlertScheduler(service, older_email, lambda _ticker: [old_article]).run_once()) == 1
    assert service.get_subscriptions("user@example.com")[0]["last_news_at"] == new_time.isoformat()
    assert newer_scheduler.run_once() == []
    assert len(newer_email.sent) == 1


def test_c3_last_news_at_written_as_utc(subscription_service_tmp):
    """last_news_at 保留已送达新闻的最新发布时间，统一 naive-UTC。"""
    from datetime import timedelta

    from backend.services.alert_scheduler import NewsAlertScheduler

    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(email="user@example.com", ticker="AAPL", alert_types=["news"])

    now = _utcnow_naive()

    def fake_news_fetcher(_ticker: str):
        return [{"title": "AAPL breaking", "url": "u", "source": "s",
                 "published_at": now - timedelta(minutes=30), "related_tickers": ["AAPL"]}]

    NewsAlertScheduler(service, email, fake_news_fetcher).run_once()

    stored = service.get_subscriptions("user@example.com")[0]["last_news_at"]
    assert stored is not None
    assert stored == (now - timedelta(minutes=30)).isoformat()


def test_c3_aware_published_at_string_normalized(subscription_service_tmp):
    """published_at 为带时区 ISO 串时归一到 naive-UTC，不得抛 TypeError。"""
    from datetime import timedelta, timezone as tz

    from backend.services.alert_scheduler import NewsAlertScheduler

    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(email="user@example.com", ticker="AAPL", alert_types=["news"])

    aware_iso = (_utcnow_naive() - timedelta(hours=1)).replace(tzinfo=tz.utc).isoformat()

    def fake_news_fetcher(_ticker: str):
        return [{"title": "AAPL tz-aware", "url": "u", "source": "s",
                 "published_at": aware_iso, "related_tickers": ["AAPL"]}]

    sent = NewsAlertScheduler(service, email, fake_news_fetcher).run_once()
    assert len(sent) == 1


@pytest.mark.parametrize("include_current", [False, True])
def test_news_scheduler_rejects_future_articles(subscription_service_tmp, include_current):
    from datetime import timedelta
    from backend.services.alert_scheduler import NewsAlertScheduler

    service = subscription_service_tmp
    assert service.subscribe("user@example.com", "AAPL", alert_types=["news"])
    now = _utcnow_naive()
    articles = [{
        "title": "AAPL future news", "published_at": now + timedelta(hours=2),
        "related_tickers": ["AAPL"],
    }]
    if include_current:
        articles.append({
            "title": "AAPL current news", "published_at": now - timedelta(minutes=1),
            "related_tickers": ["AAPL"],
        })
    email = FakeEmailService()
    sent = NewsAlertScheduler(service, email, lambda _ticker: articles).run_once()

    assert len(sent) == int(include_current)
    assert all("future news" not in item["message"] for item in email.sent)
    if include_current:
        assert "current news" in email.sent[0]["message"]
    else:
        saved = service.get_subscriptions("user@example.com")[0]
        assert saved["last_news_at"] is None
        assert saved["recent_events"] == []


def test_news_scheduler_ignores_invalid_stored_last_news_at(subscription_service_tmp):
    from datetime import timedelta
    from backend.services.alert_scheduler import NewsAlertScheduler

    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(email="user@example.com", ticker="AAPL", alert_types=["news"])
    service.subscriptions["user@example.com"][0]["last_news_at"] = "not-a-date"
    service._save_subscriptions()

    sent = NewsAlertScheduler(
        service,
        email,
        lambda _ticker: [{
            "title": "AAPL fresh news",
            "url": "u",
            "source": "s",
            "published_at": _utcnow_naive() - timedelta(minutes=30),
            "related_tickers": ["AAPL"],
        }],
    ).run_once()

    assert len(sent) == 1
    assert len(email.sent) == 1


@pytest.mark.parametrize("timestamp", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"])
def test_overflowing_news_watermark_is_isolated_without_losing_subscription_data(
    subscription_service_tmp, monkeypatch, timestamp,
):
    from datetime import timedelta

    service = subscription_service_tmp
    address = "user@example.com"
    for ticker in ("AAPL", "MSFT"):
        assert service.subscribe(address, ticker, alert_types=["news"])
    service.subscriptions[address][0]["last_news_at"] = timestamp
    service._save_subscriptions()
    records = _capture_warnings(monkeypatch)
    email = FakeEmailService()
    published = _utcnow_naive() - timedelta(minutes=1)
    scheduler = alert_scheduler_module.NewsAlertScheduler(service, email, lambda ticker: [{
        "title": "Fresh earnings release", "published_at": published,
        "related_tickers": [ticker],
    }])

    assert [item["ticker"] for item in scheduler.run_once()] == ["MSFT"]
    saved = service.get_subscriptions(address)
    assert len(saved) == 2
    assert saved[0]["last_news_at"] == timestamp
    assert saved[0]["disabled"] is False
    assert saved[0]["alert_failures"] == 0
    assert saved[0]["recent_events"] == []
    assert any("invalid UTC watermark" in record.getMessage() for record in records)
    assert scheduler.run_once() == []
    assert len(email.sent) == 1


def test_news_scheduler_filters_malformed_and_bounds_article_fields(subscription_service_tmp):
    from datetime import timedelta
    from backend.services.alert_scheduler import NewsAlertScheduler

    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(email="user@example.com", ticker="AAPL", alert_types=["news"])
    now = _utcnow_naive()
    long_title = "AAPL " + "t" * 1000

    sent = NewsAlertScheduler(
        service,
        email,
        lambda _ticker: [
            None,
            "bad",
            {"title": 123, "published_at": now},
            {"title": "AAPL bad date", "published_at": 123},
            {
                "title": long_title,
                "source": "s" * 1000,
                "url": "u" * 5000,
                "published_at": now - timedelta(minutes=30),
                "related_tickers": "AAPL",
            },
        ],
    ).run_once()

    assert len(sent) == 1
    message = email.sent[0]["message"]
    assert long_title not in message
    assert "t" * 507 in message
    assert "s" * 129 not in message
    assert "u" * 2049 not in message


def test_news_scheduler_isolates_fetch_failure_per_subscription(subscription_service_tmp, monkeypatch):
    from datetime import timedelta
    from backend.services.alert_scheduler import NewsAlertScheduler

    messages = []
    monkeypatch.setattr(
        alert_scheduler_module,
        "logger",
        SimpleNamespace(
            warning=lambda message, *args: messages.append(message % args),
            info=lambda *_args, **_kwargs: None,
        ),
    )
    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(email="first@example.com", ticker="AAPL", alert_types=["news"])
    service.subscribe(email="second@example.com", ticker="MSFT", alert_types=["news"])
    secret = "PRIVATE provider failure"

    def fetcher(ticker):
        if ticker == "AAPL":
            raise RuntimeError(secret)
        return [{
            "title": "MSFT fresh news",
            "published_at": _utcnow_naive() - timedelta(minutes=30),
            "related_tickers": ["MSFT"],
        }]

    sent = NewsAlertScheduler(service, email, fetcher).run_once()

    assert [item["ticker"] for item in sent] == ["MSFT"]
    log_text = "\n".join(messages)
    assert secret not in log_text
    assert "News fetch failed" in log_text


def test_news_scheduler_isolates_email_exception(subscription_service_tmp, monkeypatch):
    from datetime import timedelta
    from backend.services.alert_scheduler import NewsAlertScheduler

    class _RaisingEmailService(FakeEmailService):
        def send_stock_alert(self, *args, **kwargs):
            if kwargs["ticker"] == "AAPL":
                raise RuntimeError("PRIVATE news email failure")
            return super().send_stock_alert(*args, **kwargs)

    service = subscription_service_tmp
    email = _RaisingEmailService()
    messages = []
    monkeypatch.setattr(
        alert_scheduler_module,
        "logger",
        SimpleNamespace(
            warning=lambda message, *args: messages.append(message % args),
            info=lambda *_args, **_kwargs: None,
        ),
    )
    for ticker in ("AAPL", "MSFT"):
        service.subscribe(email="user@example.com", ticker=ticker, alert_types=["news"])

    def fetcher(ticker):
        return [{
            "title": f"{ticker} fresh news",
            "published_at": _utcnow_naive() - timedelta(minutes=30),
            "related_tickers": [ticker],
        }]

    sent = NewsAlertScheduler(service, email, fetcher).run_once()

    assert [item["ticker"] for item in sent] == ["MSFT"]
    aapl = next(item for item in service.get_subscriptions("user@example.com") if item["ticker"] == "AAPL")
    assert aapl["last_alert_error"] == "delivery_error"
    log_text = "\n".join(messages)
    assert "PRIVATE news email failure" not in log_text
    assert "News email send raised" in log_text


def test_c3_yfinance_epoch_converted_to_utc(monkeypatch):
    """fetch_news_articles 的 epoch→datetime 须按 UTC 基准转换；
    东八区机器上旧代码（裸 fromtimestamp）会偏 8h 导致断言失败。"""
    import sys
    import time
    import types
    from datetime import timedelta

    from backend.services.alert_scheduler import fetch_news_articles

    epoch = int(time.time()) - 3600  # 1 小时前

    class _FakeTicker:
        def __init__(self, _symbol):
            self.news = [{
                "title": "AAPL epoch news",
                "link": "u",
                "publisher": "s",
                "providerPublishTime": epoch,
                "relatedTickers": ["AAPL"],
            }]

    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=_FakeTicker))

    articles = fetch_news_articles("AAPL")
    assert len(articles) == 1
    delta = abs(articles[0]["published_at"] - (_utcnow_naive() - timedelta(hours=1)))
    assert delta < timedelta(minutes=5)


def test_stooq_snapshot_change_uses_previous_close_not_open(monkeypatch):
    """R31 回归：告警快照的 change_percent 必须相对真昨收。旧代码用当日开盘
    近似，隔夜跳空 +6% 盘中平走会被算成 ~0% 而漏报。"""
    import requests as requests_module
    from datetime import datetime, timezone

    from backend.services.alert_scheduler import _fetch_with_stooq

    today = datetime.now(timezone.utc).date().isoformat()

    class _SnapResp:
        status_code = 200

        def json(self):
            return {"symbols": [{"symbol": "AAPL.US", "close": "105.0", "open": "104.9"}]}

    class _HistResp:
        status_code = 200
        text = (
            "Date,Open,High,Low,Close,Volume\n"
            "2026-07-03,99,101,98,100.0,1000\n"
            f"{today},104.9,106,104,105.0,900\n"  # 当日行须被排除
        )

    def _fake_get(url, *args, **kwargs):
        return _HistResp() if "/q/d/l/" in url else _SnapResp()

    monkeypatch.setattr(requests_module, "get", _fake_get)

    snap = _fetch_with_stooq("AAPL")
    assert snap is not None
    assert snap.price == 105.0
    # 相对昨收 100 → +5%；旧代码相对开盘 104.9 → ~+0.1%
    assert abs(snap.change_percent - 5.0) < 0.01


def test_stooq_snapshot_change_none_when_history_unavailable(monkeypatch):
    import requests as requests_module

    from backend.services.alert_scheduler import _fetch_with_stooq

    class _SnapResp:
        status_code = 200

        def json(self):
            return {"symbols": [{"symbol": "AAPL.US", "close": "105.0", "open": "104.9"}]}

    class _FailResp:
        status_code = 500
        text = ""

    def _fake_get(url, *args, **kwargs):
        return _FailResp() if "/q/d/l/" in url else _SnapResp()

    monkeypatch.setattr(requests_module, "get", _fake_get)

    snap = _fetch_with_stooq("AAPL")
    assert snap is not None
    assert snap.price == 105.0
    assert snap.change_percent is None  # 宁缺毋错：调度器会跳过本轮


def test_parse_pub_datetime_accepts_epoch_and_iso():
    from datetime import datetime

    from backend.services.alert_scheduler import _parse_pub_datetime

    # epoch 秒 → naive-UTC
    assert _parse_pub_datetime(0) == datetime(1970, 1, 1)
    assert _parse_pub_datetime("86400") == datetime(1970, 1, 2)
    # ISO 串（新版 yfinance content.pubDate）→ naive-UTC
    assert _parse_pub_datetime("2026-07-06T12:00:00Z") == datetime(2026, 7, 6, 12, 0)
    assert _parse_pub_datetime("2026-07-06T20:00:00+08:00") == datetime(2026, 7, 6, 12, 0)
    # 垃圾输入 → None
    assert _parse_pub_datetime(None) is None
    assert _parse_pub_datetime(True) is None
    assert _parse_pub_datetime(False) is None
    assert _parse_pub_datetime("not-a-date") is None


def test_fetch_news_parses_new_yfinance_content_structure(monkeypatch):
    """yfinance >=0.2.5x 的 news 为 ncp 流结构（字段嵌在 content 下），
    旧解析拿到全空值逐条丢弃 → 主路径静默失效。"""
    import sys
    import types
    from datetime import timedelta

    from backend.services.alert_scheduler import fetch_news_articles

    pub_iso = (_utcnow_naive() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    class _FakeTicker:
        def __init__(self, _symbol):
            self.news = [{
                "id": "n1",
                "content": {
                    "title": "AAPL ncp-style news",
                    "pubDate": pub_iso,
                    "canonicalUrl": {"url": "https://finance.example/apple"},
                    "provider": {"displayName": "Reuters"},
                },
            }]

    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=_FakeTicker))

    articles = fetch_news_articles("AAPL")
    assert len(articles) == 1
    art = articles[0]
    assert art["title"] == "AAPL ncp-style news"
    assert art["url"] == "https://finance.example/apple"
    assert art["source"] == "Reuters"
    delta = abs(art["published_at"] - (_utcnow_naive() - timedelta(hours=1)))
    assert delta < timedelta(minutes=5)


def test_fetch_news_skips_malformed_items_and_bounds_fields(monkeypatch):
    import sys
    import types
    from datetime import timedelta

    from backend.services.alert_scheduler import fetch_news_articles

    pub_iso = (_utcnow_naive() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    class _FakeTicker:
        def __init__(self, _symbol):
            self.news = [
                None,
                "bad",
                {"content": {"canonicalUrl": "bad", "provider": "bad"}},
                {
                    "title": "AAPL " + "t" * 1000,
                    "link": "u" * 5000,
                    "publisher": "s" * 1000,
                    "pubDate": pub_iso,
                    "relatedTickers": ["AAPL"] * 100,
                },
            ]

    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=_FakeTicker))

    articles = fetch_news_articles("AAPL")

    assert len(articles) == 1
    assert len(articles[0]["title"]) == 512
    assert len(articles[0]["url"]) == 2048
    assert len(articles[0]["source"]) == 128
    assert len(articles[0]["related_tickers"]) == 50


def test_news_scheduler_disables_invalid_email_like_siblings(subscription_service_tmp):
    """三个调度器里 price(:203)/risk(:557) 都在发送前 is_valid_email 校验并
    disable=True 熔断坏订阅；news 路径直接发 SMTP——文件级/遗留的坏邮箱
    订阅（alert_types 只有 news 时另两个调度器根本看不到它）每轮重复投递
    永久失败，永不自愈。"""
    from backend.services.alert_scheduler import NewsAlertScheduler

    service = subscription_service_tmp
    email = FakeEmailService()
    # 文件级注入：subscribe() 会拒收坏邮箱，直接落盘模拟遗留/手工数据
    service.subscriptions["not-an-email"] = [
        {
            "email": "not-an-email",
            "ticker": "AAPL",
            "alert_types": ["news"],
        }
    ]
    with service._lock:
        service._save_subscriptions()

    now = _utcnow_naive()

    def fake_news_fetcher(_ticker: str):
        return [
            {"title": "AAPL fresh", "url": "u1", "source": "s",
             "published_at": now, "related_tickers": ["AAPL"]},
        ]

    sent = NewsAlertScheduler(service, email, fake_news_fetcher).run_once()

    assert sent == []
    assert email.sent == [], "invalid-email sub must not reach SMTP"
    sub = service.subscriptions["not-an-email"][0]
    assert sub.get("disabled") is True
    assert sub.get("last_alert_error") == "invalid_email"


# ── 风险告警：报价取数失败不能被读成"本轮无风险" ─────────────────────────────


def test_risk_unavailable_quotes_are_not_reported_as_a_quiet_cycle(subscription_service_tmp):
    """风险调度器同样把取价失败 continue 掉：run_once 返回空列表，与"所有
    订阅风险都低于阈值"同形。被跳过的订阅数必须留在实例上（项目规则 2）。"""
    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(email="user@example.com", ticker="AAPL", alert_types=["risk"])

    scheduler = alert_scheduler_module.RiskAlertScheduler(service, email, lambda _ticker: None)
    sent = scheduler.run_once()

    assert sent == []
    assert scheduler.last_price_unavailable == 1
    assert email.sent == []


def test_risk_available_quote_keeps_the_quiet_cycle_clean(subscription_service_tmp):
    """报价正常且风险低于阈值：这一轮就该是干净的空转，计数不能虚报。"""
    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(email="user@example.com", ticker="AAPL", alert_types=["risk"])

    def fake_price_fetcher(_ticker: str):
        return PriceSnapshot(ticker=_ticker, price=100.0, change_percent=0.1)

    scheduler = alert_scheduler_module.RiskAlertScheduler(service, email, fake_price_fetcher)
    sent = scheduler.run_once()

    assert sent == []
    assert scheduler.last_price_unavailable == 0


def test_risk_cycle_warns_when_quotes_were_unavailable(subscription_service_tmp, monkeypatch):
    """run_risk_alert_cycle 每轮新建 scheduler、返回值被 APScheduler 丢弃：
    被跳过的订阅数必须在日志里留痕，否则只剩一句"完成"。"""
    records = _capture_warnings(monkeypatch)
    service = subscription_service_tmp
    email = FakeEmailService()
    service.subscribe(email="user@example.com", ticker="AAPL", alert_types=["risk"])

    monkeypatch.setattr(alert_scheduler_module, "fetch_price_snapshot", lambda _ticker: None)
    monkeypatch.setattr(
        "backend.services.subscription_service.get_subscription_service",
        lambda: service,
    )
    monkeypatch.setattr("backend.services.email_service.get_email_service", lambda: email)

    sent = alert_scheduler_module.run_risk_alert_cycle()

    assert sent == []
    assert any("no quote" in r.getMessage() for r in records)


@pytest.mark.parametrize("timestamp", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"])
@pytest.mark.parametrize("as_string", [False, True])
def test_news_publication_timezone_overflow_does_not_abort_cycle(subscription_service_tmp, timestamp, as_string):
    from datetime import datetime, timedelta

    service = subscription_service_tmp
    for ticker in ("AAPL", "MSFT"):
        assert service.subscribe("user@example.com", ticker, alert_types=["news"])
    invalid_time = timestamp if as_string else datetime.fromisoformat(timestamp)
    news = [
        {"title": "Invalid date", "published_at": invalid_time, "related_tickers": ["AAPL", "MSFT"]},
        {"title": "Actual earnings", "published_at": _utcnow_naive() - timedelta(hours=1), "related_tickers": ["AAPL", "MSFT"]},
    ]
    email = FakeEmailService()
    scheduler = alert_scheduler_module.NewsAlertScheduler(service, email, lambda _ticker: news)

    assert len(scheduler.run_once()) == 2
    assert len(email.sent) == 2
    assert all("Invalid date" not in item["message"] for item in email.sent)
    assert all("Actual earnings" in item["message"] for item in email.sent)
    assert scheduler.run_once() == []

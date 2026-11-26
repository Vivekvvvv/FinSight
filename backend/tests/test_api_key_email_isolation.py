from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from backend.api.subscription_router import create_subscription_router
from backend.security.auth import get_current_user, principal_from_api_key


@pytest.fixture
def unmapped_keys(monkeypatch):
    for name in ("API_AUTH_PRINCIPALS", "API_AUTH_DEFAULT_EMAIL", "API_AUTH_DEFAULT_USER_ID"):
        monkeypatch.delenv(name, raising=False)


def test_unmapped_api_keys_do_not_invent_a_shared_email(unmapped_keys):
    alice = principal_from_api_key("reader-alice")
    bob = principal_from_api_key("reader-bob")
    assert alice.user_id != bob.user_id
    assert alice.email is None
    assert bob.email is None


@pytest.mark.parametrize("key", ["reader-alice", "reader-bob"])
def test_unmapped_api_keys_cannot_read_legacy_shared_subscriptions(unmapped_keys, monkeypatch, key):
    from backend.services import subscription_service

    calls = []

    def read_subscriptions(*, email):
        calls.append(email)
        return [{"ticker": "AAPL", "email": "api-user@example.invalid"}]

    monkeypatch.setattr(
        subscription_service, "get_subscription_service",
        lambda: SimpleNamespace(get_subscriptions=read_subscriptions),
    )
    app = FastAPI()
    app.include_router(create_subscription_router())

    def user(request: Request):
        return principal_from_api_key(request.headers["x-api-key"])

    app.dependency_overrides[get_current_user] = user
    with TestClient(app) as client:
        response = client.get("/api/subscriptions", headers={"x-api-key": key})
    assert response.status_code == 400
    assert response.json()["detail"] == "email is required"
    assert calls == []


def test_explicit_default_email_is_preserved(unmapped_keys, monkeypatch):
    monkeypatch.setenv("API_AUTH_DEFAULT_EMAIL", "owner@example.invalid")
    assert principal_from_api_key("reader-alice").email == "owner@example.invalid"

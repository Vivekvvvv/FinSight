from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.annual_report_router import router
from backend.services.annual_report_library import resolve_symbol

app = FastAPI()
app.include_router(router)
client = TestClient(app)
BASE = "/api/annual-reports"


def test_catalog_and_filing_provenance():
    catalog = client.get(BASE).json()
    assert len({c["symbol"] for c in catalog}) == 5
    for company in catalog:
        response = client.get(f"{BASE}/{company['name']}")
        assert response.status_code == 200
        data = response.json()
        assert data["symbol"] == company["symbol"]
        assert [r["year"] for r in data["reports"]] == [2025, 2024]
        for report in data["reports"]:
            assert report["url"].startswith(f"https://static.cninfo.com.cn/finalpage/{report['published']}/")
            assert 1 <= report["revenue"]["page"] <= report["page_count"]
        assert data["prices"] == sorted(data["prices"], key=lambda p: p["date"])
        assert len({p["date"] for p in data["prices"]}) == 102


def test_restated_revenue_and_rolling_window():
    data = client.get(f"{BASE}/603288.SH").json()
    current, previous = data["reports"]
    assert current["revenue"] == {
        "current": "28873380466.76", "prior": "26904508894.01", "restated": True,
        "page": 8, "growth_pct": 7.32,
    }
    assert previous["revenue"]["current"] == "26900977516.70"
    prices = data["prices"]
    assert all(p["ma20"] is None for p in prices[:19])
    for i in range(19, len(prices)):
        expected = sum(Decimal(str(p["close"])) for p in prices[i - 19:i + 1]) / 20
        assert Decimal(str(prices[i]["ma20"])) == expected


def test_actual_hit_has_source_page_and_original_amount():
    response = client.get(f"{BASE}/600519/search", params={"q": "2025年主要会计数据中的营业收入"})
    assert response.status_code == 200
    hits = response.json()["items"]
    assert all(h["year"] == 2025 and "贵州茅台" in h["title"] for h in hits)
    assert len({h["page"] for h in hits}) == len(hits) == 5
    source = next(h for h in hits if h["page"] == 6)
    assert "168,838,102,514.79" in source["text"]
    assert source["url"] == "https://static.cninfo.com.cn/finalpage/2026-04-17/1225114741.PDF#page=6"


@pytest.mark.parametrize("method", ["keyword", "hybrid"])
def test_publication_date_boundaries_and_year_filter(method):
    endpoint = f"{BASE}/贵州茅台/search"
    bounds = {"q": "研发投入合计", "start": "2025-04-03", "end": "2025-04-03", "method": method}
    hits = client.get(endpoint, params=bounds).json()["items"]
    assert hits and all(h["year"] == 2024 for h in hits)
    assert any(h["page"] == 11 for h in hits)
    assert client.get(endpoint, params={**bounds, "q": "2025年研发投入合计"}).json() == {"items": []}
    assert client.get(endpoint, params={"q": "unfindablezqx"}).json() == {"items": []}


@pytest.mark.parametrize("params", [{}, {"q": " "}, {"q": "词", "start": "20"},
                                    {"q": "词", "start": "2026-05-01", "end": "2026-04-01"},
                                    {"q": "词", "method": "other"}])
def test_search_validation(params):
    assert client.get(f"{BASE}/600519/search", params=params).status_code == 422


def test_unknown_symbol():
    assert resolve_symbol("../catalog") is None
    assert client.get(f"{BASE}/AAPL").status_code == 404
    assert client.get(f"{BASE}/AAPL/search", params={"q": "营业收入"}).status_code == 404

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


def test_revenue_comparison_uses_first_stock_and_each_reports_comparative():
    response = client.get(f"{BASE}/compare", params={"symbol": ["贵州茅台", "603288.SH"]})
    assert response.status_code == 200
    data = response.json()
    assert data["years"] == [2025, 2024]
    base, peer = data["companies"]
    assert [base["symbol"], peer["symbol"]] == ["600519.SS", "603288.SS"]
    assert base["reports"][0]["gap_pp"] == 0
    newest, older = peer["reports"]
    assert newest["revenue"]["prior"] == "26904508894.01"
    assert newest["revenue"]["restated"] and newest["revenue"]["page"] == 8
    assert newest["url"].endswith("1225038237.PDF")
    assert newest["gap_pp"] == 8.53 and older["gap_pp"] == -6.18
    assert "prices" not in peer


def test_comparison_keeps_missing_baseline_and_mixed_market_order():
    response = client.get(f"{BASE}/compare", params={"symbol": ["AAPL", "600519"]})
    missing, covered = response.json()["companies"]
    assert missing == {"symbol": "AAPL", "name": None, "reports": []}
    assert all(r["gap_pp"] is None for r in covered["reports"])
    assert client.get(f"{BASE}/compare", params={"symbol": ["AAPL", "MSFT"]}).json()["years"] == []


@pytest.mark.parametrize("stocks", [
    ["600519"], ["600519", "贵州茅台"], ["AAPL", "aapl"], ["", "600519"],
    ["600519", "603288", "600600", "600276", "600887"],
])
def test_invalid_comparison_selection(stocks):
    assert client.get(f"{BASE}/compare", params={"symbol": stocks}).status_code == 422


def test_library_search_scores_one_filtered_corpus(monkeypatch):
    from backend.services import annual_report_library as library

    searches = []
    real_rank = library._rank
    def record_rank(passages, terms, keyword_only):
        searches.append({(p.hit["symbol"], p.hit["year"]) for p in passages})
        return real_rank(passages, terms, keyword_only)
    monkeypatch.setattr(library, "_rank", record_rank)
    response = client.get(f"{BASE}/search", params={"q": "2025年研发投入", "year": 2025})
    assert response.status_code == 200
    hits = response.json()["items"]
    assert searches == [{(s, 2025) for s in library.catalog()}]
    assert len({h["url"] for h in hits}) == len(hits) == 5
    assert len({h["symbol"] for h in hits}) >= 2
    for hit in hits:
        assert hit["name"] == library.catalog()[hit["symbol"]]
        assert hit["year"] == 2025 and hit["url"].endswith(f"#page={hit['page']}")
        assert hit["text"] and hit["published"]


def test_library_search_company_alias_and_conflicting_year():
    endpoint = f"{BASE}/search"
    params = {"q": "主要会计数据中的营业收入", "symbol": "贵州茅台", "year": 2025}
    hits = client.get(endpoint, params=params).json()["items"]
    single = client.get(f"{BASE}/600519/search", params={"q": "2025年" + params["q"]}).json()["items"]
    assert [h["url"] for h in hits] == [h["url"] for h in single]
    assert client.get(endpoint, params={**params, "q": "2024年研发投入"}).json() == {"items": []}
    assert client.get(endpoint, params={**params, "q": "unfindablezqx"}).json() == {"items": []}
    assert client.get(endpoint, params={**params, "symbol": "AAPL"}).status_code == 404
    assert client.get(endpoint, params={**params, "q": " "}).status_code == 422
    assert client.get(endpoint, params={**params, "year": "无效"}).status_code == 422


def test_library_search_next_page_recovers_two_research_summary_pages():
    endpoint = f"{BASE}/search"
    params = {"q": "研发投入", "year": 2025}
    first = client.get(endpoint, params={**params, "page": 1}).json()
    second = client.get(endpoint, params={**params, "page": 2}).json()
    assert first["page"] == 1 and first["has_next"]
    assert second["page"] == 2 and second["has_next"]
    assert first["items"] == client.get(endpoint, params=params).json()["items"]
    assert len({hit["url"] for hit in first["items"] + second["items"]}) == 10
    assert [(hit["symbol"], hit["page"]) for hit in second["items"][:2]] == [
        ("600519.SS", 12), ("600887.SS", 25),
    ]


def test_library_search_pagination_bounds():
    endpoint = f"{BASE}/search"
    assert client.get(endpoint, params={"q": "研发投入", "page": 0}).status_code == 422
    assert client.get(endpoint, params={"q": "unfindablezqx", "page": 1}).json() == {
        "items": [], "page": 1, "has_next": False,
    }
    assert client.get(endpoint, params={"q": "研发投入", "page": 10000}).json() == {
        "items": [], "page": 10000, "has_next": False,
    }

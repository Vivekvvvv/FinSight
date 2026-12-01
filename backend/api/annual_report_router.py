from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import StringConstraints

from backend.services import annual_report_library as library

router = APIRouter(prefix="/api/annual-reports", tags=["Annual reports"])
_SEARCH_PAGE_SIZE = 5


@router.get("")
def list_companies():
    return library.catalog_entries()


def _symbol(value: str) -> str:
    symbol = library.resolve_symbol(value)
    if not symbol:
        raise HTTPException(404, "资料库尚未收录该股票")
    return symbol


@router.get("/compare")
def compare_revenue(
    symbol: Annotated[list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]],
                      Query(min_length=2, max_length=4)],
):
    symbols = [library.resolve_symbol(item) or item.upper() for item in symbol]
    if len(set(symbols)) != len(symbols):
        raise HTTPException(422, "请选择不同的股票")
    return library.compare_revenue(symbols)


@router.get("/search")
def search_report_library(
    q: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)],
    symbol: str | None = None, year: int | None = None,
    page: Annotated[int | None, Query(ge=1)] = None,
):
    ticker = _symbol(symbol) if symbol is not None else None
    if page is None:
        return {"items": library.search(ticker, q, year=year)}
    hits = library.search(ticker, q, year=year, limit=_SEARCH_PAGE_SIZE + 1,
                          offset=(page - 1) * _SEARCH_PAGE_SIZE)
    return {"items": hits[:_SEARCH_PAGE_SIZE], "page": page, "has_next": len(hits) > _SEARCH_PAGE_SIZE}


@router.get("/{ticker}")
def annual_report_overview(ticker: str):
    return library.overview(_symbol(ticker))


@router.get("/{ticker}/search")
def search_annual_reports(
    ticker: str, q: str = Query(min_length=1, max_length=160),
    start: date | None = None, end: date | None = None,
    method: Literal["keyword", "hybrid"] = "keyword",
):
    if not q.strip() or (start and end and start > end):
        raise HTTPException(422, "请检查关键词和披露日期范围")
    return {"items": library.search(_symbol(ticker), q, start, end, keyword_only=method == "keyword")}

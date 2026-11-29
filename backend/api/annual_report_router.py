from datetime import date
from typing import Literal

from fastapi import APIRouter, HTTPException, Query

from backend.services import annual_report_library as library

router = APIRouter(prefix="/api/annual-reports", tags=["Annual reports"])


@router.get("")
def list_companies():
    return [{"symbol": symbol, "name": name} for symbol, name in library.catalog().items()]


def _symbol(value: str) -> str:
    symbol = library.resolve_symbol(value)
    if not symbol:
        raise HTTPException(404, "资料库尚未收录该股票")
    return symbol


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

"""固定披露资料库。保留 PDF 物理页号，分析数值均能回到原始资料。"""
from __future__ import annotations

import gzip
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import lru_cache
from math import log1p
from pathlib import Path

from backend.rag.embedder import EmbeddingService


_ROOT = Path(__file__).resolve().parents[1] / "resources" / "annual_reports"


@lru_cache(maxsize=1)
def catalog_entries() -> list[dict]:
    records = json.loads((_ROOT / "catalog.json").read_text(encoding="utf-8"))
    return [{"symbol": item["symbol"], "name": item["name"],
             "years": sorted({r["year"] for r in item["reports"]}, reverse=True)} for item in records]


@lru_cache(maxsize=1)
def catalog() -> dict[str, str]:
    return {item["symbol"]: item["name"] for item in catalog_entries()}


def resolve_symbol(value: str) -> str | None:
    key = value.strip().upper()
    for symbol, name in catalog().items():
        code = symbol.split(".")[0]
        if key in (symbol, code, code + ".SH", name):
            return symbol
    return None


@lru_cache(maxsize=5)
def _archive(symbol: str) -> dict:
    if symbol not in catalog():
        raise KeyError(symbol)
    with gzip.open(_ROOT / f"{symbol[:6]}.json.gz", "rt", encoding="utf-8") as src:
        return json.load(src)


def _filings(symbol: str) -> list[dict]:
    filings = []
    for report in reversed(_archive(symbol)["reports"]):
        row = report["revenue"]
        current, prior = Decimal(row["current"]), Decimal(row["prior"])
        growth = (current - prior) * 100 / prior if prior else None
        filings.append({
            "year": report["year"], "published": report["published"], "title": report["title"],
            "url": report["url"], "page_count": len(report["pages"]),
            "revenue": {**row, "growth_pct": round(float(growth), 2) if growth is not None else None},
        })
    return filings


def compare_revenue(symbols: list[str]) -> dict:
    companies = []
    years = set()
    baseline_by_year = {}
    for symbol in symbols:
        name = catalog().get(symbol)
        reports = _filings(symbol) if name else []
        for report in reports:
            year = report["year"]
            years.add(year)
            growth = report["revenue"]["growth_pct"]
            if not companies:
                baseline_by_year[year] = growth
            baseline = baseline_by_year.get(year)
            # 与页面展示的两位小数同比一致，差额单位为百分点。
            report["gap_pp"] = (round(growth - baseline, 2)
                                if growth is not None and baseline is not None else None)
        companies.append({"symbol": symbol, "name": name, "reports": reports})
    return {"years": sorted(years, reverse=True), "companies": companies}


def overview(symbol: str) -> dict:
    archive = _archive(symbol)
    closes = [Decimal(value) for _, value in archive["history"]["closes"]]
    series = []
    for index, (day, value) in enumerate(archive["history"]["closes"]):
        window = closes[max(0, index - 19):index + 1]
        average = float(sum(window) / 20) if len(window) == 20 else None
        series.append({"date": day, "close": float(value), "ma20": average})
    return {"symbol": symbol, "name": archive["name"], "reports": _filings(symbol),
            "prices": series, "price_source": archive["history"]["url"]}


def _terms(text: str) -> str:
    # 哈希编码器按空格分词。中文用相邻双字，避免把一整句当成单个词。
    tokens = []
    for run in re.findall(r"[\u3400-\u9fff]+|[a-zA-Z0-9]+", text.lower()):
        if len(run) > 1 and "\u3400" <= run[0] <= "\u9fff":
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
        else:
            tokens.append(run)
    return " ".join(tokens)


@dataclass
class _Passage:
    hit: dict
    frequencies: Counter[str]
    length: int
    vector: list[float]


@lru_cache(maxsize=1)
def _encoder() -> EmbeddingService:
    return EmbeddingService(force_backend="hash")


def _page_chunks(text: str):
    # 优先在表格行末分段，保留 90 个字符的上下文；长行在 700 字处截断。
    start = 0
    while start < len(text):
        stop = min(start + 700, len(text))
        if stop < len(text):
            newline = text.rfind("\n", start + 350, stop)
            if newline != -1:
                stop = newline + 1
        yield text[start:stop].strip()
        if stop == len(text):
            break
        start = stop - 90


@lru_cache(maxsize=10)
def _report_index(symbol: str, year: int) -> list[_Passage]:
    report = next(item for item in _archive(symbol)["reports"] if item["year"] == year)
    passages = []
    for page, text in enumerate(report["pages"], 1):
        for chunk in _page_chunks(text):
            terms = _terms(chunk)
            if not terms:
                continue
            tokens = terms.split()
            vector, _ = _encoder().encode_single(terms)
            hit = {"symbol": symbol, "name": catalog()[symbol],
                   "year": year, "published": report["published"], "title": report["title"],
                   "page": page, "url": f"{report['url']}#page={page}", "text": chunk}
            passages.append(_Passage(hit, Counter(tokens), len(tokens), vector))
    return passages


def _rank(passages: list[_Passage], terms: str, keyword_only: bool) -> list[int]:
    # 同一批候选片段分别计算 BM25 与单位哈希向量点积。先按词项匹配限定候选，
    # 避免纯哈希碰撞把完全不相关的页面带回。两路按 RRF(k=60) 融合。
    count = len(passages)
    avg_length = sum(p.length for p in passages) / count
    scores = [0.0] * count
    for token in dict.fromkeys(terms.split()):
        frequencies = [p.frequencies[token] for p in passages]
        matched = sum(freq > 0 for freq in frequencies)
        if not matched:
            continue
        weight = log1p((count - matched + 0.5) / (matched + 0.5))
        for i, freq in enumerate(frequencies):
            if freq:
                norm = 1.2 * (0.25 + 0.75 * passages[i].length / avg_length)
                scores[i] += weight * (freq * 2.2) / (freq + norm)
    ranked = sorted((i for i in range(count) if scores[i]), key=scores.__getitem__, reverse=True)
    if keyword_only or not ranked:
        return ranked
    vector, _ = _encoder().encode_single(terms)
    dense = sorted(ranked, key=lambda i: sum(x * y for x, y in zip(vector, passages[i].vector)), reverse=True)
    fused = {i: 1 / (60 + rank) for rank, i in enumerate(dense, 1)}
    for rank, i in enumerate(ranked, 1):
        fused[i] += 1 / (60 + rank)
    return sorted(ranked, key=fused.__getitem__, reverse=True)


def search(symbol: str | None, query: str, start: date | None = None, end: date | None = None,
           *, year: int | None = None, keyword_only: bool = True, limit: int = 5,
           offset: int = 0) -> list[dict]:
    text = query.strip()
    if symbol is not None:
        text = text.replace(catalog()[symbol], "").replace(symbol[:6], "")
    year_pattern = r"(?<!\d)(20\d{2})(?!\d)(?:年年度报告|年度报告|年报|年度|年)?"
    requested_years = set(re.findall(year_pattern, text))
    text = re.sub(year_pattern, " ", text).strip()
    terms = _terms(text)
    if not terms:
        return []
    passages = []
    for ticker in ([symbol] if symbol is not None else catalog()):
        for report in _archive(ticker)["reports"]:
            fiscal_year = report["year"]
            if (year is not None and year != fiscal_year) or (requested_years and str(fiscal_year) not in requested_years):
                continue
            if (start and report["published"] < start.isoformat()) or (end and report["published"] > end.isoformat()):
                continue
            passages.extend(_report_index(ticker, fiscal_year))
    if not passages:
        return []
    if len(terms) == 1 and "\u3400" <= terms <= "\u9fff":
        ranked = sorted((i for i, p in enumerate(passages) if terms in p.hit["text"]),
                        key=lambda i: passages[i].hit["text"].count(terms), reverse=True)
    else:
        ranked = _rank(passages, terms, keyword_only)
    results = []
    seen = set()
    for index in ranked:
        hit = passages[index].hit
        key = hit["url"]
        if key in seen:
            continue
        seen.add(key)
        if len(seen) <= offset:
            continue
        results.append(hit)
        if len(results) == limit:
            break
    return results

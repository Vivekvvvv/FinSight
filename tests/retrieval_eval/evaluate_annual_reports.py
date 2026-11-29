"""离线比较同一披露资料库的 BM25 与 BM25 + 哈希向量 RRF。"""
from __future__ import annotations

import argparse
import json
import re
import statistics
from math import ceil
from pathlib import Path
from time import perf_counter

from run_retrieval_eval import compute_mrr, compute_recall_at_k

from backend.services.annual_report_library import _archive, _report_index, catalog_entries, search

QUESTIONS = Path(__file__).with_name("annual_report_questions.json")
CROSS_QUESTIONS = Path(__file__).with_name("annual_report_cross_company.json")


def evaluate(questions: Path = QUESTIONS, *, cross_company: bool = False) -> dict:
    cases = json.loads(questions.read_text(encoding="utf-8-sig"))
    if not isinstance(cases, list) or not cases:
        raise ValueError("题单必须是至少包含一题的 JSON 数组")
    started = perf_counter()
    for number, case in enumerate(cases, 1):
        if not isinstance(case, dict) or not isinstance(case.get("query"), str) or not case["query"].strip():
            raise ValueError(f"第 {number} 题缺少查询文本")
        if cross_company and (not isinstance(case.get("gold"), list) or not case["gold"]):
            raise ValueError(f"第 {number} 题至少需要一条证据页")
    if cross_company:
        tested_years = {case["year"] for case in cases}
        for entry in catalog_entries():
            for year in tested_years.intersection(entry["years"]):
                _report_index(entry["symbol"], year)
    for case in cases:
        year = case["year"]
        for gold in (case["gold"] if cross_company else [case]):
            symbol = gold["symbol"]
            report = next(r for r in _archive(symbol)["reports"] if r["year"] == year)
            if not 1 <= gold["page"] <= len(report["pages"]):
                raise ValueError(f"页码越界: {gold}")
            page = report["pages"][gold["page"] - 1]
            anchor = re.sub(r"\s+", "", gold["anchor"])
            if not anchor or anchor not in re.sub(r"\s+", "", page):
                raise ValueError(f"证据页或锚点不匹配: {gold}")
            _report_index(symbol, year)
    output = {"cases": len(cases), "index_and_anchor_check_seconds": round(perf_counter() - started, 3)}
    for method in (("keyword",) if cross_company else ("keyword", "hybrid")):
        recalls, reciprocal_ranks, times, failures = [], [], [], []
        for case in cases:
            started = perf_counter()
            hits = search(None if cross_company else case["symbol"], case["query"], year=case["year"] if cross_company else None,
                          keyword_only=method == "keyword")
            times.append((perf_counter() - started) * 1000)
            pages = [f"{h['symbol']}/{h['year']}/{h['page']}" for h in hits]
            expected = [f"{g['symbol']}/{case['year']}/{g['page']}" for g in (case["gold"] if cross_company else [case])]
            recalls.append(compute_recall_at_k(expected, pages))
            reciprocal_ranks.append(compute_mrr(expected, pages))
            if recalls[-1] < 1:
                failures.append({"query": case["query"], "expected": expected, "returned": pages})
        output[method] = {
            "hits": sum(r > 0 for r in recalls), "recall_at_5": round(statistics.mean(recalls), 4),
            "mrr_at_5": round(statistics.mean(reciprocal_ranks), 4),
            "mean_ms": round(statistics.mean(times), 2),
            "p95_ms": round(sorted(times)[ceil(0.95 * len(times)) - 1], 2), "failures": failures,
        }
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cross-company", action="store_true")
    parser.add_argument("--questions", type=Path, help="使用同一格式的外部复标题单")
    args = parser.parse_args()
    questions = args.questions or (CROSS_QUESTIONS if args.cross_company else QUESTIONS)
    print(json.dumps(evaluate(questions, cross_company=args.cross_company), ensure_ascii=False, indent=2))

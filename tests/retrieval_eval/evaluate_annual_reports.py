"""离线比较同一披露资料库的 BM25 与 BM25 + 哈希向量 RRF。"""
from __future__ import annotations

import json
import re
import statistics
from math import ceil
from pathlib import Path
from time import perf_counter

from run_retrieval_eval import compute_mrr, compute_recall_at_k

from backend.services.annual_report_library import _archive, _report_index, search

QUESTIONS = Path(__file__).with_name("annual_report_questions.json")


def evaluate() -> dict:
    cases = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    started = perf_counter()
    for case in cases:
        symbol, year = case["symbol"], case["year"]
        report = next(r for r in _archive(symbol)["reports"] if r["year"] == year)
        page = report["pages"][case["page"] - 1]
        if case["anchor"] not in re.sub(r"\s+", "", page):
            raise ValueError(f"证据页或锚点不匹配: {case}")
        _report_index(symbol, year)
    output = {"cases": len(cases), "index_and_anchor_check_seconds": round(perf_counter() - started, 3)}
    for method in ("keyword", "hybrid"):
        recalls, reciprocal_ranks, times, failures = [], [], [], []
        for case in cases:
            started = perf_counter()
            hits = search(case["symbol"], case["query"], keyword_only=method == "keyword")
            times.append((perf_counter() - started) * 1000)
            pages = [f"{h['year']}/{h['page']}" for h in hits]
            expected = [f"{case['year']}/{case['page']}"]
            recalls.append(compute_recall_at_k(expected, pages))
            reciprocal_ranks.append(compute_mrr(expected, pages))
            if not recalls[-1]:
                failures.append({"symbol": case["symbol"], "query": case["query"],
                                 "expected": expected[0], "returned": pages})
        output[method] = {
            "hits": int(sum(recalls)), "recall_at_5": round(statistics.mean(recalls), 4),
            "mrr_at_5": round(statistics.mean(reciprocal_ranks), 4),
            "mean_ms": round(statistics.mean(times), 2),
            "p95_ms": round(sorted(times)[ceil(0.95 * len(times)) - 1], 2), "failures": failures,
        }
    return output


if __name__ == "__main__":
    print(json.dumps(evaluate(), ensure_ascii=False, indent=2))

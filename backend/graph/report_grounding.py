"""Grounding helpers extracted from report_builder.py."""

import re
from typing import Any

from backend.graph.report_text_tools import _safe_str
from backend.tools._item import iter_dict_items


_NUMERIC_CLAIM = re.compile(
    r"(?<![\d.,+\-−])(?P<value>[+\-−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"[^\S\n]*(?P<unit>万亿美元|亿美元|万亿元|亿元|万元|亿股|万股|美元|亿|万|元|股|点|%|倍|bps?(?![a-z])|x(?![a-z]))",
    flags=re.IGNORECASE,
)
_EVENT_CLAIM = re.compile(
    r"(?P<period>20\d{2}[^\S\n]*(?:年|Q[1-4]))[^\n。；;！？!?]{0,16}"
    r"(?P<event>发布|推出|上线|发售|量产|并购|收购|拆分)",
    flags=re.IGNORECASE,
)
_GROUNDING_CLAIM_PATTERNS = (_NUMERIC_CLAIM, _EVENT_CLAIM)


def _normalize_for_grounding(value: Any) -> str:
    return _safe_str(value).lower()


def _numeric_key(match: re.Match[str]) -> tuple[str, str]:
    value = match["value"].replace(",", "").replace("−", "-").lstrip("+")
    if "." in value:
        value = value.rstrip("0").rstrip(".")
    unit = match["unit"].lower()
    return value, {"bps": "bp", "x": "倍"}.get(unit, unit)


def _event_key(match: re.Match[str]) -> tuple[str, str]:
    return re.sub(r"\s+", "", match["period"]).lower(), match["event"]


def _extract_grounding_claims(text: str, *, max_claims: int = 80) -> list[str]:
    raw = _safe_str(text).strip()
    if not raw:
        return []

    claims: list[str] = []
    seen: set[str | tuple[str, str]] = set()
    for pattern in _GROUNDING_CLAIM_PATTERNS:
        for match in pattern.finditer(raw):
            claim = _safe_str(match.group(0)).strip()
            if not claim:
                continue
            key = _numeric_key(match) if pattern is _NUMERIC_CLAIM else _normalize_for_grounding(claim)
            if not key or key in seen:
                continue
            seen.add(key)
            claims.append(claim)
            if len(claims) >= max_claims:
                return claims
    return claims


def _unavailable(item: Any) -> bool:
    return isinstance(item, dict) and (
        item.get("success") is False
        or item.get("skipped") is True
        or bool(item.get("error"))
        or str(item.get("status") or "").strip().lower() in {"error", "failed", "unavailable", "skipped", "not_run"}
    )


def _build_grounding_corpus(
    *,
    citations: list[dict[str, Any]],
    agent_summaries: list[dict[str, Any]] | dict[str, str],
    step_results: dict[str, Any],
) -> str:
    parts: list[str] = []

    for citation in iter_dict_items(citations):
        if _unavailable(citation):
            continue
        parts.extend([
            _safe_str(citation.get("title")),
            _safe_str(citation.get("snippet")),
        ])

    # agent_summaries may be list[dict] (from _agent_summaries_from_steps) or dict[str, str]
    if isinstance(agent_summaries, list):
        for item in agent_summaries:
            if isinstance(item, dict):
                if not _unavailable(item):
                    parts.append(_safe_str(item.get("summary", "")))
            else:
                parts.append(_safe_str(item))
    elif isinstance(agent_summaries, dict):
        for _, summary in agent_summaries.items():
            parts.append(_safe_str(summary))

    for _, item in (step_results or {}).items():
        if not isinstance(item, dict) or _unavailable(item):
            continue
        output = item.get("output")
        if isinstance(output, dict):
            if _unavailable(output):
                continue
            parts.append(_safe_str(output.get("summary")))
            parts.append(_safe_str(output.get("analysis")))
            parts.append(_safe_str(output.get("text")))
            evidence = output.get("evidence")
            if isinstance(evidence, list):
                for ev in iter_dict_items(evidence[:12]):
                    if _unavailable(ev):
                        continue
                    parts.extend([
                        _safe_str(ev.get("title")),
                        _safe_str(ev.get("snippet")),
                        _safe_str(ev.get("text")),
                    ])
        else:
            parts.append(_safe_str(output))

    return "\n".join([p for p in parts if p])

def _is_claim_grounded(
    claim: str, normalized_corpus: str, *,
    numeric_evidence: set[tuple[str, str]] | None = None,
    event_evidence: set[tuple[str, str]] | None = None,
) -> bool:
    normalized_claim = _normalize_for_grounding(claim)
    if not normalized_claim or not normalized_corpus:
        return False

    event_claim = _EVENT_CLAIM.fullmatch(claim)
    if event_claim is not None:
        if event_evidence is None:
            event_evidence = {_event_key(match) for match in _EVENT_CLAIM.finditer(normalized_corpus)}
        return _event_key(event_claim) in event_evidence

    numeric_claim = _NUMERIC_CLAIM.search(claim)
    if numeric_claim is not None:
        if numeric_evidence is None:
            numeric_evidence = {_numeric_key(match) for match in _NUMERIC_CLAIM.finditer(normalized_corpus)}
        if _numeric_key(numeric_claim) not in numeric_evidence:
            return False

    number_tokens = re.findall(r"\d+(?:\.\d+)?", claim) if numeric_claim is None else []
    if not number_tokens and numeric_claim is None:
        return False
    # 数字核对必须有数位边界：裸子串会让 claim "12亿美元" 撞上语料
    # "312亿美元"（"12" 是 "312" 的子串），编造数字被误判 grounded。
    if not all(
        re.search(rf"(?<![\d.]){re.escape(num)}(?![\d.])", normalized_corpus)
        for num in number_tokens[:2]
    ):
        return False

    keyword_match = re.search(
        r"(发布|推出|上线|并购|收购|营收|利润|增速|增长|同比|环比|eps|pe|rsi|毛利率|现金流|10-k|10-q|业绩会|电话会)",
        claim,
        flags=re.IGNORECASE,
    )
    if keyword_match:
        keyword = _normalize_for_grounding(keyword_match.group(0))
        if keyword and keyword not in normalized_corpus:
            return False

    return True

def _compute_grounding_stats(
    *,
    generated_text: str,
    citations: list[dict[str, Any]],
    agent_summaries: list[dict[str, Any]] | dict[str, str],
    render_vars: dict[str, Any],
    step_results: dict[str, Any],
) -> dict[str, Any]:
    claims = _extract_grounding_claims(generated_text)
    if not claims:
        render_text = "\n".join(
            _safe_str(render_vars.get(key))
            for key in (
                "investment_summary",
                "valuation",
                "analysis",
                "highlights",
                "company_overview",
                "catalysts",
                "risks",
                "summary",
            )
            if _safe_str(render_vars.get(key)).strip()
        )
        claims = _extract_grounding_claims(render_text)

    if not claims:
        return {
            "grounding_rate": None,
            "claim_count": 0,
            "grounded_count": 0,
            "sample_ungrounded_claims": [],
        }

    corpus = _build_grounding_corpus(
        citations=citations,
        agent_summaries=agent_summaries,
        step_results=step_results,
    )
    normalized_corpus = _normalize_for_grounding(corpus)
    numeric_evidence = {_numeric_key(match) for match in _NUMERIC_CLAIM.finditer(normalized_corpus)}
    event_evidence = {_event_key(match) for match in _EVENT_CLAIM.finditer(normalized_corpus)}

    grounded_count = 0
    ungrounded: list[str] = []
    for claim in claims:
        if _is_claim_grounded(claim, normalized_corpus, numeric_evidence=numeric_evidence, event_evidence=event_evidence):
            grounded_count += 1
        elif len(ungrounded) < 5:
            ungrounded.append(claim)

    claim_count = len(claims)
    grounding_rate = grounded_count / claim_count if claim_count > 0 else None

    return {
        "grounding_rate": grounding_rate,
        "claim_count": claim_count,
        "grounded_count": grounded_count,
        "sample_ungrounded_claims": ungrounded,
    }

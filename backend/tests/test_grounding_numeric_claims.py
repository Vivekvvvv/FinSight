import pytest

from backend.graph.report_builder import build_report_payload
from backend.graph.report_grounding import _compute_grounding_stats


@pytest.mark.parametrize(
    "claim, evidence",
    [("12亿美元", "312亿美元"), ("12亿美元", "3.12亿美元"), ("12.5%", "112.5%")],
)
def test_extracted_short_claims_do_not_match_parts_of_other_numbers(claim, evidence):
    stats = _compute_grounding_stats(
        generated_text=f"利润{claim}。", citations=[{"snippet": f"营收{evidence}。"}],
        agent_summaries={}, render_vars={}, step_results={},
    )
    assert stats["claim_count"] == 1
    assert stats["grounded_count"] == 0
    assert stats["grounding_rate"] == 0.0
    assert stats["sample_ungrounded_claims"] == [claim]


@pytest.mark.parametrize("claim", ["12亿美元", "12.5%"])
def test_exact_numeric_evidence_remains_grounded(claim):
    stats = _compute_grounding_stats(
        generated_text=f"营收{claim}。", citations=[{"snippet": f"营收 {claim}。"}],
        agent_summaries={}, render_vars={}, step_results={},
    )
    assert stats["grounding_rate"] == 1.0
    assert stats["sample_ungrounded_claims"] == []


@pytest.mark.parametrize(
    "claim, evidence, grounded",
    [
        ("-12%", "12%", False),
        ("12%", "−12%", False),
        ("-12%", "−12 %", True),
        ("12亿美元", "12%", False),
        ("12亿元", "12亿美元", False),
        ("12亿元", "12亿股", False),
        ("1,234万元", "234万元", False),
        ("1,234万元", "1234 万元", True),
        ("12bps", "12bp", True),
        ("28.5x", "28.5倍", True),
    ],
)
def test_numeric_grounding_checks_signed_value_and_unit(claim, evidence, grounded):
    stats = _compute_grounding_stats(
        generated_text=f"观测值为{claim}。", citations=[{"snippet": f"观测值为{evidence}。"}],
        agent_summaries={}, render_vars={}, step_results={},
    )

    assert stats["claim_count"] == 1
    assert stats["grounding_rate"] == float(grounded)


@pytest.mark.parametrize("citation", [
    {"url": "https://example.test/forecast/12%"},
    {"title": "预测值为12", "snippet": "%是百分号"},
])
def test_grounding_uses_evidence_content_without_joining_fields(citation):
    stats = _compute_grounding_stats(
        generated_text="观测值为12%。", citations=[citation],
        agent_summaries={}, render_vars={}, step_results={},
    )
    assert stats["grounding_rate"] == 0.0


@pytest.mark.parametrize("evidence, expected", [
    ("2026年以12亿元收购。", 0.5),
    ("2027年公布计划。2026年以12亿元收购。", 0.5),
    ("2027Q4以12亿元收购。", 0.5),
    ("2027年以12亿元收购。", 1.0),
])
def test_event_grounding_checks_event_period_even_with_a_matching_amount(evidence, expected):
    stats = _compute_grounding_stats(
        generated_text="公司2027年以12亿元收购。", citations=[{"snippet": evidence}],
        agent_summaries={}, render_vars={}, step_results={},
    )
    assert stats["claim_count"] == 2
    assert stats["grounding_rate"] == expected


def test_numeric_units_can_be_followed_by_chinese_text():
    stats = _compute_grounding_stats(
        generated_text="估值28.5x仍偏高。", citations=[{"snippet": "估值28.5倍。"}],
        agent_summaries={}, render_vars={}, step_results={},
    )
    assert stats["claim_count"] == 1
    assert stats["grounding_rate"] == 1.0


@pytest.mark.parametrize("marker", [
    {"success": False}, {"error": "unavailable"}, {"status": " Failed "}, {"skipped": True},
])
@pytest.mark.parametrize("location", ["citation", "agent_summary", "step", "output", "step_evidence"])
def test_unavailable_inputs_do_not_ground_numeric_claims(marker, location):
    item = {"snippet": "营收增长12%。", "text": "营收增长12%。", "summary": "营收增长12%。"}
    citations = [{**item, **marker}] if location == "citation" else []
    agent_summaries = [{**item, **marker}] if location == "agent_summary" else []
    step_results = {}
    if location == "step":
        step_results["fetch"] = {"output": item, **marker}
    elif location == "output":
        step_results["fetch"] = {"output": {**item, **marker}}
    elif location == "step_evidence":
        step_results["fetch"] = {"output": {"evidence": [{**item, **marker}]}}

    stats = _compute_grounding_stats(
        generated_text="营收增长12%。", citations=citations,
        agent_summaries=agent_summaries, render_vars={}, step_results=step_results,
    )
    assert stats["claim_count"] == 1
    assert stats["grounding_rate"] == 0.0


def test_unavailable_evidence_does_not_discard_valid_evidence_from_other_steps():
    stats = _compute_grounding_stats(
        generated_text="营收增长12%。", citations=[], agent_summaries={}, render_vars={},
        step_results={
            "failed": {"output": {"success": False, "summary": "营收增长9%。"}},
            "observed": {"output": {"fallback_used": True, "evidence": [{"text": "营收增长12%。"}]}},
        },
    )
    assert stats["grounding_rate"] == 1.0


@pytest.mark.parametrize("location", ["evidence_pool", "step", "output", "agent_evidence"])
def test_report_payload_preserves_evidence_availability(location):
    unavailable = {"title": "Unavailable result", "snippet": "营收增长12%。", "success": False}
    evidence_pool = [
        {"title": "Observed result", "url": "https://example.com/observed", "snippet": "利润增长9%。"}
    ]
    output = {}
    step = {"output": output}
    if location == "evidence_pool":
        evidence_pool.append({**unavailable, "url": "https://example.com/unavailable"})
    elif location == "step":
        step["success"] = False
        output["summary"] = unavailable["snippet"]
    elif location == "output":
        output.update(success=False, summary=unavailable["snippet"])
    else:
        output["evidence"] = [unavailable]

    report = build_report_payload(
        state={
            "output_mode": "investment_report",
            "subject": {"subject_type": "company", "tickers": ["AAPL"]},
            "policy": {"allowed_agents": ["price_agent"]},
            "plan_ir": {"steps": [{"kind": "agent", "id": "fetch", "name": "price_agent"}]},
            "artifacts": {
                "draft_markdown": "## AAPL\n\n营收增长12%，利润增长9%。",
                "render_vars": {"investment_summary": "营收增长12%，利润增长9%。"},
                "evidence_pool": evidence_pool,
                "step_results": {"fetch": step},
            },
        },
        query="分析 AAPL",
        thread_id="unavailable-evidence",
    )

    grounding = report["meta"]["grounding"]
    assert grounding["sample_ungrounded_claims"] == ["12%"]
    assert grounding["grounded_count"] == 1
    assert [citation["title"] for citation in report["citations"]] == ["Observed result"]

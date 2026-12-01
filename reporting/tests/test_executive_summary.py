from datetime import datetime
from decimal import Decimal

from reporting.executive_summary import build_executive_summary
from reporting.models import (
    BranchKPIs,
    BranchReportData,
    ReportingPeriod,
    ReportDataStatus,
)


def create_report(status="complete"):
    period = ReportingPeriod(
        start=datetime(2026, 1, 1),
        end=datetime(2026, 2, 1),
    )

    data_status = ReportDataStatus(
        is_complete=(status == "complete"),
        status=status,
        missing_sources=(
            ("returns",) if status == "partial"
            else ("sales",) if status == "unavailable"
            else ()
        ),
    )

    kpis = BranchKPIs(
        branch_id=1,
        gross_sales=Decimal("1000"),
        discounts=Decimal("100"),
        net_revenue=Decimal("850"),
        units=20,
        transactions=10,
        cogs=Decimal("500"),
        gross_profit=Decimal("350"),
        average_transaction_value=Decimal("85"),
    )

    return BranchReportData(
        branch_id=1,
        period=period,
        sales_lines=[],
        returns=[],
        products=[],
        data_status=data_status,
        kpis=kpis,
    )


def test_executive_summary_complete_report():
    summary = build_executive_summary(create_report("complete"))

    assert summary["status"] == "complete"
    assert summary["headline_metrics"]["net_revenue"] == "850"
    assert "All required data sources are available." in summary["insights"]


def test_executive_summary_partial_report():
    summary = build_executive_summary(create_report("partial"))

    assert summary["status"] == "partial"
    assert summary["missing_sources"] == ["returns"]
    assert "The report contains partial data." in summary["insights"]


def test_executive_summary_unavailable_report():
    summary = build_executive_summary(create_report("unavailable"))

    assert summary["status"] == "unavailable"
    assert "Sales data is unavailable." in summary["insights"]


def test_executive_summary_ai_verified_and_fallback_on_hallucination_or_failure():
    report = create_report("complete")

    # 1. AI uses only real KPI numbers -> accepted
    good = build_executive_summary(
        report,
        ai_generator=lambda _ctx: "Branch 1 achieved Net Revenue of 850.00 across 10 transactions with Gross Profit 350.00.",
    )
    assert good["summary_source"] == "ai_verified"
    assert "850.00" in good["narrative_text"]

    # 2. AI hallucinates a number (99999) not in KPIs -> falls back to fixed template (Story 6 AC 5)
    hallucinated = build_executive_summary(
        report,
        ai_generator=lambda _ctx: "Branch 1 made 99999 in profit!",
    )
    assert hallucinated["summary_source"] == "fixed_template_fallback"
    assert "Gross Sales 1000" in hallucinated["narrative_text"]

    # 3. AI raises exception -> falls back to fixed template (Task C10 & C15)
    def failing_ai(_ctx):
        raise RuntimeError("LLM timeout")

    failed = build_executive_summary(report, ai_generator=failing_ai)
    assert failed["summary_source"] == "fixed_template_fallback"
    assert "Net Revenue 850" in failed["narrative_text"]
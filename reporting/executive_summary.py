import re
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from reporting.models import BranchReportData


def _allowed_kpi_numbers(report: BranchReportData) -> set[Decimal]:
    """Collects all authoritative KPI figures so AI claims can be verified (Story 6 AC 5)."""
    allowed: set[Decimal] = {Decimal(report.branch_id)}
    kpis = report.kpis
    if kpis is None:
        return allowed
    for val in (
        kpis.gross_sales,
        kpis.discounts,
        kpis.refunds,
        kpis.net_revenue,
        kpis.units,
        kpis.net_units,
        kpis.transactions,
        kpis.cogs,
        kpis.gross_profit,
        kpis.average_transaction_value,
    ):
        if val is not None:
            dec = Decimal(str(val))
            allowed.add(dec)
            allowed.add(dec.quantize(Decimal("0.01")))
    return allowed


def _ai_text_uses_only_kpi_numbers(text: str, allowed: set[Decimal]) -> bool:
    """Returns True iff every numeric claim in `text` appears in `allowed` KPI numbers."""
    if not text or not text.strip():
        return False
    # Strip ISO dates/times before extracting standalone numbers
    scrubbed = re.sub(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?", "", text)
    tokens = re.findall(r"(?<![A-Za-z_])-?\d+(?:,\d{3})*(?:\.\d+)?", scrubbed)
    for tok in tokens:
        try:
            num = Decimal(tok.replace(",", ""))
        except InvalidOperation:
            return False
        if num not in allowed and num.quantize(Decimal("0.01")) not in allowed:
            return False
    return True


def _render_fixed_template(report: BranchReportData, headline_metrics: dict[str, Any]) -> str:
    """Deterministic fixed-template executive summary using only validated KPI values (Task C10)."""
    status = report.data_status
    prefix = f"[PARTIAL - cutoff {status.cutoff_time.isoformat()}] " if status.status == "partial" and status.cutoff_time else (
        "[PARTIAL] " if status.status == "partial" else "[UNAVAILABLE] " if status.status == "unavailable" else ""
    )
    gs = headline_metrics["gross_sales"] if headline_metrics["gross_sales"] is not None else "N/A"
    nr = headline_metrics["net_revenue"] if headline_metrics["net_revenue"] is not None else "N/A"
    gp = headline_metrics["gross_profit"] if headline_metrics["gross_profit"] is not None else "N/A"
    units = headline_metrics["units_sold"] if headline_metrics["units_sold"] is not None else "N/A"
    txns = headline_metrics["transactions"] if headline_metrics["transactions"] is not None else "N/A"
    atv = headline_metrics["average_transaction_value"] if headline_metrics["average_transaction_value"] is not None else "N/A"
    return (
        f"{prefix}Branch {report.branch_id} summary ({report.period.start.isoformat()} to {report.period.end.isoformat()}): "
        f"Gross Sales {gs}, Net Revenue {nr}, Gross Profit {gp}, Units {units}, Transactions {txns}, ATV {atv}."
    )


def build_executive_summary(
    report: BranchReportData,
    *,
    ai_generator: Callable[[dict[str, Any]], str] | None = None,
) -> dict[str, Any]:
    kpis = report.kpis
    status = report.data_status

    headline_metrics = {
        "gross_sales": (
            str(kpis.gross_sales)
            if kpis and kpis.gross_sales is not None
            else None
        ),
        "discounts": (
            str(kpis.discounts)
            if kpis and kpis.discounts is not None
            else None
        ),
        "net_revenue": (
            str(kpis.net_revenue)
            if kpis and kpis.net_revenue is not None
            else None
        ),
        "units_sold": kpis.units if kpis else None,
        "transactions": kpis.transactions if kpis else None,
        "average_transaction_value": (
            str(kpis.average_transaction_value)
            if kpis and kpis.average_transaction_value is not None
            else None
        ),
        "gross_profit": (
            str(kpis.gross_profit)
            if kpis and kpis.gross_profit is not None
            else None
        ),
    }

    insights = []

    if status.status == "complete":
        insights.append("All required data sources are available.")
    elif status.status == "partial":
        insights.append("The report contains partial data.")

    if status.status == "unavailable":
        insights.append("Sales data is unavailable.")
    elif status.missing_sources:
        insights.append(
            "Missing sources: " + ", ".join(status.missing_sources)
        )

    if kpis and kpis.net_revenue is not None and kpis.gross_profit is not None:
        if kpis.gross_profit > 0:
            insights.append("The branch achieved a positive gross profit.")
        elif kpis.gross_profit < 0:
            insights.append("The branch recorded a gross loss.")
        else:
            insights.append("The branch broke even.")

    fixed_text = _render_fixed_template(report, headline_metrics)
    narrative_text = fixed_text
    summary_source = "fixed_template"

    if ai_generator is not None:
        try:
            candidate_text = ai_generator({
                "branch_id": report.branch_id,
                "status": status.status,
                "headline_metrics": headline_metrics,
            })
            allowed = _allowed_kpi_numbers(report)
            if _ai_text_uses_only_kpi_numbers(candidate_text, allowed):
                narrative_text = candidate_text.strip()
                summary_source = "ai_verified"
            else:
                narrative_text = fixed_text
                summary_source = "fixed_template_fallback"
        except Exception:
            narrative_text = fixed_text
            summary_source = "fixed_template_fallback"

    return {
        "branch_id": report.branch_id,
        "reporting_period": {
            "start": report.period.start.isoformat(),
            "end": report.period.end.isoformat(),
        },
        "status": status.status,
        "cutoff_time": status.cutoff_time.isoformat() if status.cutoff_time else None,
        "headline_metrics": headline_metrics,
        "insights": insights,
        "missing_sources": list(status.missing_sources),
        "narrative_text": narrative_text,
        "summary_source": summary_source,
    }
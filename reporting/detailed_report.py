
from typing import Any
from decimal import Decimal

from reporting.models import BranchReportData


def build_detailed_report(
    report: BranchReportData,
) -> dict[str, Any]:
    """
    Build a detailed, structured report for a branch with traceable source rows (Task C8).
    """
    product_names = {
        int(p["product_id"]): str(p.get("product_name", f"Product {p['product_id']}"))
        for p in report.products
        if "product_id" in p
    }

    traceable_rows = [
        {
            "transaction_id": row["transaction_id"],
            "date": str(row.get("date", "")),
            "time": str(row["time"]) if row.get("time") is not None else None,
            "product_id": row["product_id"],
            "product_name": row.get("product_name") or product_names.get(int(row["product_id"]), f"Product {row['product_id']}"),
            "quantity": int(row["quantity"]),
            "unit_price": str(Decimal(str(row["unit_price"])).quantize(Decimal("0.01"))),
            "discount_amount": str(Decimal(str(row.get("discount_amount", 0))).quantize(Decimal("0.01"))),
            "total_amount": str(Decimal(str(row["total_amount"])).quantize(Decimal("0.01"))),
            "offer_id": str(row["offer_id"]) if row.get("offer_id") is not None else None,
        }
        for row in report.sales_lines
    ]

    offers_summary = {
        "offers": [
            {
                "offer_id": offer.offer_id,
                "version": offer.version,
                "redemptions": offer.redemptions,
                "returns": offer.returns,
                "receipts": offer.receipts,
                "discount_amount": str(offer.discount_amount),
            }
            for offer in report.offers
        ],
        "totals": {
            "offers_count": len(report.offers),
            "redemptions": sum(
                offer.redemptions for offer in report.offers
            ),
            "returns": sum(
                offer.returns for offer in report.offers
            ),
            "receipts": sum(
                offer.receipts for offer in report.offers
            ),
            "discount_amount": str(
                sum(
                    (
                        offer.discount_amount
                        for offer in report.offers
                    ),
                    Decimal("0.00"),
                )
            ),
        },
    }

    status_label = (
        "PARTIAL"
        if report.data_status.status == "partial"
        else "UNAVAILABLE"
        if report.data_status.status == "unavailable"
        else "COMPLETE"
    )

    return {
        "branch_id": report.branch_id,
        "run_id": report.run_id,
        "report_type": report.report_type,
        "snapshot_ref": report.snapshot_ref,
        "query_version": report.query_version,

        "reporting_period": {
            "start": report.period.start.isoformat(),
            "end": report.period.end.isoformat(),
        },

        "report_status": {
            "status": report.data_status.status,
            "label": status_label,
            "is_complete": report.data_status.is_complete,
            "missing_sources": list(
                report.data_status.missing_sources
            ),
            "cutoff_time": (
                report.data_status.cutoff_time.isoformat()
                if report.data_status.cutoff_time
                else None
            ),
        },

        "sales_summary": {
            "gross_sales": (
                str(report.kpis.gross_sales)
                if report.kpis and report.kpis.gross_sales is not None
                else None
            ),
            "discounts": (
                str(report.kpis.discounts)
                if report.kpis and report.kpis.discounts is not None
                else None
            ),
            "refunds": (
                str(report.kpis.refunds)
                if report.kpis and report.kpis.refunds is not None
                else None
            ),
            "net_revenue": (
                str(report.kpis.net_revenue)
                if report.kpis and report.kpis.net_revenue is not None
                else None
            ),
            "units_sold": (
                report.kpis.units
                if report.kpis
                else None
            ),
            "net_units": (
                report.kpis.net_units
                if report.kpis
                else None
            ),
            "transactions": (
                report.kpis.transactions
                if report.kpis
                else None
            ),
            "average_transaction_value": (
                str(report.kpis.average_transaction_value)
                if report.kpis and report.kpis.average_transaction_value is not None
                else None
            ),
        },

        "profitability": {
            "cogs": (
                str(report.kpis.cogs)
                if report.kpis and report.kpis.cogs is not None
                else None
            ),
            "gross_profit": (
                str(report.kpis.gross_profit)
                if report.kpis and report.kpis.gross_profit is not None
                else None
            ),
        },

        "rows": traceable_rows,
        "offers_summary": offers_summary,
        "restock_summary": report.restock_section,

        "source_data": {
            "sales_lines_count": len(report.sales_lines),
            "returns_count": len(report.returns),
            "products_count": len(report.products),
            "offers_count": len(report.offers),
        },
    }

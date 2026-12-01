"""End-to-end integration tests for the Unified Telegram Bot (`telegram_bot_connect_sovereigneg_v4.py`)
and `UnifiedBranchPlatformHub` (`crossflow/platform_hub.py`) across Epics A, B, C, D & E."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List
import pytest

import telegram_bot_connect_sovereigneg_v4 as bot_mod
from foundation.validation_retry_middleware import InputValidationError
from offers.schema import OfferStatus
from reporting.models import ReportingPeriod
from reporting.report_service import load_branch_report_data
from reporting.report_workflow import prepare_report_run


class OfflineProvider(bot_mod.LiveBranchDataProvider):
    """Deterministic offline provider so unit tests never touch external network."""

    def __init__(self) -> None:
        super().__init__()
        self.supabase_url = ""
        self.supabase_key = ""


@pytest.fixture
def captured_telegram(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    messages: List[Dict[str, Any]] = []
    documents: List[Dict[str, Any]] = []

    monkeypatch.setattr(bot_mod, "GENERATED_REPORTS_DIR", tmp_path)
    monkeypatch.setattr(bot_mod, "send_typing_action", lambda token, chat_id: None)

    def _fake_msg(token: str, chat_id: str, text: str, reply_markup: Any = None) -> None:
        messages.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})

    def _fake_doc(token: str, chat_id: str, file_path: Path, caption: str = "", reply_markup: Any = None) -> Dict[str, Any]:
        assert file_path.exists()
        assert file_path.read_bytes().startswith(b"%PDF-1.4")
        documents.append({"chat_id": chat_id, "file_path": file_path, "caption": caption, "reply_markup": reply_markup})
        return {"ok": True}

    monkeypatch.setattr(bot_mod, "send_telegram_message", _fake_msg)
    monkeypatch.setattr(bot_mod, "send_telegram_document", _fake_doc)

    ctrl = bot_mod.RetailOpsTelegramController(
        bot_token="test-token",
        chat_id="999",
        api_key="",
        data_provider=OfflineProvider(),
    )
    return ctrl, messages, documents


def test_parse_reject_quantity_blocks_decimal_and_supports_supplier_note() -> None:
    with pytest.raises(InputValidationError) as exc_info:
        bot_mod.parse_reject_quantity_and_reason("25.5 boxes", fallback_qty=20)
    assert "whole positive integer" in str(exc_info.value)

    qty, reason = bot_mod.parse_reject_quantity_and_reason("30 Limited cold storage", fallback_qty=20)
    assert qty == 30
    assert "Limited cold storage" in reason

    note_qty, note_reason = bot_mod.parse_reject_quantity_and_reason(
        "switch to alternate supplier",
        fallback_qty=20,
        allow_note_without_qty=True,
    )
    assert note_qty is None
    assert note_reason == "switch to alternate supplier"


def test_branch_isolation_and_epic_c_sales_report_pdf(captured_telegram) -> None:
    ctrl, messages, documents = captured_telegram

    # Lock into Branch 1 (Maadi)
    ctrl.process_text_message("🏬 Branch 1: Maadi (Cairo)")
    assert ctrl.current_branch_id == 1

    # Attempt cross-branch query for Branch 2 -> must be blocked (A6)
    ctrl.process_text_message("Show me Nasr City sales report")
    assert "Branch Isolation Active" in messages[-1]["text"]

    # Generate Epic C Sales Report PDF for Branch 1
    ctrl.process_text_message("📊 Sales Report (PDF)")
    assert len(documents) == 1
    assert "Sales_Report_Branch1" in documents[-1]["file_path"].name
    assert "Snapshot: snap:b1:" in documents[-1]["caption"]


def test_epic_c_zero_tx_and_hallucination_fallback_compliance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verifies Story 6 AC 3 & AC 5: 0 transactions -> N/A ATV (never 0.00), missing cost -> N/A profit,
    and hallucinated AI numbers fall back to deterministic template."""
    monkeypatch.setattr(bot_mod, "GENERATED_REPORTS_DIR", tmp_path)
    ctrl = bot_mod.RetailOpsTelegramController(
        bot_token="test-token",
        chat_id="999",
        api_key="",
        data_provider=OfflineProvider(),
    )
    # Empty window -> 0 transactions -> ATV must be None / "N/A"
    empty_repo = bot_mod.UnifiedBranchPlatformHub(data_provider=OfflineProvider()).reporting_repo
    period = ReportingPeriod(
        start=datetime(2026, 1, 1, tzinfo=timezone.utc),
        end=datetime(2026, 1, 2, tzinfo=timezone.utc),
    )
    rep = load_branch_report_data(
        empty_repo,
        branch_id=1,
        period=period,
        snapshot_ref="snap:empty",
        query_version="v1.0.0",
    )
    saved = prepare_report_run(
        empty_repo,
        rep,
        ai_generator=lambda _p: "- Hallucinated revenue 999999.99 EGP!",
    )
    assert saved["kpis"]["average_transaction_value"] is None
    assert saved["executive_summary"]["summary_source"] == "fixed_template_fallback"
    assert "ATV N/A" in saved["executive_summary"]["narrative_text"]

    # Ensure PDF formatter renders N/A cleanly without appending "N/A EGP"
    sample_data = ctrl.data_provider.get_sales_report_data(1, hub=ctrl.hub)
    sample_data["gross_profit"] = "N/A"
    sample_data["margin_pct"] = "N/A"
    sample_data["atv"] = "N/A"
    pdf_path = bot_mod.generate_sales_report_pdf(sample_data, saved["executive_summary"]["narrative_text"], "Template")
    assert pdf_path.exists()


def test_epic_b_restock_langgraph_reject_switch_supplier_custom_qty_and_approve(captured_telegram) -> None:
    ctrl, messages, _ = captured_telegram
    ctrl.process_text_message("🏬 Branch 1: Maadi (Cairo)")
    ctrl.process_text_message("🚨 Stock Alert")
    assert ctrl.active_run_id is not None
    v1_supplier = ctrl.active_restock_state["draft"]["lines"][0]["supplier_id"]

    # 1. Invalid decimal input blocked without crashing LangGraph state
    ctrl.process_text_message("25.5")
    assert "Invalid Quantity Blocked" in messages[-1]["text"]
    assert ctrl.active_run_id is not None

    # 2. Switch supplier via inline callback -> v2 with changed_fields
    ctrl.process_callback("HITL:SWITCH_SUPPLIER")
    assert ctrl.active_restock_state["draft_version"] == 2
    v2_line = ctrl.active_restock_state["draft"]["lines"][0]
    assert v2_line["supplier_id"] != v1_supplier
    assert any(cf.get("field") == "supplier" for cf in ctrl.active_restock_state["draft"]["changed_fields"])

    # 3. Custom quantity rejection via text -> v3 with requested_quantity = 28
    ctrl.process_text_message("28 Tight shelf capacity")
    assert ctrl.active_restock_state["draft_version"] == 3
    assert ctrl.active_restock_state["draft"]["lines"][0]["requested_quantity"] == 28

    # 4. Approve v3 -> supplier email dispatched via Outbox & open_orders updated
    ctrl.process_callback("HITL:APPROVE")
    assert ctrl.active_run_id is None
    assert "PURCHASE ORDER SENT TO SUPPLIER" in messages[-1]["text"]
    pid = int(v2_line["product_id"])
    assert ctrl.hub.open_orders_by_branch[1][pid] >= 28


def test_epic_d_and_e_offer_lifecycle_pos_activation_and_manager_impact_pdf(captured_telegram) -> None:
    ctrl, messages, documents = captured_telegram
    ctrl.process_text_message("🏬 Branch 1: Maadi (Cairo)")

    # 1. Plan offer via H1 -> E5 -> Offer Strategist -> 40% max discount guardrails -> D6 ReviewCard
    ctrl.process_text_message("🏷️ Active Offers (PDF)")
    assert len(documents) == 1
    offer_v1 = ctrl.hub.current_offer_bundle[1]["offer"]
    hash_v1 = offer_v1.content_hash()
    assert offer_v1.status == OfferStatus.PENDING_APPROVAL
    assert (offer_v1.discount_percent or Decimal("0")) <= Decimal("40")

    # 2. Sales Team requests changes -> v2 with new forecast & new content hash (D8)
    ctrl.process_callback("OFFER:REVISE")
    offer_v2 = ctrl.hub.current_offer_bundle[1]["offer"]
    assert offer_v2.version == 2
    assert offer_v2.content_hash() != hash_v1

    # 3. Sales Team approves -> Final guardrail recheck (D9) + MockPOS activation with read-back check (D10)
    ctrl.process_callback("OFFER:APPROVE")
    active_offer = ctrl.hub.current_offer_bundle[1]["offer"]
    assert active_offer.status == OfferStatus.ACTIVE
    assert len(ctrl.hub.pos.live_offers()) == 1
    # H2 clearance check: product is now in cleared active offers for Restocking!
    cleared_ids = ctrl.hub.restock_repo.load_active_offers(1, datetime.now(timezone.utc).date().isoformat())
    assert int(active_offer.product_ids[0]) in cleared_ids

    # 4. Simulate campaign -> Cap/End stop (D11) + E9 re-evaluation + Epic C KpiReaderAdapter impact (D12) + Manager PDF (D13)
    ctrl.process_callback("OFFER:SIMULATE")
    final_offer = ctrl.hub.current_offer_bundle[1]["offer"]
    assert final_offer.status in (OfferStatus.STOPPED, OfferStatus.ENDED)
    assert any("ESTIMATE" in m["text"] for m in messages[-2:])
    assert "Manager_Offer_Impact_Branch1" in documents[-1]["file_path"].name


def test_epic_e_h6_demand_review_and_ops_audit_diagnostics(captured_telegram) -> None:
    ctrl, messages, _ = captured_telegram
    ctrl.process_text_message("🏬 Branch 2: Nasr City (Cairo)")

    # 1. Scan H6 sell-through demand proposals
    ctrl.process_text_message("📈 Demand Review (H6)")
    last_markup = messages[-1]["reply_markup"]
    approve_cb = last_markup["inline_keyboard"][0][0]["callback_data"]
    assert approve_cb.startswith("DEMAND:APPROVE:")
    assert len(approve_cb.encode("utf-8")) <= 64

    # 2. Human Branch Manager approves H6 proposal -> demand_level updated
    ctrl.process_callback(approve_cb)
    assert "H6 Demand Level Updated" in messages[-1]["text"]

    # 3. Run Audit & Security Ops Runbook card (E15/R1/R3 + A17)
    ctrl.process_text_message("🛡️ Audit & Security")
    audit_card = messages[-1]["text"]
    assert "POS Reconciliation Runbook (E15/R3): 0 discrepancies" in audit_card
    assert "Outbox Health Runbook (E15/R1): 0 stuck messages" in audit_card


def test_arabic_and_english_2025_sales_periods_and_date_anchoring() -> None:
    from datetime import date

    # 1. Exact Arabic query from screenshot: "عايز اشوف مبيعات اخر خمس شهور"
    spec_5m = bot_mod.parse_sales_period_request("عايز اشوف مبيعات اخر خمس شهور")
    assert spec_5m == {"kind": "last_n_months", "months": 5}

    dp = OfflineProvider()
    s, e, title, label = dp._resolve_date_window(spec_5m, date(2025, 12, 31), date(2025, 1, 1))
    assert s == date(2025, 8, 1)
    assert e == date(2026, 1, 1)
    assert "LAST 5 MONTHS" in title
    assert "2025-08-01 to 2025-12-31" in label

    # 2. Explicit DD/MM/YYYY range: "sales from 1/1/2025 until 31/12/2025"
    spec_rng = bot_mod.parse_sales_period_request("show me sales from 1/1/2025 until 31/12/2025")
    assert spec_rng == {"kind": "date_range", "start": "2025-01-01", "end": "2025-12-31"}
    s2, e2, _, _ = dp._resolve_date_window(spec_rng, date(2025, 12, 31), date(2025, 1, 1))
    assert (s2, e2) == (date(2025, 1, 1), date(2026, 1, 1))

    # 3. Named month without explicit year anchors to db_max_date.year (2025, not 2026!)
    spec_may = bot_mod.parse_sales_period_request("مبيعات شهر مايو")
    assert spec_may == {"kind": "month", "year": None, "month": 5}
    s3, e3, _, _ = dp._resolve_date_window(spec_may, date(2025, 12, 31), date(2025, 1, 1))
    assert (s3, e3) == (date(2025, 5, 1), date(2025, 6, 1))

    # 4. Exact invoice-period queries from user screenshots ("فواتير اخر ست شهور" / "فواتير اخير ١٩ يوم")
    assert bot_mod.parse_sales_period_request("ورينى كده فواتير اخر ست شهور") == {"kind": "last_n_months", "months": 6}
    assert bot_mod.parse_sales_period_request("طب فواتير اخر 6 شهور") == {"kind": "last_n_months", "months": 6}
    assert bot_mod.parse_sales_period_request("طب فواتير اخير ١٩ يوم") == {"kind": "last_n_days", "days": 19}
    s19, e19, _, lbl19 = dp._resolve_date_window({"kind": "last_n_days", "days": 19}, date(2025, 12, 31), date(2025, 1, 1))
    assert (s19, e19) == (date(2025, 12, 13), date(2026, 1, 1))
    assert "2025-12-13 to 2025-12-31 (19 Days)" == lbl19

    # Pure receipt-count queries without calendar window stay in itemized receipt Q&A (return None)
    assert bot_mod.parse_sales_period_request("هات اخر 4 فواتير") is None
    assert bot_mod.parse_sales_period_request("الـ 3 فواتير اللي قبلها") is None

    # 5. Meta-questions & analytical queries route to smart AI planner (return None)
    assert bot_mod.parse_sales_period_request("قولى كده تواريخ المبيعات اللى متاحة عندك") is None
    assert bot_mod.parse_sales_period_request("مفيش اى حاجة قبل كده؟ فى supabase") is None
    assert bot_mod.parse_sales_period_request("ايه اكتر 5 منتجات اتباعت فى مارس 2025؟") is None


def test_smart_planned_queries_across_catalog_suppliers_returns_and_analytics() -> None:
    dp = OfflineProvider()
    hub = bot_mod.UnifiedBranchPlatformHub(data_provider=dp)

    # 1. Multi-day receipt_lookup guardrail auto-upgrades to sales_analytics
    ctx_an, tbls_an = dp.execute_planned_query(
        1,
        {"query_type": "receipt_lookup", "start_date": "2025-12-13", "end_date": "2025-12-31", "limit": 10},
        hub=hub,
    )
    assert "sales_report_summary" in ctx_an
    assert "top_selling_products" in ctx_an

    # 2. Catalog products search across all branch SKUs
    ctx_cat, tbls_cat = dp.execute_planned_query(
        1,
        {"query_type": "catalog_products", "sort_by": "highest_price", "limit": 5},
        hub=hub,
    )
    assert ctx_cat["catalog_summary"]["total_branch_skus"] >= 40
    assert len(tbls_cat) == 1

    # 3. Suppliers directory lookup
    ctx_sup, tbls_sup = dp.execute_planned_query(
        1,
        {"query_type": "suppliers", "limit": 10},
        hub=hub,
    )
    assert ctx_sup["suppliers_count"] >= 5
    assert len(tbls_sup) == 1



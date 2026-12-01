
from datetime import date, datetime, timezone

import pytest
from decimal import Decimal

from reporting.mock_repository import MockReportingRepository
from reporting.models import ReportingPeriod
from reporting.report_service import load_branch_report_data
from reporting.report_workflow import (
    prepare_report_run,
    can_send_report,
    ensure_report_can_be_sent,
)


def create_report(source_availability=None):
    repository = MockReportingRepository()

    repository.sales_data = [
        {
            "branch_id": 1,
            "transaction_id": 100,
            "product_id": 10,
            "date": date(2026, 1, 10),
            "quantity": 5,
            "unit_price": 100,
            "total_amount": 450,
            "discount_amount": 50,
        }
    ]

    repository.returns_data = [
        {
            "branch_id": 1,
            "return_id": 1,
            "transaction_id": 100,
            "product_id": 10,
            "quantity": 1,
            "refund_amount": 30,
            "returned_at": datetime(
                2026, 1, 15, tzinfo=timezone.utc
            ),
        }
    ]

    repository.products_data = [
        {
            "branch_id": 1,
            "product_id": 10,
            "product_name": "Product A",
            "cost_price": 20,
        }
    ]

    if source_availability:
        repository.source_availability.update(source_availability)

    period = ReportingPeriod(
        start=datetime(2026, 1, 1, tzinfo=timezone.utc),
        end=datetime(2026, 2, 1, tzinfo=timezone.utc),
    )

    report = load_branch_report_data(repository, 1, period)

    return repository, report


def test_complete_valid_report_is_ready_to_send():
    repository, report = create_report()

    saved = prepare_report_run(repository, report)

    assert saved["status"] == "ready_to_send"
    assert saved["is_valid"] is True
    assert can_send_report(saved) is True

    ensure_report_can_be_sent(saved)


def test_partial_report_is_saved_but_not_sendable():
    repository, report = create_report(
        {"returns": False}
    )

    saved = prepare_report_run(repository, report)

    assert saved["status"] == "data_incomplete"
    assert can_send_report(saved) is False
    # Task C4: PARTIAL report is sendable ONLY when allow_partial=True
    assert can_send_report(saved, allow_partial=True) is True
    assert saved["detailed_report"]["report_status"]["label"] == "PARTIAL"

    with pytest.raises(ValueError):
        ensure_report_can_be_sent(saved)


def test_unavailable_report_is_not_sendable():
    repository, report = create_report(
        {"sales": False}
    )

    saved = prepare_report_run(repository, report)

    assert saved["status"] == "data_incomplete"
    assert can_send_report(saved) is False


def test_report_run_is_persisted_in_repository():
    repository, report = create_report()

    saved = prepare_report_run(repository, report)

    fetched = repository.fetch_report_run(
        saved["report_run_id"]
    )

    assert fetched is not None
    assert fetched["status"] == "ready_to_send"


def test_validation_failed_report_cannot_be_sent():
    repository, report = create_report()

    invalid_kpis = report.kpis.model_copy(

update={"gross_sales": Decimal("999")}    )
    invalid_report = report.model_copy(
        update={"kpis": invalid_kpis}
    )

    saved = prepare_report_run(repository, invalid_report)

    assert saved["status"] == "validation_failed"
    assert saved["validation_errors"]
    assert can_send_report(saved) is False

    with pytest.raises(ValueError):
        ensure_report_can_be_sent(saved)


def test_resolve_period_and_send_report_confirmation_and_delivery_failed_alert():
    from langgraph.checkpoint.memory import MemorySaver
    from foundation.langgraph_runtime import InMemoryOutboxBackend, TransactionalOutbox
    from reporting.report_service import resolve_report_period
    from reporting.report_workflow import build_reporting_graph, send_report

    # Task C2: Daily and Monthly half-open Cairo -> UTC period resolution
    p_day, run_id, idem_key = resolve_report_period(1, "DAILY", target_date="2026-01-10")
    assert run_id == "report:daily:b1:2026-01-10"
    assert idem_key == "daily_report:branch_1:2026-01-10"
    assert p_day.end > p_day.start

    # Task C11 & Story 6 AC 6: Marked SENT only after delivery confirmation, no duplicate resends
    repository, report = create_report()
    report_with_meta = report.model_copy(update={"run_id": run_id, "idempotency_key": idem_key, "snapshot_ref": "snap-1", "query_version": "q1"})
    saved = prepare_report_run(repository, report_with_meta)
    assert saved["delivery_status"] == "PENDING"

    outbox = TransactionalOutbox(backend=InMemoryOutboxBackend(), max_retries=1)
    sent_calls = []
    delivered = send_report(
        repository,
        saved["report_run_id"],
        outbox=outbox,
        delivery_fn=lambda msg: sent_calls.append(msg.recipient),
    )
    assert delivered["delivery_status"] == "SENT"
    assert delivered["recipient"] == "manager.maadi@supermarket.eg"
    assert len(sent_calls) == 1

    # Re-sending reuses stored report without re-sending
    resend = send_report(repository, saved["report_run_id"], outbox=outbox, delivery_fn=lambda msg: sent_calls.append(msg.recipient))
    assert resend["delivery_status"] == "SENT"
    assert len(sent_calls) == 1

    # Repeated delivery failure marks DELIVERY_FAILED and alerts operator
    repo2, rep2 = create_report()
    saved2 = prepare_report_run(repo2, rep2)
    outbox2 = TransactionalOutbox(backend=InMemoryOutboxBackend(), max_retries=1)

    def broken_mailer(_msg):
        raise ConnectionError("SMTP down")

    failed_run = send_report(repo2, saved2["report_run_id"], outbox=outbox2, delivery_fn=broken_mailer, max_retries=1)
    assert failed_run["delivery_status"] == "DELIVERY_FAILED"
    alerts = [m for m in outbox2.list_messages(branch_id=1) if "ALERT:" in (m.subject or "")]
    assert len(alerts) == 1 and alerts[0].recipient == "ops.maadi@supermarket.eg"

    # LangGraph end-to-end execution (Target Architecture §3)
    repo3, _ = create_report()
    graph = build_reporting_graph(repo3, checkpointer=MemorySaver())
    final_state = graph.invoke(
        {"branch_id": 1, "report_type": "MONTHLY", "year": 2026, "month": 1, "snapshot_ref": "snap-jan", "query_version": "q1"},
        config={"configurable": {"thread_id": "rep-b1-2026-01"}},
    )
    assert final_state["report_run"]["delivery_status"] == "SENT"
    assert final_state["report_run"]["snapshot_ref"] == "snap-jan"

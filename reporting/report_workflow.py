
from datetime import datetime, timezone
from typing import Any, Callable, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from foundation.ai_output_guard import AIOutputGuard
from foundation.config_service import ConfigService
from foundation.idempotency_store import build_idempotency_key
from foundation.langgraph_runtime import InMemoryOutboxBackend, TransactionalOutbox
from reporting.detailed_report import build_detailed_report
from reporting.executive_summary import build_executive_summary
from reporting.models import BranchReportData
from reporting.report_service import load_branch_report_data, resolve_report_period
from reporting.validation import validate_report
from reporting.repository import ReportingRepository


def prepare_report_run(
    repository: ReportingRepository,
    report: BranchReportData,
    *,
    ai_generator: Callable[[dict[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Validate and save a report run idempotently."""
    idem_key = report.idempotency_key
    if idem_key:
        for existing in repository.fetch_report_runs(branch_id=report.branch_id):
            if existing.get("idempotency_key") == idem_key:
                return existing

    validation_result = validate_report(report)
    errors = validation_result["errors"]

    # Errors caused only by unavailable sources are data incompleteness,
    # not KPI validation failures.
    data_availability_errors = (
        "Required source is unavailable:",
        "source data is unavailable.",
    )

    has_data_validation_failure = any(
        not any(
            marker in error
            for marker in data_availability_errors
        )
        for error in errors
    )

    if has_data_validation_failure:
        status = "validation_failed"
        delivery_status = "BLOCKED_VALIDATION"
    elif report.data_status.status != "complete":
        status = "data_incomplete"
        delivery_status = "PENDING"
    else:
        status = "ready_to_send"
        delivery_status = "PENDING"

    detailed = build_detailed_report(report)
    summary = build_executive_summary(report, ai_generator=ai_generator)

    report_run = {
        "run_id": report.run_id,
        "idempotency_key": idem_key,
        "branch_id": report.branch_id,
        "report_type": report.report_type or "DAILY",
        "snapshot_ref": report.snapshot_ref,
        "query_version": report.query_version,
        "period": {
            "start": report.period.start.isoformat(),
            "end": report.period.end.isoformat(),
        },
        "status": status,
        "delivery_status": delivery_status,
        "is_valid": validation_result["is_valid"],
        "validation_errors": errors,
        "data_status": report.data_status.model_dump(mode="json"),
        "kpis": (
            report.kpis.model_dump(mode="json")
            if report.kpis is not None
            else None
        ),
        "detailed_report": detailed,
        "executive_summary": summary,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    return repository.save_report_run(report_run)


def can_send_report(
    report_run: dict[str, Any],
    *,
    allow_partial: bool = False,
) -> bool:
    """Check whether a report is eligible for sending (supports PARTIAL only if allowed, Task C4)."""
    if report_run.get("validation_errors") or report_run.get("is_valid") is not True:
        return False

    data_state = report_run.get("data_status", {}).get("status")
    if data_state == "complete" and report_run.get("status") == "ready_to_send":
        return True
    if allow_partial and data_state == "partial" and report_run.get("status") == "data_incomplete":
        return True
    return False


def ensure_report_can_be_sent(
    report_run: dict[str, Any],
    *,
    allow_partial: bool = False,
) -> None:
    """Block sending when the report is not eligible."""

    if not can_send_report(report_run, allow_partial=allow_partial):
        raise ValueError(
            "Report cannot be sent. "
            f"Current status: {report_run.get('status', 'unknown')}"
        )


def send_report(
    repository: ReportingRepository,
    report_run_id: str,
    *,
    config_service: ConfigService | None = None,
    outbox: TransactionalOutbox | None = None,
    delivery_fn: Callable[[Any], None] | None = None,
    allow_partial: bool = False,
    max_retries: int = 3,
) -> dict[str, Any]:
    """
    Task C11 & Story 6 AC 6-7:
    - Reads authorized recipient strictly from branch configuration (`ConfigService`).
    - Reuses stored report on resend without recalculation; never sends twice once `SENT`.
    - Marks `delivery_status = 'SENT'` ONLY after delivery confirmation.
    - Retries transient delivery errors safely; after repeated failure stores `DELIVERY_FAILED`
      and enqueues an operator notification.
    """
    stored = repository.fetch_report_run(report_run_id)
    if stored is None:
        raise ValueError(f"Report run {report_run_id!r} not found.")

    if stored.get("delivery_status") == "SENT":
        return stored

    ensure_report_can_be_sent(stored, allow_partial=allow_partial)

    cfg = config_service or ConfigService()
    guard = AIOutputGuard(config_service=cfg)
    branch_id = int(stored["branch_id"])
    recipient = guard.resolve_trusted_recipient(
        trusted_branch_id=branch_id,
        recipient_role="report_recipient",
    )
    operator_email = guard.resolve_trusted_recipient(
        trusted_branch_id=branch_id,
        recipient_role="escalation_operator",
    )

    outbox_svc = outbox or TransactionalOutbox(backend=InMemoryOutboxBackend(), max_retries=max_retries)
    idem_key = stored.get("idempotency_key") or build_idempotency_key(
        "report_delivery", branch_id, report_run_id
    )
    is_partial = stored.get("data_status", {}).get("status") == "partial"
    subject_prefix = "[PARTIAL] " if is_partial else ""
    msg = outbox_svc.enqueue(
        idempotency_key=idem_key,
        branch_id=branch_id,
        channel="EMAIL",
        recipient=recipient,
        subject=f"{subject_prefix}Branch {branch_id} {stored.get('report_type', 'DAILY')} Report",
        payload={
            "report_run_id": report_run_id,
            "detailed_report": stored.get("detailed_report"),
            "executive_summary": stored.get("executive_summary"),
        },
    )

    sender = delivery_fn or (lambda _m: None)
    dispatched_ok = False
    for _ in range(max_retries + 1):
        results = outbox_svc.dispatch_pending(sender, branch_id=branch_id)
        target = next((m for m in results if m.idempotency_key == idem_key), None)
        if target is None:
            current_msgs = [m for m in outbox_svc.list_messages(branch_id=branch_id) if m.idempotency_key == idem_key]
            target = current_msgs[0] if current_msgs else msg
        if target.status == "DISPATCHED":
            dispatched_ok = True
            break
        if target.status == "FAILED":
            break

    updated = dict(stored)
    updated["recipient"] = recipient
    if dispatched_ok:
        updated["delivery_status"] = "SENT"
        updated["sent_at"] = datetime.now(timezone.utc).isoformat()
    else:
        updated["delivery_status"] = "DELIVERY_FAILED"
        alert_key = build_idempotency_key("report_delivery_failed_alert", branch_id, report_run_id)
        outbox_svc.enqueue(
            idempotency_key=alert_key,
            branch_id=branch_id,
            channel="EMAIL",
            recipient=operator_email,
            subject=f"ALERT: Report {report_run_id} delivery_failed for Branch {branch_id}",
            payload={"report_run_id": report_run_id, "branch_id": branch_id, "failed_recipient": recipient},
        )
    return repository.save_report_run(updated)


class ReportingGraphState(TypedDict, total=False):
    branch_id: int
    report_type: str
    target_date: str
    year: int
    month: int
    snapshot_ref: str
    query_version: str
    allow_partial: bool
    run_id: str
    idempotency_key: str
    _period: Any
    report_data: Any
    report_run: dict[str, Any]


def build_reporting_graph(
    repository: ReportingRepository,
    *,
    config_service: ConfigService | None = None,
    outbox: TransactionalOutbox | None = None,
    delivery_fn: Callable[[Any], None] | None = None,
    ai_generator: Callable[[dict[str, Any]], str] | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
):
    """Target Architecture §3 checkpointed LangGraph for Daily/Monthly Branch Reporting."""

    def resolve_period_node(state: ReportingGraphState) -> dict[str, Any]:
        rtype = str(state.get("report_type", "DAILY")).upper()
        period, run_id, idem_key = resolve_report_period(
            state["branch_id"],
            rtype,
            target_date=state.get("target_date"),
            year=state.get("year"),
            month=state.get("month"),
        )
        return {"run_id": run_id, "idempotency_key": idem_key, "_period": period, "report_type": rtype}

    def load_and_calculate_node(state: dict[str, Any]) -> dict[str, Any]:
        report_data = load_branch_report_data(
            repository,
            state["branch_id"],
            state["_period"],
            snapshot_ref=state.get("snapshot_ref", "live"),
            query_version=state.get("query_version", "v1"),
            run_id=state["run_id"],
            idempotency_key=state["idempotency_key"],
            report_type=state["report_type"],
            include_restock_section=True,
        )
        return {"report_data": report_data}

    def validate_and_store_node(state: dict[str, Any]) -> dict[str, Any]:
        saved = prepare_report_run(repository, state["report_data"], ai_generator=ai_generator)
        return {"report_run": saved}

    def route_after_validation(state: dict[str, Any]) -> str:
        allow_partial = bool(state.get("allow_partial", False))
        return "send" if can_send_report(state["report_run"], allow_partial=allow_partial) else "end"

    def send_node(state: dict[str, Any]) -> dict[str, Any]:
        delivered = send_report(
            repository,
            state["report_run"]["report_run_id"],
            config_service=config_service,
            outbox=outbox,
            delivery_fn=delivery_fn,
            allow_partial=bool(state.get("allow_partial", False)),
        )
        return {"report_run": delivered}

    graph = StateGraph(ReportingGraphState)
    graph.add_node("ResolvePeriod", resolve_period_node)
    graph.add_node("LoadAndCalculateKPIs", load_and_calculate_node)
    graph.add_node("ValidateAndStore", validate_and_store_node)
    graph.add_node("Send", send_node)

    graph.add_edge(START, "ResolvePeriod")
    graph.add_edge("ResolvePeriod", "LoadAndCalculateKPIs")
    graph.add_edge("LoadAndCalculateKPIs", "ValidateAndStore")
    graph.add_conditional_edges("ValidateAndStore", route_after_validation, {"send": "Send", "end": END})
    graph.add_edge("Send", END)
    return graph.compile(checkpointer=checkpointer)

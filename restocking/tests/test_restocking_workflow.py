"""Epic B (B1-B15) & Stories 2-3 comprehensive unit and failure test suite for Restocking."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from langgraph.checkpoint.memory import MemorySaver

from foundation.auth_branch_middleware import AuthAndBranchIsolationMiddleware, SecurityError
from foundation.langgraph_runtime import GraphCheckpoint, InMemoryOutboxBackend, TransactionalOutbox
from foundation.security_pilot_runbook import StuckApprovalsRunbook
from restocking.models import RestockingState
from restocking.workflow import (
    _draft_report,
    _evaluate_inventory,
    build_restocking_graph,
    new_run,
    resume_review,
    start_run,
)

CAIRO = ZoneInfo("Africa/Cairo")


class FoundationReviewerAuthorizer:
    """Bridges Shared Foundation RBAC & Branch Isolation (A6) into Restocking's ReviewerAuthorizer."""

    def __init__(self, middleware: AuthAndBranchIsolationMiddleware | None = None) -> None:
        self._mw = middleware or AuthAndBranchIsolationMiddleware()

    def authorize_branch_reviewer(self, actor_id: str, branch_id: int) -> str:
        principal = self._mw.authenticate(actor_id)
        self._mw.authorize(principal, "restock:approve", target_branch_id=branch_id)
        return principal.role


class FakeRestockRepository:
    """Deterministic repository implementing RestockRepository over Shared Foundation contracts."""

    def __init__(
        self,
        *,
        inventory: list[dict[str, Any]],
        suppliers: dict[str, list[dict[str, Any]]],
        settings: dict[str, Any] | None = None,
        active_offers: set[int] | None = None,
        open_orders: dict[int, int] | None = None,
        outbox: TransactionalOutbox | None = None,
    ) -> None:
        self.inventory = inventory
        self.suppliers = suppliers
        self.settings = settings or {
            "max_retries": 2,
            "default": {"expiry_days": 3, "high_demand_qty": 15, "medium_demand_qty": 8},
            "categories": {
                "Dairy": {"expiry_days": 3, "high_demand_qty": 50, "medium_demand_qty": 30},
            },
        }
        self.active_offers = set(active_offers or set())
        self.open_orders = dict(open_orders or {})
        self.outbox = outbox or TransactionalOutbox(backend=InMemoryOutboxBackend(), max_retries=2)
        self.signals: list[dict[str, Any]] = []
        self.saved_drafts: list[dict[str, Any]] = []
        self.decisions: list[dict[str, Any]] = []
        self.audits: list[dict[str, Any]] = []
        self.escalations: list[dict[str, Any]] = []
        self._next_order_id = 100

    def load_inventory(self, branch_id: int, as_of: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.inventory if int(row["branch_id"]) == branch_id]

    def load_active_offers(self, branch_id: int, as_of: str) -> set[int]:
        return set(self.active_offers)

    def load_open_orders(self, branch_id: int) -> dict[int, int]:
        return dict(self.open_orders)

    def load_settings(self, branch_id: int) -> dict[str, Any]:
        return dict(self.settings)

    def load_suppliers(self, categories: set[str]) -> dict[str, list[dict[str, Any]]]:
        return {c: [dict(s) for s in self.suppliers.get(c, [])] for c in categories if c in self.suppliers}

    def publish_stock_signals(self, state: RestockingState) -> None:
        retry = int(state.get("retry_count", 0))
        key = f"restocking:{state['run_id']}:H1" if retry == 0 else f"restocking:{state['run_id']}:H1:retry{retry}"
        payload = {
            "run_id": state["run_id"],
            "candidates": list(state.get("candidates") or []),
            "expiry_watch": list(state.get("expiry_watch") or []),
        }
        self.signals.append(payload)
        self.outbox.enqueue(
            idempotency_key=key,
            branch_id=state["branch_id"],
            channel="EVENT_BUS",
            recipient="offers-and-reporting",
            subject="restocking.stock_signal",
            payload=payload,
        )

    def save_draft(self, state: RestockingState) -> tuple[int, str, list[dict[str, Any]]]:
        version = len(self.saved_drafts) + 1
        rows = []
        for line in state["draft"]["lines"]:
            oid = self._next_order_id
            self._next_order_id += 1
            rows.append({
                "restock_order_id": oid,
                "run_id": state["run_id"],
                "branch_id": state["branch_id"],
                "product_id": line["product_id"],
                "supplier_id": line["supplier_id"],
                "requested_quantity": line["requested_quantity"],
                "version": version,
                "version_hash": state["version_hash"],
                "status": "PENDING_APPROVAL",
            })
        self.saved_drafts.append({"version": version, "hash": state["version_hash"], "draft": state["draft"]})
        return version, state["version_hash"], rows

    def record_decision(self, state: RestockingState, decision: str, reason: str = "") -> None:
        self.decisions.append({
            "decision": decision,
            "actor": state.get("reviewer_id"),
            "version": state.get("draft_version"),
            "hash": state.get("version_hash"),
            "reason": reason,
        })
        if decision == "APPROVE":
            for line in state["draft"]["lines"]:
                pid = int(line["product_id"])
                self.open_orders[pid] = self.open_orders.get(pid, 0) + int(line["requested_quantity"])

    def revalidate_draft(self, state: RestockingState) -> bool:
        current_by_id = {int(r["product_id"]): r for r in self.load_inventory(state["branch_id"], state["as_of"])}
        for line in state["draft"]["lines"]:
            pid = int(line["product_id"])
            cur = current_by_id.get(pid)
            if not cur or int(cur["on_hand"]) != int(line["on_hand"]) or pid in self.active_offers:
                return False
        return True

    def queue_supplier_emails(self, state: RestockingState) -> None:
        suppliers_by_id = {
            int(s["supplier_id"]): s
            for opts in state["supplier_options"].values()
            for s in opts
        }
        grouped: dict[int, list[dict[str, Any]]] = {}
        for line in state["draft"]["lines"]:
            grouped.setdefault(int(line["supplier_id"]), []).append(line)
        for sup_id, lines in grouped.items():
            sup = suppliers_by_id[sup_id]
            key = f"restock:{state['run_id']}:v{state['draft_version']}:supplier:{sup_id}"
            self.outbox.enqueue(
                idempotency_key=key,
                branch_id=state["branch_id"],
                channel="EMAIL",
                recipient=sup["email"],
                subject=f"Restock request {state['run_id']} (v{state['draft_version']})",
                payload={"lines": lines, "version": state["draft_version"], "version_hash": state["version_hash"]},
            )

    def escalate(self, state: RestockingState, reason: str) -> None:
        self.escalations.append({"run_id": state["run_id"], "reason": reason, "retry_count": state["retry_count"]})
        self.outbox.enqueue(
            idempotency_key=f"restock:{state['run_id']}:escalation:v{state.get('draft_version', 1)}",
            branch_id=state["branch_id"],
            channel="EMAIL",
            recipient="ops.maadi@supermarket.eg",
            subject="Restock Escalation",
            payload={"reason": reason, "retry_count": state["retry_count"]},
        )

    def record_audit(self, state: RestockingState, actor: str, action: str,
                     details: dict[str, Any] | None = None) -> None:
        self.audits.append({"actor": actor, "action": action, "details": details or {}})


def _today() -> date:
    return datetime.now(CAIRO).date()


def _sample_suppliers() -> dict[str, list[dict[str, Any]]]:
    return {
        "Dairy": [
            {
                "supplier_id": 1,
                "supplier_name": "Nile Dairy",
                "product_category": "Dairy",
                "shipping_duration_days": 1,
                "minimum_order_quantity": 10,
                "email": "orders@niledairy.eg",
            },
            {
                "supplier_id": 2,
                "supplier_name": "Delta Fresh Dairy",
                "product_category": "Dairy",
                "shipping_duration_days": 2,
                "minimum_order_quantity": 10,
                "email": "orders@deltadairy.eg",
            },
        ]
    }


def _sample_inventory(as_of: date) -> list[dict[str, Any]]:
    return [
        {
            "branch_id": 1,
            "product_id": 10,
            "sku": "SKU-0010",
            "product_name": "Fresh Milk 1L",
            "category": "Dairy",
            "demand_level": "High",
            "on_hand": 12,
            "supplier_id": 1,
            "batches": [{"batch_id": 1, "expiration_date": (as_of + timedelta(days=10)).isoformat(), "stock_quantity": 12}],
        },
        # Branch 2 row must never leak into Branch 1
        {
            "branch_id": 2,
            "product_id": 99,
            "sku": "SKU-0099",
            "product_name": "Branch 2 Yogurt",
            "category": "Dairy",
            "demand_level": "High",
            "on_hand": 2,
            "supplier_id": 1,
            "batches": [{"batch_id": 2, "expiration_date": (as_of + timedelta(days=10)).isoformat(), "stock_quantity": 2}],
        },
    ]


def test_evaluate_inventory_low_demand_near_expiry_routes_to_offer_and_reports_data_issues():
    """Tests D-06 (Low-demand near-expiry -> offer review), Story 2 AC 3 (missing data), and AC 4 (on-order)."""
    as_of = _today()
    products = [
        # 1. Low demand + near expiry -> routed to Offer review, NOT restocked (D-06)
        {
            "branch_id": 1,
            "product_id": 1,
            "sku": "SKU-1",
            "product_name": "Specialty Cheese",
            "category": "Dairy",
            "demand_level": "Low",
            "on_hand": 15,
            "supplier_id": 1,
            "batches": [{"batch_id": 11, "expiration_date": (as_of + timedelta(days=2)).isoformat(), "stock_quantity": 15}],
        },
        # 2. Missing stock data -> reported as data_issue, NOT treated as 0 stock (Story 2 AC 3)
        {
            "branch_id": 1,
            "product_id": 2,
            "sku": "SKU-2",
            "product_name": "Unsynced Butter",
            "category": "Dairy",
            "demand_level": "High",
            "on_hand": None,
            "supplier_id": 1,
            "batches": [],
        },
        # 3. High demand low stock, but already covered by open restock order (Story 2 AC 4)
        {
            "branch_id": 1,
            "product_id": 3,
            "sku": "SKU-3",
            "product_name": "Labneh",
            "category": "Dairy",
            "demand_level": "High",
            "on_hand": 20,
            "supplier_id": 1,
            "batches": [{"batch_id": 13, "expiration_date": (as_of + timedelta(days=10)).isoformat(), "stock_quantity": 20}],
        },
    ]
    res = _evaluate_inventory({
        "as_of": as_of.isoformat(),
        "products": products,
        "settings": {"categories": {"Dairy": {"expiry_days": 3, "high_demand_qty": 50, "medium_demand_qty": 30}}},
        "active_offers": [],
        "open_orders": {3: 40},  # 20 + 40 = 60 > 50 threshold -> covered!
    })
    assert res["candidates"] == []
    assert [i["product_id"] for i in res["data_issues"]] == [2]
    reasons = {s["product_id"]: s["reason"] for s in res["skipped_products"]}
    assert "offer review" in reasons[1]
    assert "Data issue" in reasons[2]
    assert "Open restock order" in reasons[3]


def test_draft_report_blocks_non_positive_or_boolean_quantities():
    """Task B8: boolean and <= 0 quantities are rejected."""
    repo = FakeRestockRepository(inventory=[], suppliers=_sample_suppliers())
    for bad_qty in (0, -5, True, False):
        with pytest.raises(ValueError, match="Invalid restock quantity"):
            _draft_report(
                {
                    "run_id": "r1",
                    "branch_id": 1,
                    "as_of": _today().isoformat(),
                    "candidates": [{"product_id": 1, "product_name": "Milk", "requested_quantity": bad_qty}],
                    "expiry_watch": [],
                    "skipped_products": [],
                },
                repo,
            )


def test_unauthorized_or_missing_reason_review_is_blocked():
    """Task B9 & A6: wrong-branch reviewer and reason-less rejection are strictly blocked."""
    as_of = _today()
    repo = FakeRestockRepository(inventory=_sample_inventory(as_of), suppliers=_sample_suppliers())
    app_unauth = build_restocking_graph(repo, FoundationReviewerAuthorizer(), MemorySaver())
    s_unauth = start_run(app_unauth, new_run(branch_id=1, as_of=as_of))
    with pytest.raises(SecurityError):
        resume_review(app_unauth, s_unauth["run_id"], "APPROVE", "stock.nasrcity@supermarket.eg")

    app_noreason = build_restocking_graph(repo, FoundationReviewerAuthorizer(), MemorySaver())
    s_noreason = start_run(app_noreason, new_run(branch_id=1, as_of=as_of))
    with pytest.raises(ValueError, match="reason is required"):
        resume_review(app_noreason, s_noreason["run_id"], "REJECT", "stock.maadi@supermarket.eg", "")


def test_rejection_loop_applies_reviewer_notes_and_highlights_changed_fields():
    """Task B11 & Story 3 AC 3: rejection requires notes, updates supplier/quantity, and highlights changes."""
    as_of = _today()
    repo = FakeRestockRepository(inventory=_sample_inventory(as_of), suppliers=_sample_suppliers())
    checkpointer = MemorySaver()
    app = build_restocking_graph(repo, FoundationReviewerAuthorizer(), checkpointer)

    state = start_run(app, new_run(branch_id=1, as_of=as_of))
    assert state["status"] == "waiting_approval"
    assert state["draft_version"] == 1
    assert state["draft"]["lines"][0]["supplier_name"] == "Nile Dairy"
    assert state["draft"]["lines"][0]["requested_quantity"] == 38  # 50 - 12

    # Reject with actionable notes: switch to alternate supplier and change quantity to 50
    redrafted = resume_review(
        app,
        state["run_id"],
        "REJECT",
        "stock.maadi@supermarket.eg",
        "Use alternate supplier and change quantity to 50",
    )
    assert redrafted["status"] == "waiting_approval"
    assert redrafted["retry_count"] == 1
    assert redrafted["draft_version"] == 2
    assert redrafted["version_hash"] != state["version_hash"]

    line_v2 = redrafted["draft"]["lines"][0]
    assert line_v2["supplier_name"] == "Delta Fresh Dairy"
    assert line_v2["requested_quantity"] == 50
    changed_fields = {c["field"] for c in redrafted["draft"]["changed_fields"]}
    assert changed_fields == {"supplier", "requested_quantity"}

    # Approve v2 -> queues exactly one supplier email and updates open_orders (Story 3 AC 7)
    approved = resume_review(app, state["run_id"], "APPROVE", "stock.maadi@supermarket.eg")
    assert approved["status"] == "email_queued"
    emails = [m for m in repo.outbox.list_messages(branch_id=1) if m.channel == "EMAIL"]
    assert len(emails) == 1
    assert emails[0].recipient == "orders@deltadairy.eg"
    assert repo.open_orders[10] == 50


def test_max_retries_exceeded_stops_and_escalates():
    """Task B12 & RS-8: exceeding max_retries escalates to operator instead of looping forever."""
    as_of = _today()
    repo = FakeRestockRepository(
        inventory=_sample_inventory(as_of),
        suppliers=_sample_suppliers(),
        settings={"max_retries": 1, "categories": {"Dairy": {"expiry_days": 3, "high_demand_qty": 50, "medium_demand_qty": 30}}},
    )
    app = build_restocking_graph(repo, FoundationReviewerAuthorizer(), MemorySaver())

    s1 = start_run(app, new_run(branch_id=1, as_of=as_of))
    s2 = resume_review(app, s1["run_id"], "REJECT", "stock.maadi@supermarket.eg", "Change qty to 45")
    assert s2["status"] == "waiting_approval" and s2["retry_count"] == 1

    # Second rejection exceeds max_retries=1 -> escalates and terminates
    s3 = resume_review(app, s1["run_id"], "REJECT", "stock.maadi@supermarket.eg", "Still too expensive")
    assert s3["status"] == "escalated"
    assert len(repo.escalations) == 1


def test_b15_failures_email_outage_and_human_never_answers():
    """Task B15: email failure retries safely without duplicates; unanswered human review triggers SLA escalation."""
    as_of = _today()
    outbox = TransactionalOutbox(backend=InMemoryOutboxBackend(), max_retries=1)
    repo = FakeRestockRepository(inventory=_sample_inventory(as_of), suppliers=_sample_suppliers(), outbox=outbox)
    checkpointer = MemorySaver()
    app = build_restocking_graph(repo, FoundationReviewerAuthorizer(), checkpointer)

    # Case A: Human never answers -> paused run stays safely interrupted (zero emails sent) and SLA runbook detects it
    paused = start_run(app, new_run(branch_id=1, as_of=as_of))
    assert [m for m in outbox.list_messages(branch_id=1) if m.channel == "EMAIL"] == []

    now_utc = datetime.now(timezone.utc)
    stuck_ckpt = GraphCheckpoint(
        run_id=paused["run_id"],
        branch_id=1,
        workflow_name="restock",
        current_node="draft_report",
        next_node="human_review",
        status="INTERRUPTED",
        step=4,
        state={"version": paused["draft_version"]},
        updated_at=(now_utc - timedelta(hours=14)).isoformat(),
    )
    sla_runbook = StuckApprovalsRunbook(warning_sla_hours=4.0, escalation_sla_hours=12.0)
    incidents = sla_runbook.scan_and_remediate([stuck_ckpt], now_utc=now_utc)
    assert len(incidents) == 1 and incidents[0].remediation_action == "ESCALATE_TO_OPERATOR"

    # Case B: Reviewer approves later, then SMTP fails twice -> outbox marks message FAILED cleanly, no duplicates
    resume_review(app, paused["run_id"], "APPROVE", "stock.maadi@supermarket.eg")

    def failing_smtp(msg):
        if msg.channel == "EMAIL":
            raise ConnectionError("SMTP server unreachable")

    outbox.dispatch_pending(failing_smtp, branch_id=1)  # retry_count=1 -> PENDING
    outbox.dispatch_pending(failing_smtp, branch_id=1)  # retry_count=2 > max_retries=1 -> FAILED
    email_msgs = [m for m in outbox.list_messages(branch_id=1) if m.channel == "EMAIL"]
    assert len(email_msgs) == 1
    assert email_msgs[0].status == "FAILED"

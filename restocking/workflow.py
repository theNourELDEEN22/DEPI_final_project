from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .config import category_thresholds, load_branch_settings
from .models import RestockRepository, RestockingState, ReviewerAuthorizer


BUSINESS_TZ = ZoneInfo("Africa/Cairo")


def _stable_hash(value: dict[str, Any]) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _load_inventory(state: RestockingState, repository: RestockRepository) -> dict[str, Any]:
    as_of = state["as_of"]
    settings = load_branch_settings(repository, state["branch_id"])
    products = repository.load_inventory(state["branch_id"], as_of)
    if not products:
        raise ValueError(f"No products were found for branch {state['branch_id']}.")
    offers = repository.load_active_offers(state["branch_id"], as_of)
    open_orders_loader = getattr(repository, "load_open_orders", None)
    # Only subtract pre-existing open orders outside the current run
    open_orders = (
        dict(open_orders_loader(state["branch_id"]))
        if callable(open_orders_loader) and int(state.get("retry_count", 0)) == 0
        else dict(state.get("open_orders") or {})
    )
    return {"settings": settings, "products": products,
            "active_offers": sorted(offers),
            "open_orders": open_orders,
            "max_retries": int(settings.get("max_retries", 3))}


def _evaluate_inventory(state: RestockingState) -> dict[str, Any]:
    as_of = date.fromisoformat(state["as_of"])
    candidates: list[dict[str, Any]] = []
    expiry_watch: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    data_issues: list[dict[str, Any]] = []
    open_orders = {int(k): int(v) for k, v in (state.get("open_orders") or {}).items()}

    for product in state["products"]:
        product_id = int(product["product_id"])
        product_name = product.get("product_name", f"Product {product_id}")

        # Story 2 AC 3: Stale or missing inventory data is reported as a data issue, never zero stock
        raw_on_hand = product.get("on_hand", product.get("stock_quantity"))
        if raw_on_hand is None or product.get("data_stale") is True:
            issue = {
                "product_id": product_id,
                "product_name": product_name,
                "reason": "Data issue: missing or stale inventory data.",
            }
            data_issues.append(issue)
            skipped.append(issue)
            continue

        category = product["category"]
        rules = category_thresholds(
            state["settings"], category, product.get("subcategory") or ""
        )
        expiry_days = int(rules.get("expiry_days", 3))
        expiring = []
        for batch in product.get("batches", []):
            quantity = int(batch["stock_quantity"])
            expires_on = date.fromisoformat(str(batch["expiration_date"]))
            days_left = (expires_on - as_of).days
            if quantity > 0 and 0 <= days_left <= expiry_days:
                expiring.append({
                    "batch_id": batch.get("batch_id"),
                    "expires_on": expires_on.isoformat(),
                    "days_left": days_left,
                    "quantity": quantity,
                })
        if expiring:
            expiry_watch.append({
                "product_id": product_id,
                "product_name": product_name,
                "batches": expiring,
            })

        demand_level = str(product.get("demand_level", "Low")).strip().lower()
        stock = int(raw_on_hand)
        on_order = int(open_orders.get(product_id, product.get("on_order_quantity", 0)))
        effective_stock = stock + on_order

        reason = None
        trigger_qty = None
        demand_threshold = None
        if demand_level == "high":
            demand_threshold = int(rules.get("high_demand_qty", 25))
        elif demand_level == "medium":
            demand_threshold = int(rules.get("medium_demand_qty", 12))

        # Decision D-06 & E7: Near-expiry Low-demand stock OR stock above threshold routes to Offer review
        if expiring and (demand_threshold is None or stock > demand_threshold):
            skipped.append({
                "product_id": product_id,
                "product_name": product_name,
                "reason": "Near-expiry stock is above its restock threshold; send it for offer review instead.",
            })
            continue
        if expiring:
            reason = "NEAR_EXPIRY"
            trigger_qty = demand_threshold or DEFAULT_STOCK_TARGET
        elif demand_level == "high" and stock <= demand_threshold:
            reason = "HIGH_DEMAND_LOW_STOCK"
        elif demand_level == "medium" and stock <= demand_threshold:
            reason = "MEDIUM_DEMAND_LOW_STOCK"

        if reason is None:
            continue
        trigger_qty = trigger_qty or demand_threshold or DEFAULT_STOCK_TARGET

        # Story 2 AC 4: Open restock requests and quantities on order prevent duplicate triggers
        if on_order > 0 and effective_stock > trigger_qty:
            skipped.append({
                "product_id": product_id,
                "product_name": product_name,
                "on_order_quantity": on_order,
                "reason": f"Open restock order ({on_order} units on order) already covers this shortage.",
            })
            continue

        if product_id in state["active_offers"]:
            skipped.append({
                "product_id": product_id,
                "product_name": product_name,
                "reason": "An active offer is already clearing this product.",
            })
            continue

        candidates.append({
            "product_id": product_id,
            "sku": product["sku"],
            "product_name": product_name,
            "category": category,
            "subcategory": product.get("subcategory") or "",
            "demand_level": demand_level.upper(),
            "on_hand": stock,
            "on_order_quantity": on_order,
            "requested_quantity": max(1, trigger_qty - effective_stock),
            "trigger_reason": reason,
            "unit": product.get("unit") or "piece",
            "expiring_batches": expiring,
            "preferred_supplier_id": int(product["supplier_id"]),
        })

    return {"candidates": candidates, "expiry_watch": expiry_watch,
            "skipped_products": skipped, "data_issues": data_issues}


DEFAULT_STOCK_TARGET = 25


def _publish_signals(state: RestockingState, repository: RestockRepository) -> dict[str, Any]:
    repository.publish_stock_signals(state)
    return {}


def _load_suppliers(state: RestockingState, repository: RestockRepository) -> dict[str, Any]:
    categories = {line["category"] for line in state["candidates"]}
    options_by_category = repository.load_suppliers(categories)
    lines = []
    for original in state["candidates"]:
        options = options_by_category.get(original["category"], [])
        if not options:
            continue
        options = [dict(option) for option in options]
        chosen = next(
            (option for option in options
             if int(option["supplier_id"]) == original["preferred_supplier_id"]),
            options[0],
        )
        line = {
            **original,
            "supplier_id": int(chosen["supplier_id"]),
            "supplier_name": chosen["supplier_name"],
            "lead_time_days": int(chosen["shipping_duration_days"]),
            "requested_quantity": max(
                int(original["requested_quantity"]),
                int(chosen["minimum_order_quantity"]),
            ),
            "supplier_options": options,
        }
        lines.append(line)
    return {"candidates": lines, "supplier_options": options_by_category,
            "unsourced_products": [line for line in state["candidates"]
                                   if line["category"] not in options_by_category]}


def _apply_reviewer_feedback(
    lines: list[dict[str, Any]],
    feedback: str,
    adjustments: dict[str, Any] | None = None,
    previous_lines: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Applies reviewer rejection notes / structured adjustments and highlights changed fields (Story 3 AC 3)."""
    adjustments = dict(adjustments or {})
    note = (feedback or "").strip()
    if not note and not adjustments:
        return lines, []

    prev_by_pid = {int(item["product_id"]): item for item in (previous_lines or lines)}
    qty_overrides = {int(k): int(v) for k, v in (adjustments.get("quantities") or {}).items()}
    sup_overrides = {int(k): int(v) for k, v in (adjustments.get("suppliers") or {}).items()}
    skip_pids = {int(pid) for pid in (adjustments.get("skip_product_ids") or [])}

    # Parse common natural-language directives in reviewer feedback notes
    low = note.lower()
    wants_alternate_supplier = bool(
        adjustments.get("use_alternate_supplier")
        or any(phrase in low for phrase in ("different supplier", "alternate supplier", "other supplier", "change supplier", "faster supplier"))
    )
    explicit_qty_match = re.search(r"(?:quantity|qty)\s*(?:to|=|:)\s*(\d+)", low)
    global_qty_override = int(explicit_qty_match.group(1)) if explicit_qty_match else adjustments.get("requested_quantity")
    pct_reduce_match = re.search(r"reduce\s+(?:quantity\s+)?by\s+(\d+)\s*%", low)
    pct_increase_match = re.search(r"increase\s+(?:quantity\s+)?by\s+(\d+)\s*%", low)

    updated_lines: list[dict[str, Any]] = []
    highlighted_changes: list[dict[str, Any]] = []

    for orig in lines:
        pid = int(orig["product_id"])
        if pid in skip_pids:
            highlighted_changes.append({
                "product_id": pid,
                "field": "line_removed",
                "before": orig["requested_quantity"],
                "after": 0,
            })
            continue

        line = dict(orig)
        prev = prev_by_pid.get(pid, orig)
        line_changes: dict[str, dict[str, Any]] = {}

        # 1. Supplier adjustment
        options = line.get("supplier_options") or []
        target_sup_id = sup_overrides.get(pid)
        chosen_sup = None
        if target_sup_id is not None:
            chosen_sup = next((s for s in options if int(s["supplier_id"]) == target_sup_id), None)
        elif wants_alternate_supplier and len(options) > 1:
            current_sup_id = int(prev.get("supplier_id", line["supplier_id"]))
            chosen_sup = next((s for s in options if int(s["supplier_id"]) != current_sup_id), None)

        if chosen_sup is not None and int(chosen_sup["supplier_id"]) != int(prev.get("supplier_id", line["supplier_id"])):
            old_sup = prev.get("supplier_name", line["supplier_name"])
            line["supplier_id"] = int(chosen_sup["supplier_id"])
            line["supplier_name"] = chosen_sup["supplier_name"]
            line["lead_time_days"] = int(chosen_sup["shipping_duration_days"])
            line_changes["supplier"] = {"before": old_sup, "after": chosen_sup["supplier_name"]}

        # 2. Quantity adjustment
        old_qty = int(prev.get("requested_quantity", line["requested_quantity"]))
        new_qty = old_qty
        if pid in qty_overrides:
            new_qty = qty_overrides[pid]
        elif global_qty_override is not None:
            new_qty = int(global_qty_override)
        elif pct_reduce_match:
            pct = int(pct_reduce_match.group(1))
            new_qty = max(1, int(round(old_qty * (100 - pct) / 100.0)))
        elif pct_increase_match:
            pct = int(pct_increase_match.group(1))
            new_qty = max(1, int(round(old_qty * (100 + pct) / 100.0)))

        if new_qty != old_qty:
            line["requested_quantity"] = new_qty
            line_changes["requested_quantity"] = {"before": old_qty, "after": new_qty}

        if line_changes:
            line["changed_fields"] = line_changes
            for field_name, diff in line_changes.items():
                highlighted_changes.append({
                    "product_id": pid,
                    "field": field_name,
                    "before": diff["before"],
                    "after": diff["after"],
                })

        updated_lines.append(line)

    return updated_lines, highlighted_changes


def _draft_report(state: RestockingState, repository: RestockRepository) -> dict[str, Any]:
    candidates = list(state["candidates"])
    highlighted_changes: list[dict[str, Any]] = []
    if int(state.get("retry_count", 0)) > 0 and (state.get("feedback") or state.get("reviewer_adjustments")):
        candidates, highlighted_changes = _apply_reviewer_feedback(
            candidates,
            state.get("feedback", ""),
            state.get("reviewer_adjustments"),
            state.get("previous_lines"),
        )

    if not candidates:
        return {"status": "no_action", "draft": {"lines": [],
            "expiry_watch": state["expiry_watch"],
            "skipped_products": state["skipped_products"],
            "data_issues": state.get("data_issues", [])}}
    if state.get("unsourced_products"):
        missing = ", ".join(item["product_name"] for item in state["unsourced_products"])
        return {"status": "sourcing_exception",
                "feedback": f"No eligible category supplier for: {missing}."}
    for line in candidates:
        quantity = line["requested_quantity"]
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise ValueError(f"Invalid restock quantity for {line['product_name']}.")

    draft = {
        "run_id": state["run_id"],
        "branch_id": state["branch_id"],
        "as_of": state["as_of"],
        "lines": candidates,
        "expiry_watch": state["expiry_watch"],
        "skipped_products": state["skipped_products"],
        "data_issues": state.get("data_issues", []),
        "reviewer_feedback": state.get("feedback", ""),
        "changed_fields": highlighted_changes,
    }
    version_hash = _stable_hash(draft)
    draft["version_hash"] = version_hash
    saved_state = {**state, "candidates": candidates, "draft": draft, "version_hash": version_hash}
    version, version_hash, order_rows = repository.save_draft(saved_state)
    return {"candidates": candidates, "draft": draft, "draft_version": version,
            "version_hash": version_hash, "order_rows": order_rows,
            "previous_lines": candidates,
            "status": "waiting_approval"}


def _human_review(state: RestockingState, authorizer: ReviewerAuthorizer) -> dict[str, Any]:
    response = interrupt({
        "run_id": state["run_id"],
        "draft_version": state["draft_version"],
        "version_hash": state["version_hash"],
        "draft": state["draft"],
        "allowed_decisions": ["APPROVE", "REJECT"],
    })
    if not isinstance(response, dict):
        raise ValueError("Review response must be a structured object.")
    decision = str(response.get("decision", "")).upper()
    actor_id = str(response.get("actor_id", "")).strip()
    reason = str(response.get("reason", "")).strip()
    adjustments = dict(response.get("adjustments") or {})
    if decision not in {"APPROVE", "REJECT"}:
        raise ValueError("Decision must be APPROVE or REJECT.")
    if not actor_id:
        raise ValueError("Authenticated reviewer identity is required.")
    if decision == "REJECT" and not reason:
        raise ValueError("A reason is required when rejecting a draft.")
    role = authorizer.authorize_branch_reviewer(actor_id, state["branch_id"])
    return {"decision": decision, "reviewer_id": actor_id,
            "reviewer_role": role, "feedback": reason,
            "reviewer_adjustments": adjustments}


def _route_after_draft(state: RestockingState) -> str:
    if state["status"] == "no_action":
        return "end"
    if state["status"] == "sourcing_exception":
        return "escalate"
    return "review"


def _route_after_review(state: RestockingState) -> str:
    return "revalidate" if state["decision"] == "APPROVE" else "reject"


def _revalidate(state: RestockingState, repository: RestockRepository) -> dict[str, Any]:
    current_date = datetime.now(BUSINESS_TZ).date().isoformat()
    if current_date != state["as_of"] or not repository.revalidate_draft(state):
        reason = "Stock, active offers, or the business date changed; a fresh review is required."
        repository.record_decision(state, "REQUEST_CHANGES", reason)
        return {"approval_valid": False, "feedback": reason, "as_of": current_date}
    return {"approval_valid": True}


def _route_after_revalidation(state: RestockingState) -> str:
    return "commit" if state["approval_valid"] else "refresh"


def _commit_approval(state: RestockingState, repository: RestockRepository) -> dict[str, Any]:
    repository.record_decision(state, "APPROVE")
    repository.queue_supplier_emails(state)
    repository.record_audit(
        state, state["reviewer_id"], "supplier_emails_queued",
        {"version": state["draft_version"], "version_hash": state["version_hash"]},
    )
    return {"status": "email_queued"}


def _record_rejection(state: RestockingState, repository: RestockRepository) -> dict[str, Any]:
    repository.record_decision(state, "REJECT", state["feedback"])
    retry_count = state["retry_count"] + 1
    return {"retry_count": retry_count,
            "status": "rejected" if retry_count <= state["max_retries"] else "retry_limit"}


def _route_after_rejection(state: RestockingState) -> str:
    return "redraft" if state["status"] == "rejected" else "escalate"


def _escalate(state: RestockingState, repository: RestockRepository) -> dict[str, Any]:
    repository.escalate(state, state.get("feedback", "No eligible supplier or retry limit reached."))
    return {"status": "escalated"}


def build_restocking_graph(repository: RestockRepository,
                           authorizer: ReviewerAuthorizer,
                           checkpointer: BaseCheckpointSaver):
    """Build the durable graph. Auth and Postgres checkpointing are injected by M1/API."""
    if checkpointer is None:
        raise ValueError("A durable PostgreSQL LangGraph checkpointer is required.")

    graph = StateGraph(RestockingState)
    graph.add_node("load_inventory", lambda state: _load_inventory(state, repository))
    graph.add_node("evaluate_inventory", _evaluate_inventory)
    graph.add_node("publish_stock_signals", lambda state: _publish_signals(state, repository))
    graph.add_node("retrieve_suppliers", lambda state: _load_suppliers(state, repository))
    graph.add_node("draft_report", lambda state: _draft_report(state, repository))
    graph.add_node("human_review", lambda state: _human_review(state, authorizer))
    graph.add_node("revalidate", lambda state: _revalidate(state, repository))
    graph.add_node("commit_approval", lambda state: _commit_approval(state, repository))
    graph.add_node("record_rejection", lambda state: _record_rejection(state, repository))
    graph.add_node("escalate", lambda state: _escalate(state, repository))

    graph.add_edge(START, "load_inventory")
    graph.add_edge("load_inventory", "evaluate_inventory")
    graph.add_edge("evaluate_inventory", "publish_stock_signals")
    graph.add_conditional_edges(
        "publish_stock_signals",
        lambda state: "suppliers" if state["candidates"] else "draft",
        {"suppliers": "retrieve_suppliers", "draft": "draft_report"},
    )
    graph.add_edge("retrieve_suppliers", "draft_report")
    graph.add_conditional_edges(
        "draft_report", _route_after_draft,
        {"end": END, "escalate": "escalate", "review": "human_review"},
    )
    graph.add_conditional_edges(
        "human_review", _route_after_review,
        {"revalidate": "revalidate", "reject": "record_rejection"},
    )
    graph.add_conditional_edges(
        "revalidate", _route_after_revalidation,
        {"commit": "commit_approval", "refresh": "load_inventory"},
    )
    graph.add_edge("commit_approval", END)
    graph.add_conditional_edges(
        "record_rejection", _route_after_rejection,
        {"redraft": "load_inventory", "escalate": "escalate"},
    )
    graph.add_edge("escalate", END)
    return graph.compile(checkpointer=checkpointer)


def new_run(branch_id: int, as_of: date | None = None) -> RestockingState:
    business_date = as_of or datetime.now(BUSINESS_TZ).date()
    date_text = business_date.isoformat()
    return {
        "run_id": f"restock:{branch_id}:{date_text}",
        "branch_id": branch_id,
        "as_of": date_text,
        "retry_count": 0,
        "status": "running",
        "feedback": "",
    }


def start_run(app: Any, state: RestockingState) -> dict[str, Any]:
    """Start once per branch/business date; resume is handled by LangGraph's interrupt."""
    config = {"configurable": {"thread_id": state["run_id"]}}
    existing = app.get_state(config)
    if existing and existing.values:
        return existing.values
    return app.invoke(state, config=config)


def resume_review(app: Any, run_id: str, decision: str,
                  actor_id: str, reason: str = "",
                  adjustments: dict[str, Any] | None = None) -> dict[str, Any]:
    decision = decision.upper()
    if decision not in {"APPROVE", "REJECT"}:
        raise ValueError("Decision must be APPROVE or REJECT.")
    config = {"configurable": {"thread_id": run_id}}
    payload: dict[str, Any] = {"decision": decision, "actor_id": actor_id, "reason": reason}
    if adjustments:
        payload["adjustments"] = dict(adjustments)
    return app.invoke(
        Command(resume=payload),
        config=config,
    )

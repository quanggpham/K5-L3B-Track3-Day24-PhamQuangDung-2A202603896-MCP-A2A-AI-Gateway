"""L3A multi-agent complaint investigation workflow."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .fallback import insufficient_evidence_output
from .resilience import ResilientGateway
from .trace import TraceWriter

HIGH_CONFIDENCE = 0.92
REFUND_TOLERANCE_BRL = 0.01


@dataclass
class _TraceSession:
    """Tracks consumed evidence refs for one case and emits validated trace events."""

    case_id: str
    trace: TraceWriter
    consumed_refs: list[str] = field(default_factory=list)
    _seen_refs: set[str] = field(default_factory=set)

    def assign(self, target: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=target,
            decision_code=decision_code,
        )

    def consume(self, actor: str, tool_name: str, evidence: dict[str, Any]) -> str:
        ref = str(evidence["evidence_ref"])
        if ref not in self._seen_refs:
            self._seen_refs.add(ref)
            self.consumed_refs.append(ref)
        self.trace.emit(
            case_id=self.case_id,
            event_type="tool_result_consumed",
            actor=actor,
            tool_name=tool_name,
            evidence_refs=[ref],
        )
        return ref

    def handoff(self, actor: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="handoff",
            actor=actor,
            target="coordinator",
            decision_code=decision_code,
        )

    def policy_decided(self, decision_code: str, evidence_ref: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="policy_decided",
            actor="policy-agent",
            decision_code=decision_code,
            evidence_refs=[evidence_ref],
        )

    def verification_completed(
        self, decision_code: str, evidence_refs: list[str]
    ) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="verification_completed",
            actor="verifier",
            decision_code=decision_code[:80],
            evidence_refs=evidence_refs[:20],
        )


@dataclass
class _OrderResult:
    ok: bool
    found: bool = False
    order_data: dict[str, Any] = field(default_factory=dict)
    items: list[dict[str, Any]] = field(default_factory=list)
    items_total: float = 0.0
    freight_total: float = 0.0
    item_ids: list[str] = field(default_factory=list)
    seller_ids: list[str] = field(default_factory=list)
    order_ref: str | None = None
    items_ref: str | None = None
    refs: list[str] = field(default_factory=list)
    failure_reason: str | None = None


@dataclass
class _RefundResult:
    ok: bool
    refunds: list[dict[str, Any]] = field(default_factory=list)
    refs: list[str] = field(default_factory=list)
    failure_reason: str | None = None


@dataclass
class _PaymentResult:
    ok: bool
    payments: list[dict[str, Any]] = field(default_factory=list)
    captured_payments: list[dict[str, Any]] = field(default_factory=list)
    captured_total: float = 0.0
    items: list[dict[str, Any]] = field(default_factory=list)
    items_total: float = 0.0
    item_ids: list[str] = field(default_factory=list)
    seller_ids: list[str] = field(default_factory=list)
    payment_references: list[str] = field(default_factory=list)
    pay_ref: str | None = None
    items_ref: str | None = None
    refs: list[str] = field(default_factory=list)
    failure_reason: str | None = None


@dataclass
class _ShipmentResult:
    ok: bool
    found: bool = False
    shipment_data: dict[str, Any] = field(default_factory=dict)
    items: list[dict[str, Any]] = field(default_factory=list)
    freight_total: float = 0.0
    item_ids: list[str] = field(default_factory=list)
    seller_ids: list[str] = field(default_factory=list)
    shipment_ids: list[str] = field(default_factory=list)
    shipment_ref: str | None = None
    items_ref: str | None = None
    refs: list[str] = field(default_factory=list)
    failure_reason: str | None = None


@dataclass
class _PolicyResult:
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    ref: str | None = None
    failure_reason: str | None = None


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))


def _parse_naive_utc(value: str) -> datetime:
    """Parse ISO-8601 Z or space-separated timestamps into naive UTC datetimes."""
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1]
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _extract_item_metrics(
    items: list[dict[str, Any]],
) -> tuple[float, float, list[str], list[str]]:
    items_total = round(
        sum(float(it.get("price", 0.0)) + float(it.get("freight_value", 0.0)) for it in items),
        2,
    )
    freight_total = round(sum(float(it.get("freight_value", 0.0)) for it in items), 2)
    item_ids = _unique([str(it["item_id"]) for it in items if it.get("item_id")])
    seller_ids = _unique([str(it["seller_id"]) for it in items if it.get("seller_id")])
    return items_total, freight_total, item_ids, seller_ids


async def _run_order_agent(
    case_id: str,
    order_id: str | None,
    gateway: ResilientGateway,
    ts: _TraceSession,
) -> _OrderResult:
    """Fetch order record (and items when applicable); stop early if order is missing."""
    ts.assign("order-agent", "LOOKUP_ORDER")
    if not order_id:
        ts.handoff("order-agent", "MISSING_ORDER_ID")
        return _OrderResult(ok=False, failure_reason="MISSING_ORDER_ID")

    order_outcome = await gateway.try_call("get_order", case_id=case_id, order_id=order_id)
    if not order_outcome.ok or order_outcome.evidence is None:
        reason = f"TOOL_{(order_outcome.error_kind or 'UNKNOWN').upper()}"
        ts.handoff("order-agent", reason)
        return _OrderResult(ok=False, failure_reason=reason)

    order_ev = order_outcome.evidence
    order_ref = ts.consume("order-agent", "get_order", order_ev)
    order_data = order_ev.get("data", {})
    if not order_data.get("found", True):
        ts.handoff("order-agent", "ORDER_NOT_FOUND")
        return _OrderResult(
            ok=True,
            found=False,
            order_data=order_data,
            order_ref=order_ref,
            refs=[order_ref],
        )

    order_status = str(order_data.get("order_status") or "")
    # For canceled orders, defer get_order_items until refunds are checked so refund_pending/
    # refund_failed cases do not cite unneeded item evidence.
    if order_status == "canceled":
        ts.handoff("order-agent", "ORDER_FOUND_CANCELED")
        return _OrderResult(
            ok=True,
            found=True,
            order_data=order_data,
            order_ref=order_ref,
            refs=[order_ref],
        )

    items_outcome = await gateway.try_call(
        "get_order_items", case_id=case_id, order_id=order_id
    )
    if not items_outcome.ok or items_outcome.evidence is None:
        reason = f"TOOL_{(items_outcome.error_kind or 'UNKNOWN').upper()}"
        ts.handoff("order-agent", reason)
        return _OrderResult(
            ok=False,
            found=True,
            order_data=order_data,
            order_ref=order_ref,
            refs=[order_ref],
            failure_reason=reason,
        )

    items_ev = items_outcome.evidence
    items_ref = ts.consume("order-agent", "get_order_items", items_ev)
    items = list(items_ev.get("data", {}).get("items", []))
    items_total, freight_total, item_ids, seller_ids = _extract_item_metrics(items)

    ts.handoff("order-agent", "ORDER_FOUND")
    return _OrderResult(
        ok=True,
        found=True,
        order_data=order_data,
        items=items,
        items_total=items_total,
        freight_total=freight_total,
        item_ids=item_ids,
        seller_ids=seller_ids,
        order_ref=order_ref,
        items_ref=items_ref,
        refs=[order_ref, items_ref],
    )


async def _run_refund_agent(
    case_id: str,
    order_id: str,
    gateway: ResilientGateway,
    ts: _TraceSession,
) -> _RefundResult:
    """Check existing refund records for an order."""
    ts.assign("refund-agent", "CHECK_REFUNDS")
    outcome = await gateway.try_call("get_refunds", case_id=case_id, order_id=order_id)
    if not outcome.ok or outcome.evidence is None:
        reason = f"TOOL_{(outcome.error_kind or 'UNKNOWN').upper()}"
        ts.handoff("refund-agent", reason)
        return _RefundResult(ok=False, failure_reason=reason)

    ev = outcome.evidence
    ref = ts.consume("refund-agent", "get_refunds", ev)
    refunds = list(ev.get("data", {}).get("refunds", []))
    decision = "REFUNDS_FOUND" if refunds else "NO_REFUNDS_FOUND"
    ts.handoff("refund-agent", decision)
    return _RefundResult(ok=True, refunds=refunds, refs=[ref])


async def _run_payment_agent(
    case_id: str,
    order_id: str,
    gateway: ResilientGateway,
    ts: _TraceSession,
    *,
    need_items: bool = True,
) -> _PaymentResult:
    """Fetch captured payment records and (when needed) order items via gateway cache."""
    ts.assign("payment-agent", "CHECK_PAYMENTS")
    outcome = await gateway.try_call("get_payments", case_id=case_id, order_id=order_id)
    if not outcome.ok or outcome.evidence is None:
        reason = f"TOOL_{(outcome.error_kind or 'UNKNOWN').upper()}"
        ts.handoff("payment-agent", reason)
        return _PaymentResult(ok=False, failure_reason=reason)

    ev = outcome.evidence
    pay_ev_ref = ts.consume("payment-agent", "get_payments", ev)
    payments = list(ev.get("data", {}).get("payments", []))
    captured = [p for p in payments if p.get("status") == "captured"]
    captured_total = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)
    pay_refs = _unique(
        [str(p["payment_reference"]) for p in captured if p.get("payment_reference")]
    )

    if not need_items:
        ts.handoff("payment-agent", "PAYMENTS_ANALYZED")
        return _PaymentResult(
            ok=True,
            payments=payments,
            captured_payments=captured,
            captured_total=captured_total,
            payment_references=pay_refs,
            pay_ref=pay_ev_ref,
            refs=[pay_ev_ref],
        )

    items_outcome = await gateway.try_call(
        "get_order_items", case_id=case_id, order_id=order_id
    )
    if not items_outcome.ok or items_outcome.evidence is None:
        reason = f"TOOL_{(items_outcome.error_kind or 'UNKNOWN').upper()}"
        ts.handoff("payment-agent", reason)
        return _PaymentResult(
            ok=False,
            payments=payments,
            captured_payments=captured,
            captured_total=captured_total,
            payment_references=pay_refs,
            pay_ref=pay_ev_ref,
            refs=[pay_ev_ref],
            failure_reason=reason,
        )

    items_ev = items_outcome.evidence
    items_ev_ref = ts.consume("payment-agent", "get_order_items", items_ev)
    items = list(items_ev.get("data", {}).get("items", []))
    items_total, _, item_ids, seller_ids = _extract_item_metrics(items)

    ts.handoff("payment-agent", "PAYMENTS_ANALYZED")
    return _PaymentResult(
        ok=True,
        payments=payments,
        captured_payments=captured,
        captured_total=captured_total,
        items=items,
        items_total=items_total,
        item_ids=item_ids,
        seller_ids=seller_ids,
        payment_references=pay_refs,
        pay_ref=pay_ev_ref,
        items_ref=items_ev_ref,
        refs=[pay_ev_ref, items_ev_ref],
    )


async def _run_shipment_agent(
    case_id: str,
    order_id: str,
    gateway: ResilientGateway,
    ts: _TraceSession,
) -> _ShipmentResult:
    """Fetch carrier shipment tracking and order item shipping limits via gateway cache."""
    ts.assign("shipment-agent", "CHECK_SHIPMENT")
    ship_outcome = await gateway.try_call(
        "get_shipment", case_id=case_id, order_id=order_id
    )
    if not ship_outcome.ok or ship_outcome.evidence is None:
        reason = f"TOOL_{(ship_outcome.error_kind or 'UNKNOWN').upper()}"
        ts.handoff("shipment-agent", reason)
        return _ShipmentResult(ok=False, failure_reason=reason)

    ship_ev = ship_outcome.evidence
    ship_ref = ts.consume("shipment-agent", "get_shipment", ship_ev)
    ship_data = ship_ev.get("data", {})
    if not ship_data.get("found", True):
        ts.handoff("shipment-agent", "SHIPMENT_NOT_FOUND")
        return _ShipmentResult(
            ok=True,
            found=False,
            shipment_data=ship_data,
            shipment_ref=ship_ref,
            refs=[ship_ref],
        )

    items_outcome = await gateway.try_call(
        "get_order_items", case_id=case_id, order_id=order_id
    )
    if not items_outcome.ok or items_outcome.evidence is None:
        reason = f"TOOL_{(items_outcome.error_kind or 'UNKNOWN').upper()}"
        ts.handoff("shipment-agent", reason)
        return _ShipmentResult(
            ok=False,
            found=True,
            shipment_data=ship_data,
            shipment_ref=ship_ref,
            refs=[ship_ref],
            failure_reason=reason,
        )

    items_ev = items_outcome.evidence
    items_ref = ts.consume("shipment-agent", "get_order_items", items_ev)
    items = list(items_ev.get("data", {}).get("items", []))
    _, freight_total, item_ids, seller_ids = _extract_item_metrics(items)
    shipment_id = ship_data.get("shipment_id")
    shipment_ids = [str(shipment_id)] if shipment_id else []

    ts.handoff("shipment-agent", "SHIPMENT_ANALYZED")
    return _ShipmentResult(
        ok=True,
        found=True,
        shipment_data=ship_data,
        items=items,
        freight_total=freight_total,
        item_ids=item_ids,
        seller_ids=seller_ids,
        shipment_ids=shipment_ids,
        shipment_ref=ship_ref,
        items_ref=items_ref,
        refs=[ship_ref, items_ref],
    )


async def _run_policy_agent(
    case_id: str,
    topic: str,
    gateway: ResilientGateway,
    ts: _TraceSession,
) -> _PolicyResult:
    """Retrieve the authoritative business policy for one topic."""
    ts.assign("policy-agent", f"CHECK_POLICY_{topic.upper()}")
    outcome = await gateway.try_call("get_policy", case_id=case_id, topic=topic)
    if not outcome.ok or outcome.evidence is None:
        reason = f"TOOL_{(outcome.error_kind or 'UNKNOWN').upper()}"
        ts.handoff("policy-agent", reason)
        return _PolicyResult(ok=False, failure_reason=reason)

    ev = outcome.evidence
    ref = ts.consume("policy-agent", "get_policy", ev)
    ts.policy_decided(f"POLICY_{topic.upper()}", ref)
    ts.handoff("policy-agent", f"POLICY_{topic.upper()}_APPLIED")
    return _PolicyResult(ok=True, data=ev.get("data", {}), ref=ref)


def _find_duplicate_captures(
    captured_payments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return duplicate capture records sharing (authorization_id, payment_value)."""
    groups: dict[tuple[str, float], list[dict[str, Any]]] = {}
    for payment in captured_payments:
        auth_id = str(payment.get("authorization_id") or "")
        value = round(float(payment.get("payment_value", 0.0)), 2)
        if not auth_id:
            continue
        groups.setdefault((auth_id, value), []).append(payment)

    duplicates: list[dict[str, Any]] = []
    for group in groups.values():
        if len(group) >= 2:
            ordered = sorted(
                group,
                key=lambda p: (
                    int(p.get("payment_sequential", 0)),
                    str(p.get("captured_at", "")),
                    str(p.get("payment_reference", "")),
                ),
            )
            duplicates.extend(ordered[1:])
    return duplicates


def _build_entities(
    order_id: str | None,
    *,
    order_found: bool = False,
    item_ids: list[str] | None = None,
    seller_ids: list[str] | None = None,
    payment_references: list[str] | None = None,
    shipment_ids: list[str] | None = None,
) -> dict[str, list[str]]:
    return {
        "order_ids": [order_id] if order_id and order_found else [],
        "item_ids": _unique(item_ids or []),
        "seller_ids": _unique(seller_ids or []),
        "payment_references": _unique(payment_references or []),
        "shipment_ids": _unique(shipment_ids or []),
    }


def _degraded_output(
    case_id: str,
    *,
    reason: str,
    evidence_refs: list[str],
    affected_entities: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    out = insufficient_evidence_output(
        case_id, reason=reason, evidence_refs=evidence_refs
    )
    if affected_entities is not None:
        out["affected_entities"] = affected_entities
    return out


def _classify_refund_case(
    case: dict[str, Any],
    refunds: list[dict[str, Any]],
) -> dict[str, Any] | tuple[str, None]:
    """Classify refund_failed or refund_pending; returns (degrade_reason, None) if uncertain."""
    failed = [r for r in refunds if r.get("status") == "failed"]
    if failed:
        refund_lines = [
            {
                "reason_code": "FAILED_REFUND_REISSUE",
                "amount_brl": round(float(r["amount"]), 2),
                "entity_id": str(r["refund_id"]),
            }
            for r in failed
            if r.get("refund_id") is not None and r.get("amount") is not None
        ]
        if not refund_lines:
            return ("FAILED_REFUND_MISSING_FIELDS", None)
        total_refund = round(sum(line["amount_brl"] for line in refund_lines), 2)
        if total_refund <= 0:
            return ("FAILED_REFUND_NONPOSITIVE_AMOUNT", None)
        return {
            "primary_issue": "refund_failed",
            "case_status": "action_required",
            "confidence": HIGH_CONFIDENCE,
            "cause_code": "REFUND_PROCESSING_FAILED",
            "responsible_parties": [{"party_type": "payment_provider", "party_id": None}],
            "recommended_refund_brl": total_refund,
            "refund_lines": refund_lines,
            "resolution_actions": ["REISSUE_FAILED_REFUND"],
            "policy_topic": "refund_sla",
        }

    pending = [r for r in refunds if r.get("status") == "pending"]
    if pending:
        received_at = case.get("received_at")
        if not received_at:
            return ("MISSING_CASE_RECEIVED_AT", None)
        received_dt = _parse_naive_utc(str(received_at))
        for r in pending:
            expected_by = r.get("expected_by")
            if not expected_by:
                return ("REFUND_PENDING_MISSING_EXPECTED_BY", None)
            if received_dt > _parse_naive_utc(str(expected_by)):
                return ("REFUND_PENDING_SLA_EXCEEDED", None)
        return {
            "primary_issue": "refund_pending",
            "case_status": "no_action",
            "confidence": HIGH_CONFIDENCE,
            "cause_code": "REFUND_PENDING_WITHIN_SLA",
            "responsible_parties": [{"party_type": "payment_provider", "party_id": None}],
            "recommended_refund_brl": 0.0,
            "refund_lines": [],
            "resolution_actions": ["INFORM_REFUND_EXPECTED_DATE"],
            "policy_topic": "refund_sla",
        }

    return ("UNKNOWN_REFUND_STATUS", None)


def _classify_payment_case(
    case: dict[str, Any],
    order_id: str,
    order_res: _OrderResult,
    pay_res: _PaymentResult,
) -> dict[str, Any] | None:
    """Classify the 5 payment/canceled/unavailable issues per business policy priority."""
    order_status = str(order_res.order_data.get("order_status") or "")
    captured = pay_res.captured_payments
    captured_total = pay_res.captured_total

    # 1 & 2: Canceled or unavailable orders paid (after confirming refunds == [])
    if order_status == "canceled" and captured_total > 0:
        return {
            "primary_issue": "canceled_order_paid",
            "case_status": "action_required",
            "confidence": HIGH_CONFIDENCE,
            "cause_code": "CANCELED_ORDER_CAPTURED",
            "responsible_parties": [{"party_type": "platform", "party_id": None}],
            "recommended_refund_brl": captured_total,
            "refund_lines": [
                {
                    "reason_code": "CANCELED_ORDER_FULL_REFUND",
                    "amount_brl": captured_total,
                    "entity_id": order_id,
                }
            ],
            "resolution_actions": ["ISSUE_FULL_REFUND"],
            "policy_topic": "refund",
        }

    if order_status == "unavailable" and captured_total > 0:
        return {
            "primary_issue": "unavailable_order_paid",
            "case_status": "action_required",
            "confidence": HIGH_CONFIDENCE,
            "cause_code": "ITEM_UNAVAILABLE_AFTER_PAYMENT",
            "responsible_parties": [{"party_type": "platform", "party_id": None}],
            "recommended_refund_brl": captured_total,
            "refund_lines": [
                {
                    "reason_code": "UNAVAILABLE_ORDER_FULL_REFUND",
                    "amount_brl": captured_total,
                    "entity_id": order_id,
                }
            ],
            "resolution_actions": ["ISSUE_FULL_REFUND"],
            "policy_topic": "refund",
        }

    # 3: Duplicate capture (same authorization_id and payment_value)
    dup_payments = _find_duplicate_captures(captured)
    if dup_payments:
        refund_lines = [
            {
                "reason_code": "DUPLICATE_CAPTURE_REFUND",
                "amount_brl": round(float(p["payment_value"]), 2),
                "entity_id": str(p["payment_reference"]),
            }
            for p in dup_payments
        ]
        total_refund = round(sum(line["amount_brl"] for line in refund_lines), 2)
        return {
            "primary_issue": "duplicate_charge",
            "case_status": "action_required",
            "confidence": HIGH_CONFIDENCE,
            "cause_code": "DUPLICATE_PAYMENT_CAPTURE",
            "responsible_parties": [{"party_type": "payment_provider", "party_id": None}],
            "recommended_refund_brl": total_refund,
            "refund_lines": refund_lines,
            "resolution_actions": ["REFUND_DUPLICATE_CAPTURE"],
            "policy_topic": "payments",
        }

    # 4: Overcharge (captured total exceeds items price + freight)
    overcharge = round(captured_total - pay_res.items_total, 2)
    if pay_res.items and overcharge > REFUND_TOLERANCE_BRL:
        target_payment = max(
            captured,
            key=lambda p: (
                float(p.get("payment_value", 0.0)),
                int(p.get("payment_sequential", 0)),
            ),
        )
        return {
            "primary_issue": "payment_mismatch",
            "case_status": "action_required",
            "confidence": HIGH_CONFIDENCE,
            "cause_code": "OVERCHARGE_CAPTURE_MISMATCH",
            "responsible_parties": [{"party_type": "payment_provider", "party_id": None}],
            "recommended_refund_brl": overcharge,
            "refund_lines": [
                {
                    "reason_code": "OVERCHARGE_DIFFERENCE_REFUND",
                    "amount_brl": overcharge,
                    "entity_id": str(target_payment["payment_reference"]),
                }
            ],
            "resolution_actions": ["REFUND_OVERCHARGE_DIFFERENCE"],
            "policy_topic": "payments",
        }

    # 5: Valid split payment (multiple captures whose sum matches items + freight)
    if (
        len(captured) > 1
        and pay_res.items
        and abs(captured_total - pay_res.items_total) <= REFUND_TOLERANCE_BRL
    ):
        customer_id = case.get("customer_id") or order_res.order_data.get("customer_id")
        party = (
            {"party_type": "customer", "party_id": str(customer_id)}
            if customer_id
            else {"party_type": "unknown", "party_id": None}
        )
        return {
            "primary_issue": "valid_split_payment",
            "case_status": "no_action",
            "confidence": HIGH_CONFIDENCE,
            "cause_code": "VALID_SPLIT_PAYMENT",
            "responsible_parties": [party],
            "recommended_refund_brl": 0.0,
            "refund_lines": [],
            "resolution_actions": ["EXPLAIN_SPLIT_PAYMENT"],
            "policy_topic": "payments",
        }

    return None


def _classify_delivery_case(
    case: dict[str, Any],
    order_id: str,
    order_res: _OrderResult,
    ship_res: _ShipmentResult,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str | None]:
    """Classify late_delivery_seller, late_delivery_logistics, or unsupported_claim."""
    ship_data = ship_res.shipment_data
    ship_delivered = ship_data.get("delivered_at")
    if not ship_res.found or not ship_delivered:
        return (None, [], "SHIPMENT_NOT_DELIVERED")

    # Detect delivery_date source conflict between order record and authoritative shipment
    order_delivered = order_res.order_data.get("order_delivered_customer_date")
    data_conflicts: list[dict[str, Any]] = []
    if order_delivered and str(order_delivered) != str(ship_delivered):
        data_conflicts.append(
            {
                "field": "delivered_at",
                "sources": ["order", "shipment"],
                "selected_source": "shipment",
                "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE",
            }
        )

    estimated_str = ship_data.get("estimated_delivery_date") or order_res.order_data.get(
        "order_estimated_delivery_date"
    )
    if not estimated_str:
        return (None, data_conflicts, "MISSING_ESTIMATED_DELIVERY_DATE")

    # Rule 1 (calendar day): is delivery date strictly after estimated delivery date?
    delivered_day = _parse_naive_utc(str(ship_delivered)).date()
    estimated_day = _parse_naive_utc(str(estimated_str)).date()
    if delivered_day <= estimated_day:
        customer_id = case.get("customer_id") or order_res.order_data.get("customer_id")
        party = (
            {"party_type": "customer", "party_id": str(customer_id)}
            if customer_id
            else {"party_type": "unknown", "party_id": None}
        )
        return (
            {
                "primary_issue": "unsupported_claim",
                "case_status": "no_action",
                "confidence": HIGH_CONFIDENCE,
                "cause_code": "CLAIM_CONTRADICTED_BY_DELIVERY_EVIDENCE",
                "responsible_parties": [party],
                "recommended_refund_brl": 0.0,
                "refund_lines": [],
                "resolution_actions": ["REJECT_UNSUPPORTED_CLAIM"],
                "policy_topic": "late_delivery",
            },
            data_conflicts,
            None,
        )

    # Rule 2 (full timestamp date+time): seller handover vs latest shipping_limit_date
    handed_at_str = ship_data.get("handed_to_carrier_at")
    shipping_limits = [
        str(it["shipping_limit_date"])
        for it in ship_res.items
        if it.get("shipping_limit_date")
    ]
    if not handed_at_str or not shipping_limits:
        return (None, data_conflicts, "MISSING_HANDOVER_OR_SHIPPING_LIMIT")

    freight_total = ship_res.freight_total
    if freight_total <= 0.0:
        return (None, data_conflicts, "NONPOSITIVE_FREIGHT_TOTAL")

    handed_dt = _parse_naive_utc(str(handed_at_str))
    max_limit_dt = max(_parse_naive_utc(ts_val) for ts_val in shipping_limits)

    if handed_dt > max_limit_dt:
        late_sellers = _unique(
            [
                str(it["seller_id"])
                for it in ship_res.items
                if it.get("seller_id")
                and it.get("shipping_limit_date")
                and handed_dt > _parse_naive_utc(str(it["shipping_limit_date"]))
            ]
        ) or list(ship_res.seller_ids)
        if not late_sellers:
            return (None, data_conflicts, "MISSING_LATE_SELLER_ID")
        return (
            {
                "primary_issue": "late_delivery_seller",
                "case_status": "action_required",
                "confidence": HIGH_CONFIDENCE,
                "cause_code": "SELLER_LATE_HANDOVER",
                "responsible_parties": [
                    {"party_type": "seller", "party_id": sid} for sid in late_sellers
                ],
                "recommended_refund_brl": freight_total,
                "refund_lines": [
                    {
                        "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                        "amount_brl": freight_total,
                        "entity_id": order_id,
                    }
                ],
                "resolution_actions": ["REFUND_FREIGHT"],
                "policy_topic": "late_delivery",
            },
            data_conflicts,
            None,
        )

    carrier_id = ship_data.get("carrier_id")
    if not carrier_id:
        return (None, data_conflicts, "MISSING_CARRIER_ID")
    return (
        {
            "primary_issue": "late_delivery_logistics",
            "case_status": "action_required",
            "confidence": HIGH_CONFIDENCE,
            "cause_code": "CARRIER_DELIVERY_DELAY",
            "responsible_parties": [
                {"party_type": "logistics_provider", "party_id": str(carrier_id)}
            ],
            "recommended_refund_brl": freight_total,
            "refund_lines": [
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                    "amount_brl": freight_total,
                    "entity_id": order_id,
                }
            ],
            "resolution_actions": ["REFUND_FREIGHT"],
            "policy_topic": "late_delivery",
        },
        data_conflicts,
        None,
    )


def _verify_output(
    case_id: str,
    draft: dict[str, Any],
    consumed_refs: list[str],
    ts: _TraceSession,
    *,
    expected_freight_brl: float | None = None,
) -> dict[str, Any]:
    """Cross-check invariants; downgrade to needs_investigation on any mismatch."""
    assessment = draft.get("assessment", {})
    primary_issue = assessment.get("primary_issue")
    case_status = assessment.get("case_status")
    confidence = assessment.get("confidence", -1)
    fin = draft.get("financial_resolution", {})
    refund = float(fin.get("recommended_refund_brl", -1))
    lines = fin.get("refund_lines", [])
    actions = draft.get("resolution_actions", [])
    refs = draft.get("evidence_refs", [])
    entities = draft.get("affected_entities", {})
    parties = draft.get("root_cause_analysis", {}).get("responsible_parties", [])
    conflicts = draft.get("data_conflicts", [])

    failure: str | None = None
    lines_sum = round(sum(float(line["amount_brl"]) for line in lines), 2)
    consumed_set = set(consumed_refs)
    seller_ids_set = set(entities.get("seller_ids", []))

    if not (0.0 <= float(confidence) <= 1.0):
        failure = "INVALID_CONFIDENCE"
    elif round(refund, 2) != lines_sum:
        failure = "REFUND_SUM_MISMATCH"
    elif case_status == "no_action" and (
        refund != 0.0
        or len(lines) != 0
        or any(a.startswith(("REFUND_", "ISSUE_", "REISSUE_")) for a in actions)
    ):
        failure = "NO_ACTION_WITH_REFUND"
    elif case_status == "action_required" and (
        refund <= 0.0 or len(lines) == 0 or len(actions) == 0
    ):
        failure = "ACTION_REQUIRED_MISSING_RESOLUTION"
    elif case_status == "needs_investigation" and (
        refund != 0.0 or len(lines) != 0 or float(confidence) > 0.4
    ):
        failure = "NEEDS_INVESTIGATION_INCONSISTENT"
    elif primary_issue == "insufficient_evidence" and (
        case_status != "needs_investigation"
        or float(confidence) > 0.4
        or refund != 0.0
        or len(lines) != 0
    ):
        failure = "INSUFFICIENT_EVIDENCE_HIGH_CONFIDENCE"
    elif len(refs) != len(set(refs)) or any(r not in consumed_set for r in refs):
        failure = "UNCONSUMED_EVIDENCE_REF"
    elif len(actions) != len(set(actions)):
        failure = "DUPLICATE_RESOLUTION_ACTIONS"
    elif any(
        p.get("party_type") == "seller"
        and (
            not p.get("party_id")
            or not seller_ids_set
            or str(p.get("party_id")) not in seller_ids_set
        )
        for p in parties
    ):
        failure = "INVALID_SELLER_RESPONSIBILITY"
    elif any(
        p.get("party_type") == "logistics_provider" and not p.get("party_id")
        for p in parties
    ):
        failure = "INVALID_LOGISTICS_RESPONSIBILITY"
    elif primary_issue in ("late_delivery_seller", "late_delivery_logistics") and (
        not entities.get("shipment_ids")
        or (
            expected_freight_brl is not None
            and round(refund, 2) != round(expected_freight_brl, 2)
        )
        or (
            primary_issue == "late_delivery_seller"
            and not any(p.get("party_type") == "seller" for p in parties)
        )
    ):
        failure = "INVALID_LATE_DELIVERY_RESOLUTION"
    elif any(
        not isinstance(c, dict)
        or not c.get("field")
        or not c.get("resolution_code")
        or not isinstance(c.get("sources"), list)
        or len(c["sources"]) < 2
        or len(c["sources"]) != len(set(c["sources"]))
        for c in conflicts
    ):
        failure = "INVALID_DATA_CONFLICTS"

    if failure is not None:
        safe_refs = [r for r in _unique(refs) if r in consumed_set][:30]
        downgraded = _degraded_output(
            case_id,
            reason=f"VERIFIER_{failure}",
            evidence_refs=safe_refs,
            affected_entities=entities if isinstance(entities, dict) else None,
        )
        ts.verification_completed(f"DOWNGRADED_{failure}", safe_refs)
        return downgraded

    ts.verification_completed("PASS", refs)
    return draft


def _assemble_output(
    case_id: str,
    decision: dict[str, Any],
    entities: dict[str, list[str]],
    cited_refs: list[str],
    data_conflicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": decision["primary_issue"],
            "case_status": decision["case_status"],
            "confidence": decision["confidence"],
        },
        "affected_entities": entities,
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": decision["cause_code"], "rank": 1}],
            "responsible_parties": decision["responsible_parties"],
        },
        "evidence_refs": _unique(cited_refs)[:30],
        "data_conflicts": data_conflicts or [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": decision["recommended_refund_brl"],
            "refund_lines": decision["refund_lines"],
        },
        "resolution_actions": decision["resolution_actions"],
    }


async def _finalize_refund_case(
    case: dict[str, Any],
    case_id: str,
    order_id: str,
    order_res: _OrderResult,
    refund_res: _RefundResult,
    pay_res: _PaymentResult | None,
    gateway: ResilientGateway,
    ts: _TraceSession,
) -> dict[str, Any]:
    """Handle refund_pending / refund_failed with payment refs and refund_sla policy."""
    cited_refs = [r for r in [order_res.order_ref] if r] + list(refund_res.refs)

    if pay_res is None:
        pay_res = await _run_payment_agent(
            case_id, order_id, gateway, ts, need_items=False
        )
    if pay_res.ok and pay_res.pay_ref:
        cited_refs.append(pay_res.pay_ref)
        payment_references = pay_res.payment_references
    else:
        payment_references = _unique(
            [
                str(r["payment_reference"])
                for r in refund_res.refunds
                if r.get("payment_reference")
            ]
        )

    entities = _build_entities(
        order_id, order_found=True, payment_references=payment_references
    )
    if not pay_res.ok:
        draft = _degraded_output(
            case_id,
            reason=pay_res.failure_reason or "PAYMENT_LOOKUP_FAILED",
            evidence_refs=_unique(cited_refs),
            affected_entities=entities,
        )
        return _verify_output(case_id, draft, ts.consumed_refs, ts)

    classified = _classify_refund_case(case, refund_res.refunds)
    if isinstance(classified, tuple):
        draft = _degraded_output(
            case_id,
            reason=classified[0],
            evidence_refs=_unique(cited_refs),
            affected_entities=entities,
        )
        return _verify_output(case_id, draft, ts.consumed_refs, ts)

    policy_res = await _run_policy_agent(
        case_id, classified["policy_topic"], gateway, ts
    )
    if not policy_res.ok or policy_res.ref is None:
        draft = _degraded_output(
            case_id,
            reason=policy_res.failure_reason or "POLICY_LOOKUP_FAILED",
            evidence_refs=_unique(cited_refs),
            affected_entities=entities,
        )
        return _verify_output(case_id, draft, ts.consumed_refs, ts)
    cited_refs.append(policy_res.ref)

    draft = _assemble_output(case_id, classified, entities, cited_refs)
    return _verify_output(case_id, draft, ts.consumed_refs, ts)


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Investigate an e-commerce dispute strictly from MCP evidence across specialist agents."""
    case_id = str(case["case_id"])
    ts = _TraceSession(case_id=case_id, trace=trace)

    referenced_orders = case.get("referenced_order_ids") or []
    order_id = str(referenced_orders[0]) if referenced_orders else None

    # 1. Order Agent (order_found=False stops immediately with absence evidence)
    order_res = await _run_order_agent(case_id, order_id, gateway, ts)
    if not order_res.ok or not order_res.found:
        reason = (
            order_res.failure_reason or "ORDER_LOOKUP_FAILED"
            if not order_res.ok
            else "ORDER_NOT_FOUND"
        )
        draft = _degraded_output(
            case_id,
            reason=reason,
            evidence_refs=order_res.refs,
            affected_entities=_build_entities(order_id, order_found=False),
        )
        return _verify_output(case_id, draft, ts.consumed_refs, ts)

    assert order_id is not None
    order_status = str(order_res.order_data.get("order_status") or "")

    # 2. Canceled / unavailable path: check refunds first, then payments
    if order_status in ("canceled", "unavailable"):
        refund_res = await _run_refund_agent(case_id, order_id, gateway, ts)
        if not refund_res.ok:
            draft = _degraded_output(
                case_id,
                reason=refund_res.failure_reason or "REFUND_LOOKUP_FAILED",
                evidence_refs=_unique(order_res.refs),
                affected_entities=_build_entities(
                    order_id,
                    order_found=True,
                    item_ids=order_res.item_ids,
                    seller_ids=order_res.seller_ids,
                ),
            )
            return _verify_output(case_id, draft, ts.consumed_refs, ts)

        if refund_res.refunds:
            return await _finalize_refund_case(
                case, case_id, order_id, order_res, refund_res, None, gateway, ts
            )

        pay_res = await _run_payment_agent(
            case_id, order_id, gateway, ts, need_items=True
        )
        cited_refs = _unique(order_res.refs + refund_res.refs + pay_res.refs)
        entities = _build_entities(
            order_id,
            order_found=True,
            item_ids=pay_res.item_ids or order_res.item_ids,
            seller_ids=pay_res.seller_ids or order_res.seller_ids,
            payment_references=pay_res.payment_references,
        )
        if not pay_res.ok:
            draft = _degraded_output(
                case_id,
                reason=pay_res.failure_reason or "PAYMENT_LOOKUP_FAILED",
                evidence_refs=cited_refs,
                affected_entities=entities,
            )
            return _verify_output(case_id, draft, ts.consumed_refs, ts)

        decision = _classify_payment_case(case, order_id, order_res, pay_res)
        if decision is None:
            draft = _degraded_output(
                case_id,
                reason="UNRESOLVED_CANCELED_OR_UNAVAILABLE_ORDER",
                evidence_refs=cited_refs,
                affected_entities=entities,
            )
            return _verify_output(case_id, draft, ts.consumed_refs, ts)

        policy_res = await _run_policy_agent(
            case_id, decision["policy_topic"], gateway, ts
        )
        if not policy_res.ok or policy_res.ref is None:
            draft = _degraded_output(
                case_id,
                reason=policy_res.failure_reason or "POLICY_LOOKUP_FAILED",
                evidence_refs=cited_refs,
                affected_entities=entities,
            )
            return _verify_output(case_id, draft, ts.consumed_refs, ts)
        cited_refs.append(policy_res.ref)

        draft = _assemble_output(case_id, decision, entities, cited_refs)
        return _verify_output(case_id, draft, ts.consumed_refs, ts)

    # 3. Other orders (e.g. delivered): check payment anomalies first
    pay_res = await _run_payment_agent(case_id, order_id, gateway, ts, need_items=True)
    if not pay_res.ok:
        draft = _degraded_output(
            case_id,
            reason=pay_res.failure_reason or "PAYMENT_LOOKUP_FAILED",
            evidence_refs=_unique(order_res.refs + pay_res.refs),
            affected_entities=_build_entities(
                order_id,
                order_found=True,
                item_ids=order_res.item_ids,
                seller_ids=order_res.seller_ids,
                payment_references=pay_res.payment_references,
            ),
        )
        return _verify_output(case_id, draft, ts.consumed_refs, ts)

    decision = _classify_payment_case(case, order_id, order_res, pay_res)
    if decision is not None:
        cited_refs = _unique(order_res.refs + pay_res.refs)
        entities = _build_entities(
            order_id,
            order_found=True,
            item_ids=pay_res.item_ids or order_res.item_ids,
            seller_ids=pay_res.seller_ids or order_res.seller_ids,
            payment_references=pay_res.payment_references,
        )
        policy_res = await _run_policy_agent(
            case_id, decision["policy_topic"], gateway, ts
        )
        if not policy_res.ok or policy_res.ref is None:
            draft = _degraded_output(
                case_id,
                reason=policy_res.failure_reason or "POLICY_LOOKUP_FAILED",
                evidence_refs=cited_refs,
                affected_entities=entities,
            )
            return _verify_output(case_id, draft, ts.consumed_refs, ts)
        cited_refs.append(policy_res.ref)
        draft = _assemble_output(case_id, decision, entities, cited_refs)
        return _verify_output(case_id, draft, ts.consumed_refs, ts)

    # 4. No payment anomaly: ensure no refund record exists before shipment investigation
    refund_res = await _run_refund_agent(case_id, order_id, gateway, ts)
    if not refund_res.ok:
        draft = _degraded_output(
            case_id,
            reason=refund_res.failure_reason or "REFUND_LOOKUP_FAILED",
            evidence_refs=_unique(order_res.refs),
            affected_entities=_build_entities(
                order_id,
                order_found=True,
                item_ids=order_res.item_ids,
                seller_ids=order_res.seller_ids,
            ),
        )
        return _verify_output(case_id, draft, ts.consumed_refs, ts)

    if refund_res.refunds:
        return await _finalize_refund_case(
            case, case_id, order_id, order_res, refund_res, pay_res, gateway, ts
        )

    # 5. Shipment Agent: evaluate delivery timeliness, responsibility, and source conflicts
    ship_res = await _run_shipment_agent(case_id, order_id, gateway, ts)
    # Only cite order, item, shipment, and policy refs relevant to delivery conclusions.
    delivery_refs = _unique(
        [r for r in [order_res.order_ref, order_res.items_ref] if r] + ship_res.refs
    )
    entities = _build_entities(
        order_id,
        order_found=True,
        item_ids=ship_res.item_ids or order_res.item_ids,
        seller_ids=ship_res.seller_ids or order_res.seller_ids,
        shipment_ids=ship_res.shipment_ids,
    )
    if not ship_res.ok:
        draft = _degraded_output(
            case_id,
            reason=ship_res.failure_reason or "SHIPMENT_LOOKUP_FAILED",
            evidence_refs=delivery_refs,
            affected_entities=entities,
        )
        return _verify_output(case_id, draft, ts.consumed_refs, ts)

    deliv_decision, data_conflicts, err_reason = _classify_delivery_case(
        case, order_id, order_res, ship_res
    )
    if deliv_decision is None:
        draft = _degraded_output(
            case_id,
            reason=err_reason or "UNRESOLVED_DELIVERY_CASE",
            evidence_refs=delivery_refs,
            affected_entities=entities,
        )
        return _verify_output(case_id, draft, ts.consumed_refs, ts)

    policy_res = await _run_policy_agent(
        case_id, deliv_decision["policy_topic"], gateway, ts
    )
    if not policy_res.ok or policy_res.ref is None:
        draft = _degraded_output(
            case_id,
            reason=policy_res.failure_reason or "POLICY_LOOKUP_FAILED",
            evidence_refs=delivery_refs,
            affected_entities=entities,
        )
        return _verify_output(case_id, draft, ts.consumed_refs, ts)
    delivery_refs.append(policy_res.ref)

    if data_conflicts:
        ds_policy_res = await _run_policy_agent(case_id, "data_sources", gateway, ts)
        if not ds_policy_res.ok or ds_policy_res.ref is None:
            draft = _degraded_output(
                case_id,
                reason=ds_policy_res.failure_reason or "DATA_SOURCES_POLICY_FAILED",
                evidence_refs=delivery_refs,
                affected_entities=entities,
            )
            return _verify_output(case_id, draft, ts.consumed_refs, ts)
        delivery_refs.append(ds_policy_res.ref)

    draft = _assemble_output(
        case_id, deliv_decision, entities, delivery_refs, data_conflicts=data_conflicts
    )
    expected_freight = (
        ship_res.freight_total
        if deliv_decision["primary_issue"]
        in ("late_delivery_seller", "late_delivery_logistics")
        else None
    )
    return _verify_output(
        case_id,
        draft,
        ts.consumed_refs,
        ts,
        expected_freight_brl=expected_freight,
    )

"""
Reconciliation of what PayPal says it captured against what we quoted.

A capture only counts as paid when status is COMPLETED *and* the amount, currency and
custom_id all match the order. Anything else is pending, denied, or a mismatch for review.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum

from packages.domain.money import MoneyError, value_to_cents


class CaptureOutcome(str, Enum):
    COMPLETED = "completed"
    PENDING = "pending"
    DENIED = "denied"
    MISMATCH = "mismatch"


@dataclass(frozen=True)
class ReconcileResult:
    outcome: CaptureOutcome
    captured_cents: int | None
    reasons: tuple[str, ...] = ()


_DENIED = frozenset({"DECLINED", "DENIED", "FAILED", "VOIDED"})


def reconcile_capture(
    *,
    expected_order_id: str,
    expected_total_cents: int,
    expected_currency: str,
    status: str,
    amount_value: str,
    currency: str,
    custom_id: str | None,
) -> ReconcileResult:
    reasons: list[str] = []
    try:
        captured = value_to_cents(amount_value)
    except MoneyError:
        return ReconcileResult(CaptureOutcome.MISMATCH, None, (f"unparseable amount {amount_value!r}",))

    if captured != expected_total_cents:
        reasons.append(f"amount {captured} != quoted {expected_total_cents}")
    if currency != expected_currency:
        reasons.append(f"currency {currency} != {expected_currency}")
    if custom_id != expected_order_id:
        reasons.append(f"custom_id {custom_id!r} != order {expected_order_id!r}")
    if reasons:
        return ReconcileResult(CaptureOutcome.MISMATCH, captured, tuple(reasons))

    status = status.upper()
    if status == "COMPLETED":
        return ReconcileResult(CaptureOutcome.COMPLETED, captured)
    if status == "PENDING":
        return ReconcileResult(CaptureOutcome.PENDING, captured)
    if status in _DENIED:
        return ReconcileResult(CaptureOutcome.DENIED, captured, (f"status {status}",))
    return ReconcileResult(CaptureOutcome.MISMATCH, captured, (f"unexpected status {status}",))


# ------------------------------------------------------------------ batch settlement reconciliation


class DiscrepancyKind(str, Enum):
    MISSING_LOCALLY = "missing_locally"
    MISSING_IN_PAYPAL = "missing_in_paypal"
    AMOUNT_MISMATCH = "amount_mismatch"
    CURRENCY_MISMATCH = "currency_mismatch"
    STATUS_MISMATCH = "status_mismatch"


@dataclass(frozen=True)
class SettlementTransaction:
    """One PayPal Transaction Search capture row reduced to canonical settlement fields."""

    capture_id: str
    amount_value: str
    currency: str
    status_code: str  # PayPal Reporting uses 'S' for settled/completed, 'V'/'R'/'D' for reversed/denied
    custom_id: str | None = None


@dataclass(frozen=True)
class LedgerPayment:
    """One local payments ledger row for batch comparison against PayPal Reporting."""

    capture_id: str
    order_id: str
    amount_cents: int
    currency: str
    status: str


@dataclass(frozen=True)
class SettlementDiscrepancy:
    kind: DiscrepancyKind
    capture_id: str
    order_id: str | None
    paypal_cents: int | None
    ledger_cents: int | None
    detail: str


@dataclass(frozen=True)
class SettlementReport:
    matched_count: int
    matched_cents: int
    paypal_total_cents: int
    ledger_total_cents: int
    discrepancies: tuple[SettlementDiscrepancy, ...]

    @property
    def clean(self) -> bool:
        return len(self.discrepancies) == 0


_PAYPAL_SETTLED_CODES = frozenset({"S", "COMPLETED"})


def reconcile_settlement_batch(
    paypal_transactions: Sequence[SettlementTransaction],
    ledger_payments: Sequence[LedgerPayment],
) -> SettlementReport:
    """
    Pure batch reconciliation between PayPal Transaction Search results and the local ledger.
    Detects ghost captures (dropped webhooks), missing PayPal settlements, status drift,
    currency drift, and single-cent amount discrepancies.
    """
    ledger_by_capture = {p.capture_id: p for p in ledger_payments}
    seen_captures: set[str] = set()
    discrepancies: list[SettlementDiscrepancy] = []
    matched_count = 0
    matched_cents = 0
    paypal_total_cents = 0
    ledger_total_cents = sum(p.amount_cents for p in ledger_payments if p.status.upper() == "COMPLETED")

    for tx in paypal_transactions:
        seen_captures.add(tx.capture_id)
        local = ledger_by_capture.get(tx.capture_id)
        try:
            pp_cents = value_to_cents(tx.amount_value)
        except MoneyError:
            discrepancies.append(
                SettlementDiscrepancy(
                    kind=DiscrepancyKind.AMOUNT_MISMATCH,
                    capture_id=tx.capture_id,
                    order_id=local.order_id if local else tx.custom_id,
                    paypal_cents=None,
                    ledger_cents=local.amount_cents if local else None,
                    detail=f"Unparseable PayPal settlement amount {tx.amount_value!r}",
                )
            )
            continue

        pp_settled = tx.status_code.upper() in _PAYPAL_SETTLED_CODES
        if pp_settled:
            paypal_total_cents += pp_cents

        if local is None:
            if pp_settled:
                discrepancies.append(
                    SettlementDiscrepancy(
                        kind=DiscrepancyKind.MISSING_LOCALLY,
                        capture_id=tx.capture_id,
                        order_id=tx.custom_id,
                        paypal_cents=pp_cents,
                        ledger_cents=None,
                        detail="Captured in PayPal but missing from local ledger",
                    )
                )
            continue

        local_completed = local.status.upper() == "COMPLETED"
        if pp_settled != local_completed:
            discrepancies.append(
                SettlementDiscrepancy(
                    kind=DiscrepancyKind.STATUS_MISMATCH,
                    capture_id=tx.capture_id,
                    order_id=local.order_id,
                    paypal_cents=pp_cents,
                    ledger_cents=local.amount_cents,
                    detail=f"PayPal status {tx.status_code!r} disagrees with ledger status {local.status!r}",
                )
            )
        elif tx.currency.upper() != local.currency.upper():
            discrepancies.append(
                SettlementDiscrepancy(
                    kind=DiscrepancyKind.CURRENCY_MISMATCH,
                    capture_id=tx.capture_id,
                    order_id=local.order_id,
                    paypal_cents=pp_cents,
                    ledger_cents=local.amount_cents,
                    detail=f"PayPal currency {tx.currency} != ledger currency {local.currency}",
                )
            )
        elif pp_cents != local.amount_cents:
            discrepancies.append(
                SettlementDiscrepancy(
                    kind=DiscrepancyKind.AMOUNT_MISMATCH,
                    capture_id=tx.capture_id,
                    order_id=local.order_id,
                    paypal_cents=pp_cents,
                    ledger_cents=local.amount_cents,
                    detail=f"PayPal amount {pp_cents} != ledger amount {local.amount_cents}",
                )
            )
        elif pp_settled:
            matched_count += 1
            matched_cents += pp_cents

    for p in ledger_payments:
        if p.capture_id not in seen_captures and p.status.upper() == "COMPLETED":
            discrepancies.append(
                SettlementDiscrepancy(
                    kind=DiscrepancyKind.MISSING_IN_PAYPAL,
                    capture_id=p.capture_id,
                    order_id=p.order_id,
                    paypal_cents=None,
                    ledger_cents=p.amount_cents,
                    detail="Completed in local ledger but missing from PayPal settlement report",
                )
            )

    return SettlementReport(
        matched_count=matched_count,
        matched_cents=matched_cents,
        paypal_total_cents=paypal_total_cents,
        ledger_total_cents=ledger_total_cents,
        discrepancies=tuple(discrepancies),
    )

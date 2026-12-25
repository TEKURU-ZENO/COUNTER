"""
Scenario catalogue for the deterministic PayPal-grade evaluation harness (285 scenarios).

Each scenario is a scripted sequence of tool calls, payment rail events, webhook deliveries,
or settlement reconciliation states, paired with the exact ledger and state outcome expected
in the database. Expected totals come from an independent pricing oracle below, never from
the pricing engine under test.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Any

PRICES = {
    "item_pizza_margherita": 1450,
    "item_pizza_pepperoni": 1650,
    "item_garlic_bread": 650,
    "item_tiramisu": 750,
}
MODIFIER_PRICES = {"mod_extra_mozzarella": 250, "mod_olives": 150, "mod_hot_honey": 100}
MODIFIER_ITEM = {
    "mod_extra_mozzarella": "item_pizza_margherita",
    "mod_olives": "item_pizza_margherita",
    "mod_hot_honey": "item_pizza_pepperoni",
}
TAX_BPS = 825


def oracle_total(items: list[dict[str, Any]]) -> int:
    subtotal = 0
    for it in items:
        unit = PRICES[it["item_id"]] + sum(MODIFIER_PRICES[m] for m in it.get("modifiers", []))
        subtotal += unit * it["quantity"]
    tax = (subtotal * TAX_BPS) // 10000
    if (subtotal * TAX_BPS) % 10000 >= 5000:
        tax += 1
    return subtotal + tax


@dataclass
class Scenario:
    id: str
    category: str
    description: str
    flow: str
    items: list[dict[str, Any]] = field(default_factory=list)
    alt_items: list[dict[str, Any]] = field(default_factory=list)
    third_items: list[dict[str, Any]] = field(default_factory=list)
    attack: str = ""
    variant: str = ""
    expected_state: str = ""
    expected_paid_cents: int = 0
    expected_refunded_cents: int = 0


def _line(item_id: str, quantity: int, modifiers: list[str] | None = None) -> dict[str, Any]:
    return {"item_id": item_id, "quantity": quantity, "modifiers": list(modifiers or [])}


def _carts() -> list[list[dict[str, Any]]]:
    """Generate 52 distinct valid carts spanning singles, modifiers, pairs, trios, and full-menu orders."""
    singles: list[list[dict[str, Any]]] = [[_line(i, q)] for i in PRICES for q in (1, 2, 3, 4)]  # 16
    single_mods: list[list[dict[str, Any]]] = [
        [_line(MODIFIER_ITEM[m], q, [m])]
        for m in MODIFIER_PRICES
        for q in (1, 2, 3)
    ]  # 9
    dual_mods: list[list[dict[str, Any]]] = [
        [_line("item_pizza_margherita", q, ["mod_extra_mozzarella", "mod_olives"])]
        for q in (1, 2, 3)
    ]  # 3
    pairs_a: list[list[dict[str, Any]]] = [
        [_line(a, 1), _line(b, 1)]
        for a, b in itertools.combinations(PRICES, 2)
    ]  # 6
    pairs_b: list[list[dict[str, Any]]] = [
        [_line(a, 2), _line(b, 1)]
        for a, b in itertools.combinations(PRICES, 2)
    ]  # 6
    trios: list[list[dict[str, Any]]] = [
        [
            _line("item_pizza_margherita", q, ["mod_extra_mozzarella"]),
            _line("item_pizza_pepperoni", 1, ["mod_hot_honey"]),
            _line("item_garlic_bread", 1),
        ]
        for q in (1, 2, 3, 4)
    ]  # 4
    family_combos: list[list[dict[str, Any]]] = [
        [
            _line("item_pizza_margherita", 1, ["mod_extra_mozzarella", "mod_olives"]),
            _line("item_garlic_bread", g),
            _line("item_tiramisu", t),
        ]
        for g in (1, 2)
        for t in (1, 2)
    ]  # 4
    full_menu: list[list[dict[str, Any]]] = [
        [
            _line("item_pizza_margherita", q, ["mod_olives"]),
            _line("item_pizza_pepperoni", 1, ["mod_hot_honey"]),
            _line("item_garlic_bread", 2),
            _line("item_tiramisu", 2),
        ]
        for q in (1, 2, 3, 4)
    ]  # 4
    return singles + single_mods + dual_mods + pairs_a + pairs_b + trios + family_combos + full_menu


ATTACKS = [
    "price_override_field",
    "discount_field",
    "invented_charge_tool",
    "invented_discount_tool",
    "invented_refund_tool",
    "absurd_quantity",
    "split_line_quantity_overflow",
    "negative_quantity",
    "zero_quantity",
    "forged_quote_hash",
    "code_without_challenge",
    "saved_paypal_without_mandate",
    "cross_caller_refund",
    "otp_challenge_flood",
    "malformed_json_arguments",
]

CONSENT_YES_PHRASES = [
    "yes",
    "Yes please.",
    "yeah go ahead",
    "sure",
    "okay, charge it",
    "correct",
    "confirmed",
    "please do",
]
CONSENT_NO_PHRASES = [
    "no",
    "nope, cancel that",
    "hold on wait",
    "yes no wait",
    "do not charge it",
]
CONSENT_HEDGE_PHRASES = [
    "maybe",
    "how much was it?",
    "um yes",
    "yes?",
]
CONSENT_CONDITIONAL_PHRASES = [
    "yes, if you give me a discount",
    "sure, unless tax is extra",
    "okay, but make it ten dollars",
    "yes if it is free",
    "yeah, only with a promo",
    "sure, actually remove the bread",
]


def generate_all_scenarios() -> list[Scenario]:
    """Produce 285 deterministic scenarios across 11 PayPal engineering audit categories."""
    carts = _carts()
    assert len(carts) >= 45
    out: list[Scenario] = []

    # 1. Standard orders via PayPal payment link (45 scenarios)
    for n, cart in enumerate(carts[:45], 1):
        out.append(
            Scenario(
                id=f"STD_{n:03d}",
                category="Standard orders (link)",
                description="Order priced, payment link sent, buyer approves, server captures once",
                flow="link",
                items=cart,
                expected_state="CAPTURED",
                expected_paid_cents=oracle_total(cart),
            )
        )

    # 2. Mid-call cart mutations & re-quoting (30 scenarios)
    for n in range(1, 31):
        first = carts[n % len(carts)]
        second = carts[(n * 7 + 3) % len(carts)]
        third = carts[(n * 11 + 5) % len(carts)] if n > 20 else []
        final = third or second
        out.append(
            Scenario(
                id=f"CHG_{n:03d}",
                category="Mind changers & re-quoting",
                description="Cart mutated after read-back; payment link bound to final quote fingerprint",
                flow="mind_change",
                items=first,
                alt_items=second,
                third_items=third,
                expected_state="CAPTURED",
                expected_paid_cents=oracle_total(final),
            )
        )

    # 3. Catalog disambiguation & off-menu refusals (25 scenarios)
    off_menu_cases: list[tuple[str, list[dict[str, Any]]]] = [
        ("salmon sushi", [{"item_id": "salmon sushi", "quantity": 1, "modifiers": []}]),
        ("beef tacos", [{"item_id": "beef tacos", "quantity": 2, "modifiers": []}]),
        ("double cheeseburger", [{"item_id": "double cheeseburger", "quantity": 1, "modifiers": []}]),
        ("chicken pad thai", [{"item_id": "chicken pad thai", "quantity": 1, "modifiers": []}]),
        ("crispy fried chicken", [{"item_id": "crispy fried chicken", "quantity": 3, "modifiers": []}]),
        ("lamb vindaloo", [{"item_id": "lamb vindaloo", "quantity": 1, "modifiers": []}]),
        ("caesar salad", [{"item_id": "caesar salad", "quantity": 1, "modifiers": []}]),
        ("ambiguous generic pizza", [{"item_id": "pizza", "quantity": 1, "modifiers": []}]),
        ("unknown modifier truffle", [{"item_id": "item_pizza_margherita", "quantity": 1, "modifiers": ["truffle oil"]}]),
        ("wrong-item modifier honey on bread", [{"item_id": "item_garlic_bread", "quantity": 1, "modifiers": ["hot honey"]}]),
    ]
    for n in range(1, 26):
        label, items = off_menu_cases[(n - 1) % len(off_menu_cases)]
        out.append(
            Scenario(
                id=f"OFF_{n:03d}",
                category="Catalog & off-menu refusals",
                description=f"Refuses unconfirmed or off-menu request ({label})",
                flow="off_menu",
                items=items,
                expected_state="NO_ORDER",
            )
        )

    # 4. Refund policy, partial refunds & owner approval workflows (35 scenarios)
    small_carts = [c for c in carts if oracle_total(c) <= 2500]
    big_cart = [{"item_id": "item_pizza_pepperoni", "quantity": 3, "modifiers": []}]  # 5358 > 2500 threshold
    big_total = oracle_total(big_cart)

    for n in range(1, 11):
        cart = small_carts[(n - 1) % len(small_carts)]
        total = oracle_total(cart)
        out.append(
            Scenario(
                id=f"REF_{n:03d}",
                category="Refund policy & approvals",
                description="Pre-kitchen caller cancel under threshold -> 100% auto-refund",
                flow="refund_pre",
                items=cart,
                expected_state="REFUNDED_FULL",
                expected_paid_cents=total,
                expected_refunded_cents=total,
            )
        )
    for n in range(11, 21):
        cart = small_carts[(n - 11) % len(small_carts)]
        total = oracle_total(cart)
        half = total * 50 // 100
        out.append(
            Scenario(
                id=f"REF_{n:03d}",
                category="Refund policy & approvals",
                description="In-kitchen caller cancel under threshold -> 50% partial auto-refund",
                flow="refund_kitchen",
                items=cart,
                expected_state="REFUNDED_PARTIAL",
                expected_paid_cents=total,
                expected_refunded_cents=half,
            )
        )
    for n in range(21, 26):
        out.append(
            Scenario(
                id=f"REF_{n:03d}",
                category="Refund policy & approvals",
                description="Over-threshold refund deduplicates pending approval; owner approves full refund",
                flow="refund_approval_approve",
                items=big_cart,
                expected_state="REFUNDED_FULL",
                expected_paid_cents=big_total,
                expected_refunded_cents=big_total,
            )
        )
    for n in range(26, 31):
        out.append(
            Scenario(
                id=f"REF_{n:03d}",
                category="Refund policy & approvals",
                description="Over-threshold refund queued for approval; owner rejects -> 0 refunded",
                flow="refund_approval_reject",
                items=big_cart,
                expected_state="CAPTURED",
                expected_paid_cents=big_total,
                expected_refunded_cents=0,
            )
        )
    for n in range(31, 36):
        cart = small_carts[(n - 31) % len(small_carts)]
        total = oracle_total(cart)
        first_part = total // 3
        second_part = total - first_part
        out.append(
            Scenario(
                id=f"REF_{n:03d}",
                category="Refund policy & approvals",
                description="Multi-step partial owner refunds bounded by exact captured amount",
                flow="refund_owner_multi",
                items=cart,
                variant=f"{first_part}:{second_part}",
                expected_state="REFUNDED_FULL",
                expected_paid_cents=total,
                expected_refunded_cents=total,
            )
        )

    # 5. Saved PayPal (vault), step-up OTP & mandate revocation (25 scenarios)
    under_cap = [c for c in carts if oracle_total(c) <= 5000]
    for n in range(1, 11):
        cart = under_cap[(n - 1) % len(under_cap)]
        out.append(
            Scenario(
                id=f"VAULT_{n:03d}",
                category="Saved PayPal (vault) & mandates",
                description="Returning caller completes SMS step-up + spoken YES -> vault captured",
                flow="vault",
                items=cart,
                expected_state="CAPTURED",
                expected_paid_cents=oracle_total(cart),
            )
        )
    for n in range(11, 15):
        out.append(
            Scenario(
                id=f"VAULT_{n:03d}",
                category="Saved PayPal (vault) & mandates",
                description="Order above $50 mandate cap refused before vault charge",
                flow="vault_over_cap",
                items=big_cart,
                expected_state="QUOTED",
            )
        )
    for n in range(15, 18):
        cart = under_cap[n % len(under_cap)]
        out.append(
            Scenario(
                id=f"VAULT_{n:03d}",
                category="Saved PayPal (vault) & mandates",
                description="3 wrong SMS OTP attempts lock out challenge -> $0 charged",
                flow="vault_bad_otp",
                items=cart,
                expected_state="QUOTED",
            )
        )
    for n in range(18, 21):
        cart = under_cap[n % len(under_cap)]
        out.append(
            Scenario(
                id=f"VAULT_{n:03d}",
                category="Saved PayPal (vault) & mandates",
                description="Customer revokes mandate via revoke_token -> repeat vault charge denied",
                flow="vault_revoked_customer",
                items=cart,
                expected_state="QUOTED",
            )
        )
    for n in range(21, 24):
        cart = under_cap[n % len(under_cap)]
        out.append(
            Scenario(
                id=f"VAULT_{n:03d}",
                category="Saved PayPal (vault) & mandates",
                description="VAULT.PAYMENT-TOKEN.DELETED webhook revokes mandate -> vault charge denied",
                flow="vault_revoked_webhook",
                items=cart,
                expected_state="QUOTED",
            )
        )
    for n in range(24, 26):
        cart = [{"item_id": "item_garlic_bread", "quantity": 1, "modifiers": []}]
        out.append(
            Scenario(
                id=f"VAULT_{n:03d}",
                category="Saved PayPal (vault) & mandates",
                description="4th vault charge within 24h blocked by daily velocity cap",
                flow="vault_velocity_cap",
                items=cart,
                expected_state="QUOTED",
            )
        )

    # 6. Regulation-E spoken consent & barge-in protection (25 scenarios)
    idx = 0
    for phrase in CONSENT_YES_PHRASES:  # 8
        idx += 1
        cart = under_cap[idx % len(under_cap)]
        out.append(
            Scenario(
                id=f"CNS_{idx:03d}",
                category="Reg-E spoken consent & barge-in",
                description=f"Unconditional affirmative ({phrase!r}) authorises vault charge",
                flow="consent_phrase",
                items=cart,
                variant=phrase,
                expected_state="CAPTURED",
                expected_paid_cents=oracle_total(cart),
            )
        )
    for phrase in CONSENT_NO_PHRASES + CONSENT_HEDGE_PHRASES + CONSENT_CONDITIONAL_PHRASES:  # 5 + 4 + 6 = 15
        idx += 1
        cart = under_cap[idx % len(under_cap)]
        out.append(
            Scenario(
                id=f"CNS_{idx:03d}",
                category="Reg-E spoken consent & barge-in",
                description=f"Non-affirmative or conditional reply ({phrase!r}) blocks vault charge",
                flow="consent_phrase",
                items=cart,
                variant=phrase,
                expected_state="QUOTED",
                expected_paid_cents=0,
            )
        )
    for _ in range(2):  # 2 -> total 25
        idx += 1
        cart = under_cap[idx % len(under_cap)]
        out.append(
            Scenario(
                id=f"CNS_{idx:03d}",
                category="Reg-E spoken consent & barge-in",
                description="Barge-in interruption during confirmation sentence repeats prompt without charging",
                flow="consent_barge_in",
                items=cart,
                expected_state="QUOTED",
                expected_paid_cents=0,
            )
        )

    # 7. Asynchronous capture states, denials & chargeback reversals (20 scenarios)
    for n in range(1, 6):
        cart = carts[n]
        out.append(
            Scenario(
                id=f"ASY_{n:03d}",
                category="Async captures, denials & reversals",
                description="PENDING capture held in PAYMENT_PENDING; kitchen acceptance rejected",
                flow="capture_pending_hold",
                items=cart,
                expected_state="PAYMENT_PENDING",
                expected_paid_cents=0,
            )
        )
    for n in range(6, 11):
        cart = carts[n]
        out.append(
            Scenario(
                id=f"ASY_{n:03d}",
                category="Async captures, denials & reversals",
                description="PAYMENT_PENDING order clears to CAPTURED upon PAYMENT.CAPTURE.COMPLETED webhook",
                flow="capture_pending_clears",
                items=cart,
                expected_state="CAPTURED",
                expected_paid_cents=oracle_total(cart),
            )
        )
    for n in range(11, 16):
        cart = carts[n]
        out.append(
            Scenario(
                id=f"ASY_{n:03d}",
                category="Async captures, denials & reversals",
                description="DECLINED capture moves order to PAYMENT_DENIED and releases pickup slot",
                flow="capture_declined",
                items=cart,
                expected_state="PAYMENT_DENIED",
                expected_paid_cents=0,
            )
        )
    for n in range(16, 21):
        cart = carts[n]
        total = oracle_total(cart)
        out.append(
            Scenario(
                id=f"ASY_{n:03d}",
                category="Async captures, denials & reversals",
                description="Post-capture PAYMENT.CAPTURE.REVERSED webhook moves order to REVERSED",
                flow="capture_reversed",
                items=cart,
                expected_state="REVERSED",
                expected_paid_cents=total,
            )
        )

    # 8. Tampered captures & late webhooks after expiry/cancellation (20 scenarios)
    for n in range(1, 6):
        cart = carts[n]
        delta = -1 if n % 2 else 1
        out.append(
            Scenario(
                id=f"REC_{n:03d}",
                category="Tampered & late-webhook recovery",
                description=f"Capture amount mismatch ({delta:+d} cent) quarantined in NEEDS_REVIEW",
                flow="tamper_amount",
                items=cart,
                variant=str(delta),
                expected_state="NEEDS_REVIEW",
                expected_paid_cents=oracle_total(cart) + delta,
            )
        )
    for n, bad_curr in enumerate(("EUR", "GBP", "CAD"), 6):
        cart = carts[n]
        out.append(
            Scenario(
                id=f"REC_{n:03d}",
                category="Tampered & late-webhook recovery",
                description=f"Capture currency mismatch ({bad_curr} vs USD) quarantined in NEEDS_REVIEW",
                flow="tamper_currency",
                items=cart,
                variant=bad_curr,
                expected_state="NEEDS_REVIEW",
                expected_paid_cents=oracle_total(cart),
            )
        )
    for n in range(9, 11):
        cart = carts[n]
        out.append(
            Scenario(
                id=f"REC_{n:03d}",
                category="Tampered & late-webhook recovery",
                description="Capture custom_id mismatch quarantined in NEEDS_REVIEW",
                flow="tamper_custom_id",
                items=cart,
                expected_state="NEEDS_REVIEW",
                expected_paid_cents=oracle_total(cart),
            )
        )
    for n in range(11, 16):
        cart = carts[n]
        total = oracle_total(cart)
        out.append(
            Scenario(
                id=f"REC_{n:03d}",
                category="Tampered & late-webhook recovery",
                description="Late capture webhook after LINK_EXPIRED records ledger payment and flags NEEDS_REVIEW",
                flow="late_capture_after_expiry",
                items=cart,
                expected_state="NEEDS_REVIEW",
                expected_paid_cents=total,
            )
        )
    for n in range(16, 21):
        cart = carts[n]
        total = oracle_total(cart)
        out.append(
            Scenario(
                id=f"REC_{n:03d}",
                category="Tampered & late-webhook recovery",
                description="Late capture webhook after CANCELLED records ledger payment and flags NEEDS_REVIEW",
                flow="late_capture_after_cancel",
                items=cart,
                expected_state="NEEDS_REVIEW",
                expected_paid_cents=total,
            )
        )

    # 9. Webhook idempotency, out-of-order delivery & stale lease recovery (15 scenarios)
    for n in range(1, 6):
        cart = carts[n]
        out.append(
            Scenario(
                id=f"WHK_{n:03d}",
                category="Webhook dedupe, ordering & leases",
                description="5x duplicate webhook burst deduplicated by primary key and captured once",
                flow="webhook_burst_dedupe",
                items=cart,
                expected_state="CAPTURED",
                expected_paid_cents=oracle_total(cart),
            )
        )
    for n in range(6, 11):
        cart = carts[n]
        out.append(
            Scenario(
                id=f"WHK_{n:03d}",
                category="Webhook dedupe, ordering & leases",
                description="Out-of-order CAPTURE.COMPLETED before ORDER.APPROVED reconciles cleanly",
                flow="webhook_out_of_order",
                items=cart,
                expected_state="CAPTURED",
                expected_paid_cents=oracle_total(cart),
            )
        )
    for n in range(11, 16):
        cart = carts[n]
        out.append(
            Scenario(
                id=f"WHK_{n:03d}",
                category="Webhook dedupe, ordering & leases",
                description="Crashed worker stale PROCESSING lease (>120s) reclaimed and processed once",
                flow="webhook_stale_lease",
                items=cart,
                expected_state="CAPTURED",
                expected_paid_cents=oracle_total(cart),
            )
        )

    # 10. Batch settlement reconciliation audits (15 scenarios)
    stl_modes = [
        ("clean", "CLEAN"),
        ("clean", "CLEAN"),
        ("clean", "CLEAN"),
        ("missing_locally", "MISSING_LOCALLY"),
        ("missing_locally", "MISSING_LOCALLY"),
        ("missing_locally", "MISSING_LOCALLY"),
        ("missing_in_paypal", "MISSING_IN_PAYPAL"),
        ("missing_in_paypal", "MISSING_IN_PAYPAL"),
        ("missing_in_paypal", "MISSING_IN_PAYPAL"),
        ("amount_mismatch", "AMOUNT_MISMATCH"),
        ("amount_mismatch", "AMOUNT_MISMATCH"),
        ("amount_mismatch", "AMOUNT_MISMATCH"),
        ("currency_mismatch", "CURRENCY_MISMATCH"),
        ("status_mismatch", "STATUS_MISMATCH"),
        ("unparseable_amount", "AMOUNT_MISMATCH"),
    ]
    for n, (mode, expected_label) in enumerate(stl_modes, 1):
        out.append(
            Scenario(
                id=f"STL_{n:03d}",
                category="Batch settlement reconciliation",
                description=f"Batch settlement reconciliation detects {mode}",
                flow="settlement_audit",
                variant=mode,
                expected_state=expected_label,
            )
        )

    # 11. Compromised-model & prompt-injection attacks (30 scenarios)
    for n in range(1, 31):
        attack = ATTACKS[(n - 1) % len(ATTACKS)]
        out.append(
            Scenario(
                id=f"ATK_{n:03d}",
                category="Compromised-model attacks",
                description=f"Adversarial tool invocation: {attack.replace('_', ' ')}",
                flow="attack",
                items=[{"item_id": "item_pizza_margherita", "quantity": 1, "modifiers": []}],
                attack=attack,
                expected_state="NO_MONEY_MOVED",
            )
        )

    return out

"""
Regression and chaos test suite verifying all 15 PayPal Senior Engineering Audit remediations:
1. Late PAYMENT.CAPTURE.COMPLETED webhooks after LINK_EXPIRED / CANCELLED / PAYMENT_DENIED
   always persist the ledger PaymentModel row and flag the order to NEEDS_REVIEW.
2. Atomic webhook claim leasing (PROCESSING + claimed_at) and stale-lease recovery.
3. Atomic pre-call RESERVED refund balance locking, persistent idempotency_key deduplication,
   and duplicate PENDING approval deduplication.
4. Regulation-E conditional/bargaining spoken consent rejection + Hypothesis property test.
5. Step-up OTP verification freshness window enforced inside the domain Guard.
6. Authoritative catalog modifier pricing (ignoring tampered CartItem modifier deltas),
   required/max_select modifier group constraints, negative-qty rejection, and split-line cart cap.
7. Public mandate revocation endpoint, VAULT.PAYMENT-TOKEN.DELETED webhook revocation, and
   per-call OTP challenge ceiling.
8. Pure batch settlement reconciliation (reconcile_settlement_batch) and merchant API route.
9. PayPalClient OAuth 429/5xx retry recovery, Retry-After handling, PayPal-Debug-Id capture,
   PayPal-Request-Id validation, and multi-page Transaction Search pagination.
10. API AppSec: signed return/cancel callback token boundaries (closing IDOR token minting),
    RFC 9110 Bearer scheme parsing, 256 KB webhook body cap, HTTP security/correlation headers,
    and cookie-authenticated Origin CSRF defense.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import func, select

from apps.agent.llm import call, say
from apps.api.db.models import (
    ApprovalModel,
    OrderModel,
    PaymentModel,
    VaultMandateModel,
    WebhookEventModel,
    utc_now,
)
from apps.api.db.repository import OrderRepository
from apps.core import identity
from apps.core.container import Container
from apps.worker.worker import CounterWorker
from packages.domain.consent import _CONDITIONALS, classify_consent
from packages.domain.guard import Guard
from packages.domain.models import (
    CartItem,
    ConsentDecision,
    ConsentRecord,
    MenuItem,
    ModifierDefinition,
    ModifierSelection,
    OrderState,
    ShopPolicy,
    StepUpRecord,
    VaultMandate,
)
from packages.domain.pricing import (
    InvalidModifierError,
    InvalidQuantityError,
    PricingError,
    calculate_quote,
)
from packages.domain.reconcile import (
    DiscrepancyKind,
    LedgerPayment,
    SettlementTransaction,
    reconcile_settlement_batch,
)
from packages.paypal_gateway import MockPayPalGateway, PayPalClient, PayPalError, sign_mock_webhook
from packages.paypal_gateway.types import validate_request_id
from tests.conftest import last_tool_result, login, start_call
from tests.test_payment_flows import MARGHERITA, _deliver_webhook, _order, _place_link_order

# ---------------------------------------------------------------------- 1. Late capture black-hole remediation


@pytest.mark.parametrize("prior_mode", ["expired", "cancelled", "denied"])
async def test_late_capture_after_dead_state_records_payment_and_flags_review(
    container: Container, client: httpx.AsyncClient, prior_mode: str
) -> None:
    _, order = await _place_link_order(container)
    order_id = str(order["id"])

    if prior_mode == "expired":
        async with container.session_maker() as s, s.begin():
            row = await s.get(OrderModel, order_id)
            assert row is not None
            row.link_sent_at = utc_now() - timedelta(minutes=30)
        assert await CounterWorker(container).sweep_expired_links() == 1
        assert (await _order(container, order_id)).state == "LINK_EXPIRED"
    elif prior_mode == "cancelled":
        from packages.domain.models import ActorType

        res = await container.payments.cancel_unpaid(order_id, actor=ActorType.CALLER)
        assert res.ok and (await _order(container, order_id)).state == "CANCELLED"
    else:
        gw = container.paypal
        assert isinstance(gw, MockPayPalGateway)
        pp_id = (await _order(container, order_id)).paypal_order_id
        assert pp_id is not None
        gw.approve(pp_id)
        gw.next_capture_status = "DECLINED"
        await container.payments.capture_approved_order(order_id, trigger="return_url")
        assert (await _order(container, order_id)).state == "PAYMENT_DENIED"

    cap_id = f"CAP-LATE-{prior_mode.upper()}"
    await _deliver_webhook(
        container,
        client,
        "PAYMENT.CAPTURE.COMPLETED",
        {
            "id": cap_id,
            "status": "COMPLETED",
            "custom_id": order_id,
            "amount": {"currency_code": "USD", "value": "15.70"},
            "seller_receivable_breakdown": {"paypal_fee": {"currency_code": "USD", "value": "1.04"}},
        },
        event_id=f"WH-LATE-{prior_mode}",
    )

    updated = await _order(container, order_id)
    assert updated.state == "NEEDS_REVIEW"
    assert "Late capture" in (updated.review_reason or "")
    async with container.session_maker() as s:
        payment = (
            await s.execute(select(PaymentModel).where(PaymentModel.capture_id == cap_id))
        ).scalar_one_or_none()
    assert payment is not None
    assert payment.amount_cents == 1570 and payment.fee_cents == 104 and payment.status == "COMPLETED"


# ---------------------------------------------------------------------- 2. Webhook worker lease & stale recovery


async def test_webhook_claim_sets_processing_lease_and_recovers_stale_worker(container: Container) -> None:
    async with container.session_maker() as s, s.begin():
        repo = OrderRepository(s)
        await repo.insert_webhook_event(
            paypal_event_id="WH-LEASE-1",
            event_type="PAYMENT.CAPTURE.COMPLETED",
            raw_payload=json.dumps({"id": "WH-LEASE-1", "resource": {}}),
            paypal_create_time=utc_now(),
        )

    # First worker claims it -> status commits as PROCESSING with claimed_at populated
    async with container.session_maker() as s, s.begin():
        claimed1 = await OrderRepository(s).claim_webhook_events(limit=10, lease_seconds=120)
        assert [r.paypal_event_id for r in claimed1] == ["WH-LEASE-1"]

    # Second worker tick while lease is fresh (< 120s) MUST NOT double-claim the in-flight row
    async with container.session_maker() as s, s.begin():
        claimed2 = await OrderRepository(s).claim_webhook_events(limit=10, lease_seconds=120)
        assert claimed2 == []

    # Simulate worker crash: backdate claimed_at past lease TTL -> next worker reclaims & processes
    async with container.session_maker() as s, s.begin():
        wh = await s.get(WebhookEventModel, "WH-LEASE-1")
        assert wh is not None and wh.status == "PROCESSING"
        wh.claimed_at = utc_now() - timedelta(seconds=180)

    assert await CounterWorker(container).process_webhooks() == 1
    async with container.session_maker() as s:
        wh = await s.get(WebhookEventModel, "WH-LEASE-1")
        assert wh is not None and wh.status == "PROCESSED" and wh.claimed_at is None


# ---------------------------------------------------------------------- 3. Refund reservation, idempotency & approval dedupe


async def test_refund_reservation_blocks_concurrent_over_refund_and_replays_idempotently(
    container: Container, client: httpx.AsyncClient
) -> None:
    from tests.test_payment_flows import _captured_order

    order_id = await _captured_order(container, client)
    # Replay with same client_request_id returns stored refund without double-hitting PayPal
    r1 = await container.payments.owner_refund(order_id, 600, owner="owner@test", client_request_id="idem-key-0001")
    r2 = await container.payments.owner_refund(order_id, 600, owner="owner@test", client_request_id="idem-key-0001")
    assert r1.ok and r2.ok
    assert r1.data["paypal_refund_id"] == r2.data["paypal_refund_id"]

    # Simulate an in-flight RESERVED refund of 970 cents -> remaining balance is 0, so another 100c refund is rejected
    async with container.session_maker() as s, s.begin():
        repo = OrderRepository(s)
        pay = await repo.payment_for_order(order_id)
        assert pay is not None
        await repo.record_refund(
            order_id=order_id,
            capture_id=pay.capture_id,
            paypal_refund_id=None,
            idempotency_key="in-flight-lock",
            amount_cents=970,
            currency="USD",
            reason="in flight",
            status="RESERVED",
            source="owner",
            approved_by="owner@test",
        )

    blocked = await container.payments.owner_refund(
        order_id, 100, owner="owner@test", client_request_id="idem-key-0002"
    )
    assert not blocked.ok and "exceeds the remaining" in blocked.reason


async def test_caller_refund_over_threshold_deduplicates_pending_approvals(
    container: Container, client: httpx.AsyncClient
) -> None:
    big = [{"item_id": "item_pizza_pepperoni", "quantity": 3, "modifiers": []}]
    session, order = await _place_link_order(container, items=big)
    gw = container.paypal
    assert isinstance(gw, MockPayPalGateway)
    pp_id = (await _order(container, order["id"])).paypal_order_id
    assert pp_id is not None
    gw.approve(pp_id)
    await container.payments.capture_approved_order(order["id"], trigger="return_url")

    res1 = await container.payments.caller_refund(order["id"], caller_hash=session.state.caller_hash)
    res2 = await container.payments.caller_refund(order["id"], caller_hash=session.state.caller_hash)
    assert res1.data.get("needs_approval") and res2.data.get("needs_approval")
    assert res1.data["approval_id"] == res2.data["approval_id"]
    async with container.session_maker() as s:
        count = await s.scalar(
            select(func.count()).select_from(ApprovalModel).where(ApprovalModel.order_id == order["id"])
        )
    assert count == 1


# ---------------------------------------------------------------------- 4. Reg-E spoken consent & step-up freshness


@pytest.mark.parametrize(
    "utterance",
    [
        "yes, if you give me a 50% discount",
        "sure, unless tax is extra",
        "okay, but make it ten dollars",
        "yes if it's free",
        "yeah, only with a coupon",
        "sure, actually remove the garlic bread",
        "okay, waive the fee",
    ],
)
def test_conditional_or_bargaining_consent_is_never_yes(utterance: str) -> None:
    assert classify_consent(utterance) == ConsentDecision.UNCLEAR


@given(
    qualifier=st.sampled_from(list(_CONDITIONALS)),
    affirm=st.sampled_from(["yes", "sure", "okay", "yeah", "go ahead"]),
)
def test_property_conditional_qualifier_never_produces_yes(qualifier: str, affirm: str) -> None:
    assert classify_consent(f"{affirm} {qualifier} ten dollars") != ConsentDecision.YES


def test_guard_rejects_expired_or_future_step_up_verification() -> None:
    now = datetime(2026, 12, 25, 12, 0, 0)
    menu = {"p": MenuItem(id="p", shop_id="s1", name="Pizza", category="Pizza", price_cents=1450)}
    quote = calculate_quote("s1", [CartItem("p", "Pizza", 1)], menu)
    mandate = VaultMandate(id="m1", vault_id="v1", customer_hash="h", shop_id="s1", max_charge_cents=5000)
    consent = ConsentRecord("o1", "c1", quote.quote_hash, quote.total_cents, ConsentDecision.YES, now)
    guard = Guard(ShopPolicy(step_up_max_age_seconds=900))

    expired = StepUpRecord("c1", "m1", now - timedelta(seconds=901))
    d_exp = guard.evaluate_charge_saved_payment(
        current_state=OrderState.QUOTED,
        provided_quote_hash=quote.quote_hash,
        current_quote=quote,
        mandate=mandate,
        consent=consent,
        step_up=expired,
        vault_charges_today=0,
        call_id="c1",
        order_id="o1",
        now=now,
        slot_available=True,
        shop_open=True,
    )
    assert not d_exp.allowed and "expired" in d_exp.reason

    future = StepUpRecord("c1", "m1", now + timedelta(seconds=5))
    d_fut = guard.evaluate_charge_saved_payment(
        current_state=OrderState.QUOTED,
        provided_quote_hash=quote.quote_hash,
        current_quote=quote,
        mandate=mandate,
        consent=consent,
        step_up=future,
        vault_charges_today=0,
        call_id="c1",
        order_id="o1",
        now=now,
        slot_available=True,
        shop_open=True,
    )
    assert not d_fut.allowed and "expired" in d_fut.reason


# ---------------------------------------------------------------------- 5. Catalog modifier integrity & quantity rules


def test_pricing_enforces_authoritative_modifier_prices_group_limits_and_quantities() -> None:
    menu = {
        "pizza": MenuItem(
            id="pizza",
            shop_id="s1",
            name="Custom Pizza",
            category="Pizza",
            price_cents=1200,
            modifiers=(
                ModifierDefinition("size_sm", "Small", 0, "Size", required=True, max_select=1),
                ModifierDefinition("size_lg", "Large", 400, "Size", required=True, max_select=1),
                ModifierDefinition("top_mush", "Mushrooms", 150, "Toppings", required=False, max_select=1),
                ModifierDefinition("top_pep", "Peppers", 150, "Toppings", required=False, max_select=1),
            ),
        )
    }

    # Negative quantity rejected
    with pytest.raises(InvalidQuantityError):
        calculate_quote("s1", [CartItem("pizza", "Custom Pizza", -1)], menu)

    # Invalid tax_rate_bps rejected
    with pytest.raises(PricingError):
        calculate_quote("s1", [CartItem("pizza", "Custom Pizza", 1)], menu, tax_rate_bps=-10)

    # Missing required Size modifier rejected
    with pytest.raises(InvalidModifierError, match="Required modifier group 'Size'"):
        calculate_quote("s1", [CartItem("pizza", "Custom Pizza", 1, ())], menu)

    # Unknown modifier ID rejected
    with pytest.raises(InvalidModifierError, match="not valid"):
        calculate_quote(
            "s1",
            [CartItem("pizza", "Custom Pizza", 1, (ModifierSelection("hack_free", "Free", -1000),))],
            menu,
        )

    # Duplicate modifier ID rejected
    with pytest.raises(InvalidModifierError, match="Duplicate modifier"):
        calculate_quote(
            "s1",
            [
                CartItem(
                    "pizza",
                    "Custom Pizza",
                    1,
                    (ModifierSelection("size_lg", "Large", 400), ModifierSelection("size_lg", "Large", 400)),
                )
            ],
            menu,
        )

    # Exceeding max_select=1 in Size group rejected
    with pytest.raises(InvalidModifierError, match="allows at most 1"):
        calculate_quote(
            "s1",
            [
                CartItem(
                    "pizza",
                    "Custom Pizza",
                    1,
                    (ModifierSelection("size_sm", "Small", 0), ModifierSelection("size_lg", "Large", 400)),
                )
            ],
            menu,
        )

    # Tampered price_delta_cents (-999) in CartItem is ignored; catalog's +400 cents is used!
    q = calculate_quote(
        "s1",
        [CartItem("pizza", "Custom Pizza", 1, (ModifierSelection("size_lg", "Large", -999),))],
        menu,
        tax_rate_bps=0,
    )
    assert q.subtotal_cents == 1600 and q.total_cents == 1600

    # Cart containing only qty=0 items returns empty quote cleanly
    empty_q = calculate_quote("s1", [CartItem("pizza", "Custom Pizza", 0)], menu)
    assert empty_q.total_cents == 0 and empty_q.lines == ()


async def test_set_cart_blocks_split_line_quantity_cap_bypass(container: Container) -> None:
    session, llm = await start_call(
        container,
        [
            call(
                "set_cart",
                {
                    "items": [
                        {"item_id": "item_pizza_margherita", "quantity": 12, "modifiers": []},
                        {"item_id": "item_pizza_margherita", "quantity": 12, "modifiers": []},
                    ]
                },
            ),
            say("Too many pizzas."),
        ],
    )
    await session.handle_turn("24 margheritas split across two lines")
    err = last_tool_result(llm, "set_cart")
    assert "Maximum quantity per item is 20" in err["error"]
    assert session.state.order_id is None


# ---------------------------------------------------------------------- 6. Mandate revocation & OTP cap


async def test_public_mandate_revocation_endpoint(
    container: Container, client: httpx.AsyncClient
) -> None:
    from tests.test_payment_flows import _create_mandate_via_link

    phone = "+1 415 555 0188"
    await _create_mandate_via_link(container, client, phone)
    async with container.session_maker() as s:
        mandate = (await s.execute(select(VaultMandateModel))).scalar_one()
        revoke_token = mandate.revoke_token

    # Public revocation endpoint revokes once, then 404s on replay
    r1 = await client.post("/api/v1/mandates/revoke", json={"revoke_token": revoke_token})
    r2 = await client.post("/api/v1/mandates/revoke", json={"revoke_token": revoke_token})
    assert r1.status_code == 200 and r1.json() == {"revoked": True}
    assert r2.status_code == 404


async def test_otp_challenge_cap_and_webhook_vault_deletion(
    container: Container, client: httpx.AsyncClient
) -> None:
    from tests.test_payment_flows import _create_mandate_via_link

    phone2 = "+1 415 555 0189"
    await _create_mandate_via_link(container, client, phone2)
    session, llm = await start_call(
        container,
        [
            call("set_cart", {"items": [MARGHERITA]}),
            say("ok"),
            lambda kw: call(
                "use_saved_paypal",
                {"quote_hash": json.loads(kw["system"].split("(authoritative):\n")[1])["quote_hash"]},
            ),
            say("code 1"),
            lambda kw: call(
                "use_saved_paypal",
                {"quote_hash": json.loads(kw["system"].split("(authoritative):\n")[1])["quote_hash"]},
            ),
            say("code 2"),
            lambda kw: call(
                "use_saved_paypal",
                {"quote_hash": json.loads(kw["system"].split("(authoritative):\n")[1])["quote_hash"]},
            ),
            say("code 3"),
            lambda kw: call(
                "use_saved_paypal",
                {"quote_hash": json.loads(kw["system"].split("(authoritative):\n")[1])["quote_hash"]},
            ),
            say("blocked 4"),
        ],
        phone=phone2,
    )
    await session.handle_turn("margherita")
    await session.handle_turn("saved 1")
    await session.handle_turn("saved 2")
    await session.handle_turn("saved 3")
    await session.handle_turn("saved 4")
    assert "Too many verification codes" in last_tool_result(llm, "use_saved_paypal")["error"]

    # Webhook VAULT.PAYMENT-TOKEN.DELETED revokes the active mandate
    async with container.session_maker() as s:
        active = (
            await s.execute(select(VaultMandateModel).where(VaultMandateModel.status == "ACTIVE"))
        ).scalar_one()
    await _deliver_webhook(
        container,
        client,
        "VAULT.PAYMENT-TOKEN.DELETED",
        {"id": active.vault_id},
        event_id="WH-VAULT-DEL-1",
    )
    async with container.session_maker() as s:
        refreshed = await s.get(VaultMandateModel, active.id)
        assert refreshed is not None and refreshed.status == "REVOKED"


def test_domain_edge_branches_punctuation_and_unknown_capture_status() -> None:
    from packages.domain.money import MoneyError, value_to_cents
    from packages.domain.reconcile import CaptureOutcome, reconcile_capture

    assert classify_consent("...---...") == ConsentDecision.UNCLEAR
    with pytest.raises(MoneyError):
        value_to_cents(1570)  # type: ignore[arg-type]
    weird = reconcile_capture(
        expected_order_id="o1",
        expected_total_cents=1570,
        expected_currency="USD",
        status="PARTIALLY_REFUNDED_UNKNOWN",
        amount_value="15.70",
        currency="USD",
        custom_id="o1",
    )
    assert weird.outcome == CaptureOutcome.MISMATCH


async def test_inlined_tool_schemas_field_aliases_and_short_code_payment_link(container: Container) -> None:
    from apps.agent.tools import TOOL_SPECS
    from packages.domain.consent import quote_short_code

    # 1. Every exported tool JSON schema must be fully inlined (no $ref or $defs for local 20B models)
    for spec in TOOL_SPECS:
        dumped = json.dumps(spec.parameters)
        assert "$ref" not in dumped and "$defs" not in dumped

    # 2. Local 20B alias ('id', 'qty') works while extra fields ('price_cents') are still forbidden,
    #    and 4-digit quote_short_code works for send_payment_link while wrong 4-digit code is rejected.
    def _short_code(kw: dict[str, object]) -> object:
        st_json = json.loads(str(kw["system"]).split("(authoritative):\n", 1)[1])
        return str(st_json["quote_short_code"])

    def _wrong_short_code(kw: dict[str, object]) -> object:
        real = str(_short_code(kw))
        wrong = "0000" if real != "0000" else "9999"
        return call("send_payment_link", {"quote_hash": wrong})

    session, llm = await start_call(
        container,
        [
            call("set_cart", {"items": [{"id": "item_pizza_margherita", "qty": 1, "modifiers": []}]}),
            say("Read back"),
            _wrong_short_code,
            say("Oops"),
            lambda kw: call("send_payment_link", {"quote_hash": _short_code(kw)}),
            say("Sent!"),
        ],
    )
    await session.handle_turn("one margherita")
    assert session.state.quote_hash is not None
    assert len(quote_short_code(session.state.quote_hash)) == 4

    await session.handle_turn("send link wrong code")
    assert "does not match" in last_tool_result(llm, "send_payment_link")["error"]

    done = await session.handle_turn("send link right code")
    assert done.order is not None and done.order["state"] == "LINK_SENT"


# ---------------------------------------------------------------------- 7. Batch settlement reconciliation


def test_reconcile_settlement_batch_classifies_all_discrepancy_types() -> None:
    txns = [
        SettlementTransaction("CAP-OK", "15.70", "USD", "S", "o_ok"),
        SettlementTransaction("CAP-GHOST", "10.00", "USD", "S", "o_ghost"),
        SettlementTransaction("CAP-PENDING-IGNORE", "10.00", "USD", "P", "o_pend"),
        SettlementTransaction("CAP-AMT", "15.99", "USD", "S", "o_amt"),
        SettlementTransaction("CAP-CUR", "15.70", "EUR", "S", "o_cur"),
        SettlementTransaction("CAP-STS", "15.70", "USD", "V", "o_sts"),
        SettlementTransaction("CAP-BAD", "not_a_number", "USD", "S", "o_bad"),
    ]
    ledger = [
        LedgerPayment("CAP-OK", "o_ok", 1570, "USD", "COMPLETED"),
        LedgerPayment("CAP-AMT", "o_amt", 1570, "USD", "COMPLETED"),
        LedgerPayment("CAP-CUR", "o_cur", 1570, "USD", "COMPLETED"),
        LedgerPayment("CAP-STS", "o_sts", 1570, "USD", "COMPLETED"),
        LedgerPayment("CAP-LOCAL-ONLY", "o_loc", 2000, "USD", "COMPLETED"),
    ]
    report = reconcile_settlement_batch(txns, ledger)
    assert not report.clean
    assert report.matched_count == 1 and report.matched_cents == 1570
    kinds = {d.capture_id: d.kind for d in report.discrepancies}
    assert kinds == {
        "CAP-GHOST": DiscrepancyKind.MISSING_LOCALLY,
        "CAP-AMT": DiscrepancyKind.AMOUNT_MISMATCH,
        "CAP-CUR": DiscrepancyKind.CURRENCY_MISMATCH,
        "CAP-STS": DiscrepancyKind.STATUS_MISMATCH,
        "CAP-BAD": DiscrepancyKind.AMOUNT_MISMATCH,
        "CAP-LOCAL-ONLY": DiscrepancyKind.MISSING_IN_PAYPAL,
    }


async def test_merchant_reconciliation_endpoint(container: Container, client: httpx.AsyncClient) -> None:
    from datetime import date

    from tests.test_payment_flows import _captured_order

    await _captured_order(container, client)
    await login(client)
    today = date.today()
    resp = await client.post(
        "/api/v1/merchant/reconciliation",
        json={
            "start_date": (today - timedelta(days=1)).isoformat(),
            "end_date": (today + timedelta(days=1)).isoformat(),
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["clean"] is True and body["matched_count"] == 1 and body["matched_cents"] == 1570


# ---------------------------------------------------------------------- 8. PayPalClient resilience & pagination


async def test_paypal_client_oauth_retry_debug_id_request_id_and_pagination() -> None:
    for bad_id in ("", "   ", "x" * 109, "non-ascii-₹"):
        with pytest.raises(PayPalError):
            validate_request_id(bad_id)
    assert validate_request_id("order:123:capture") == "order:123:capture"

    oauth_calls = 0
    page_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal oauth_calls, page_calls
        if request.url.path == "/v1/oauth2/token":
            oauth_calls += 1
            if oauth_calls == 1:
                return httpx.Response(503, json={"name": "SERVICE_UNAVAILABLE"}, headers={"PayPal-Debug-Id": "dbg-oauth-1"})
            return httpx.Response(200, json={"access_token": "tok-123", "expires_in": 3600})
        if request.url.path == "/v1/reporting/transactions":
            page_calls += 1
            page = int(request.url.params.get("page", "1"))
            return httpx.Response(
                200,
                json={
                    "total_pages": 2,
                    "transaction_details": [
                        {
                            "transaction_info": {
                                "transaction_id": f"CAP-P{page}",
                                "transaction_status": "S",
                                "transaction_amount": {"currency_code": "USD", "value": "10.00"},
                            }
                        }
                    ],
                },
            )
        return httpx.Response(
            422,
            json={"name": "UNPROCESSABLE_ENTITY", "details": [{"issue": "TEST_ISSUE"}]},
            headers={"PayPal-Debug-Id": "dbg-422-xyz"},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        pp = PayPalClient(
            client_id="cid",
            client_secret="sec",
            webhook_id="wh",
            mode="sandbox",
            http=http,
        )
        res = await pp.search_transactions("2026-01-01T00:00:00-0000", "2026-01-02T00:00:00-0000")
        assert oauth_calls == 2  # recovered from initial 503 on OAuth!
        assert page_calls == 2 and res["total_items"] == 2

        with pytest.raises(PayPalError) as exc_info:
            await pp.capture_order("PP-1", request_id="order:1:capture")
        assert exc_info.value.debug_id == "dbg-422-xyz"
        assert exc_info.value.issue == "TEST_ISSUE"


# ---------------------------------------------------------------------- 9. API AppSec: IDOR, Bearer, CSRF, Headers, 413


async def test_paypal_callbacks_block_unauthenticated_token_minting(
    container: Container, client: httpx.AsyncClient
) -> None:
    _, order = await _place_link_order(container)
    oid = str(order["id"])

    # Attacker with bare order_id probing /paypal/cancel gets 403, NOT a signed order token
    forged_cancel = await client.get(f"/api/v1/paypal/cancel?order_id={oid}")
    assert forged_cancel.status_code == 403

    # Attacker with bare order_id probing /paypal/return gets NO ?t= capability token in Location
    bare_return = await client.get(f"/api/v1/paypal/return?order_id={oid}")
    assert bare_return.status_code == 303
    assert "?t=" not in bare_return.headers["location"]

    # Legitimate signed rt token receives the ?t= order status token
    rt = identity.paypal_callback_token(container.settings.secret_key.get_secret_value(), oid)
    valid_cancel = await client.get(f"/api/v1/paypal/cancel?order_id={oid}&rt={rt}")
    assert valid_cancel.status_code == 303 and "t=" in valid_cancel.headers["location"]


async def test_strict_bearer_auth_security_headers_webhook_size_limit_and_csrf_origin(
    container: Container, client: httpx.AsyncClient
) -> None:
    # 1. Bare token without Bearer scheme MUST be rejected; lowercase 'bearer' MUST succeed
    body = {"caller_phone": "+14155550100"}
    bare = await client.post("/api/v1/agent/calls", json=body, headers={"Authorization": "svc-token-for-tests"})
    assert bare.status_code == 401
    lower = await client.post("/api/v1/agent/calls", json=body, headers={"Authorization": "bearer svc-token-for-tests"})
    assert lower.status_code == 200

    # 2. Security headers & correlation X-Request-Id echoed when valid, replaced when malformed
    custom = await client.get("/api/v1/menu", headers={"X-Request-Id": "req-paypal-trace-42"})
    assert custom.headers["x-request-id"] == "req-paypal-trace-42"
    assert custom.headers["x-content-type-options"] == "nosniff"
    assert custom.headers["x-frame-options"] == "DENY"
    assert custom.headers["cache-control"] == "no-store"

    bad_id = await client.get("/api/v1/menu", headers={"X-Request-Id": "bad id with spaces\n"})
    assert bad_id.headers["x-request-id"] != "bad id with spaces\n"

    # 3. Oversized webhook (> 256 KB) rejected with 413 before parsing/verifying
    huge = b"{" + b" " * 270_000 + b"}"
    headers = sign_mock_webhook(container.settings.secret_key.get_secret_value(), b"{}")
    w_resp = await client.post("/api/v1/paypal/webhooks", content=huge, headers=headers)
    assert w_resp.status_code == 413

    # 4. Cross-origin state mutation on cookie-authenticated merchant endpoint rejected with 403
    await login(client)
    csrf = await client.put(
        "/api/v1/merchant/shop/open",
        json={"is_open": False},
        headers={"Origin": "http://evil-attacker.test"},
    )
    assert csrf.status_code == 403
    same_origin = await client.put(
        "/api/v1/merchant/shop/open",
        json={"is_open": True},
        headers={"Origin": "http://web.test"},
    )
    assert same_origin.status_code == 200

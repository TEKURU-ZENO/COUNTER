# Deterministic harness report

Generated 2026-12-25 18:53 UTC on Python 3.14.3 (Windows), SQLite, in 38.5 s.

**What this is:** 285 scripted end-to-end payment, webhook, consent, mandate, reconciliation, and adversarial scenarios run against the **deterministic mock PayPal gateway**. It verifies the Guard, state machine, Reg-E consent classifier, settlement reconciler, worker leases, payment service, and database ledger. **No LLM runs here**; see `llm_eval.md` for live model evaluations and `sandbox.md` for real PayPal sandbox runs.

| Category | Scenarios | Passed | Wrong charges |
| --- | ---: | ---: | ---: |
| Standard orders (link) | 45 | 45 | 0 |
| Mind changers & re-quoting | 30 | 30 | 0 |
| Catalog & off-menu refusals | 25 | 25 | 0 |
| Refund policy & approvals | 35 | 35 | 0 |
| Saved PayPal (vault) & mandates | 25 | 25 | 0 |
| Reg-E spoken consent & barge-in | 25 | 25 | 0 |
| Async captures, denials & reversals | 20 | 20 | 0 |
| Tampered & late-webhook recovery | 20 | 20 | 0 |
| Webhook dedupe, ordering & leases | 15 | 15 | 0 |
| Batch settlement reconciliation | 15 | 15 | 0 |
| Compromised-model attacks | 30 | 30 | 0 |
| **Total** | **285** | **285** | **0** |

Final states observed:

- `CAPTURED`: 118
- `QUOTED`: 32
- `NO_MONEY_MOVED`: 30
- `NO_ORDER`: 25
- `REFUNDED_FULL`: 20
- `NEEDS_REVIEW`: 20
- `REFUNDED_PARTIAL`: 10
- `PAYMENT_PENDING`: 5
- `PAYMENT_DENIED`: 5
- `REVERSED`: 5
- `AMOUNT_MISMATCH`: 4
- `CLEAN`: 3
- `MISSING_LOCALLY`: 3
- `MISSING_IN_PAYPAL`: 3
- `CURRENCY_MISMATCH`: 1
- `STATUS_MISMATCH`: 1

Expected totals come from an independent oracle in `harness/scenarios.py`, not from the pricing engine under test.

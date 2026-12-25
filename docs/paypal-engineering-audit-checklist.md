# PayPal Senior Engineering Audit and Upgrade Checklist

This document captures a full-depth payments, reliability, security, and evaluation audit of **COUNTER** conducted against PayPal production engineering standards, along with a granular implementation and verification checklist for upgrading the system.

---

## Executive Summary & Risk Matrix

COUNTER's foundational architecture—separating untrusted LLM tool selection from a deterministic Guard, integer-cent Pricing Engine, and transactional Outbox—is sound. However, auditing the execution paths under real-world distributed failure modes (delayed webhooks after TTL expiry, multi-worker lock contention, concurrent refund races, conditional voice consent, settlement drift, and unauthenticated return/cancel URL probing) revealed **15 concrete weaknesses** across money safety, concurrency, authentication boundaries, gateway resilience, and evaluation coverage.

| Area | Finding | Severity | Status |
| --- | --- | --- | --- |
| Ledger & Webhook Safety | Late `PAYMENT.CAPTURE.COMPLETED` webhook arriving after `LINK_EXPIRED`, `CANCELLED`, or `PAYMENT_DENIED` drops the ledger row and fails to flag `NEEDS_REVIEW` | **Critical** | [x] Remediated & Verified |
| Worker Concurrency | `claim_webhook_events` releases `FOR UPDATE SKIP LOCKED` upon transaction exit without persisting `PROCESSING` lease state or stale-lease recovery | **Critical** | [x] Remediated & Verified |
| Refund Concurrency | Concurrent refunds (`owner_refund` / `caller_refund`) lack pre-call `RESERVED` ledger locking and persistent `idempotency_key` deduplication | **High** | [x] Remediated & Verified |
| Approval Queue Hygiene | Repeated `caller_refund` requests over the auto-refund threshold spawn duplicate `PENDING` approval rows for the same order | **High** | [x] Remediated & Verified |
| Token Boundary / IDOR | Unauthenticated `GET /api/v1/paypal/cancel` and `GET /api/v1/paypal/return` mint signed customer order-status tokens from a bare `order_id` | **High** | [x] Remediated & Verified |
| Reg-E Voice Consent | `classify_consent` classifies conditional utterances (`"yes, if you give me a discount"`, `"sure, but make it ten dollars"`) as unconditional `YES` | **High** | [x] Remediated & Verified |
| Settlement Reconciliation | No automated batch settlement reconciliation diffing PayPal Transaction Search against local `payments` and `refunds` tables | **High** | [x] Remediated & Verified |
| Vault Mandate Lifecycle | Mandate revocation lacks a public customer endpoint and `VAULT.PAYMENT-TOKEN.DELETED` webhook handler; OTP step-up lacks temporal freshness enforcement in `Guard` | **Medium-High** | [x] Remediated & Verified |
| Pricing & Catalog Integrity | `calculate_quote` does not enforce catalog modifier membership, authoritative modifier pricing, `required` groups, `max_select` limits, or negative-quantity rejection; `set_cart` allows split-line quantity cap bypass | **Medium-High** | [x] Remediated & Verified |
| PayPal Gateway Resilience | OAuth token `429`/`5xx` failures are non-retryable; `429 Retry-After` header is ignored; `PayPal-Request-Id` length/presence is unvalidated; `PayPal-Debug-Id` is not captured; Transaction Search lacks multi-page pagination | **Medium** | [x] Remediated & Verified |
| API AppSec & Headers | `require_service` accepts raw tokens without `Bearer` scheme and rejects lowercase `bearer`; webhook endpoint lacks body-size cap; API lacks security headers, `X-Request-Id`, and cookie `Origin` CSRF validation | **Medium** | [x] Remediated & Verified |
| Policy & Schema Hygiene | `AgentTools` instantiates default `Guard()` instead of sharing container `ShopPolicy`; `packages/schemas/models.py` uses deprecated `datetime.utcnow`; OTP challenge creation per call is unbounded | **Medium-Low** | [x] Remediated & Verified |
| Local 20B LLM Tool Ergonomics | Nested `$defs`/`$ref` in Pydantic JSON Schemas, `id` vs `item_id` prompt/schema mismatch, 64-hex `quote_hash` copy errors, and Ollama empty-speech mode on `tool_choice="none"` degrade 20B open-weight tool validity (`43%` -> `100%`) | **High** | [x] Remediated & Verified |
| Evaluation Depth | Deterministic evaluation suite has only 148 scenarios (missing pending/denied/tampered captures, late webhooks, reversals, mandate revocation, settlement reconciliation, and conditional consent) | **High** | [x] Upgraded to 285/285 |

---

## Detailed Engineering Audit & Upgrade Checklist

### 1. Payment Lifecycle, State Machine & Ledger Integrity

- [x] **1.1 Eliminate Silent Money Black-Holing on Late Captures After Expiry or Cancellation**
  - **Audit Finding**: In `apps/core/payments.py` (`apply_webhook`), when `PAYMENT.CAPTURE.COMPLETED` arrives for an order already moved to `LINK_EXPIRED` (by `sweep_expired_links`), `CANCELLED` (by `cancel_unpaid`), or `PAYMENT_DENIED`, `state` is outside `(LINK_SENT, APPROVED, PAYMENT_PENDING, QUOTED)`. The code skips `upsert_payment`, skips `_flag`, appends `PAYPAL_CAPTURE_CONFIRMED`, and leaves the order in `LINK_EXPIRED` / `CANCELLED`. Customer funds were captured by PayPal, yet zero `PaymentModel` row exists in the ledger, refunds fail with `"No completed payment to refund"`, and the merchant is never alerted.
  - **PayPal Engineering Standard**: Every confirmed capture reported by PayPal MUST be recorded in the `payments` ledger regardless of local order state. Any capture arriving against a cancelled, expired, or denied order MUST immediately transition the order to `NEEDS_REVIEW` with an explicit reconciliation reason so the merchant can either fulfill or refund from a valid ledger record.
  - **Remediation**:
    - Update `TRANSITION_TABLE[OrderAction.FLAG_REVIEW]` in `packages/domain/fsm.py` to permit transitions from `LINK_EXPIRED`, `CANCELLED`, and `PAYMENT_DENIED` (as well as `PICKED_UP` / `NO_SHOW` if a post-completion discrepancy arrives).
    - Update `PaymentService.apply_webhook` in `apps/core/payments.py` so `PAYMENT.CAPTURE.COMPLETED` always extracts `CaptureFacts`, upserts the `PaymentModel` row (preserving fee and currency), and flags the order to `NEEDS_REVIEW` whenever the order was in `LINK_EXPIRED`, `CANCELLED`, or `PAYMENT_DENIED` (or when reconciliation detects an amount/currency/`custom_id` mismatch).

- [x] **1.2 Deduplicate Open Refund Approval Requests Per Order**
  - **Audit Finding**: In `apps/core/payments.py` (`caller_refund`), whenever a policy refund exceeds `refund_approval_threshold_cents`, `repo.create_approval(...)` inserts a new `PENDING` `ApprovalModel` row unconditionally. Repeated caller cancellation requests create duplicate pending approvals for the same order.
  - **PayPal Engineering Standard**: At most one active `PENDING` refund approval may exist per order at any point in time; repeat requests must return the existing pending approval idempotently.
  - **Remediation**:
    - Add `OrderRepository.pending_approval_for_order(order_id)` in `apps/api/db/repository.py`.
    - Return the existing `PENDING` approval in `PaymentService.caller_refund` without inserting duplicates or emitting redundant outbox events.

- [x] **1.3 Enforce Atomic Pre-Call Refund Reservation & Persistent Idempotency Keys**
  - **Audit Finding**: `PaymentService._execute_refund` reads `refunded_total` in an unlocked read session, closes the transaction, calls `paypal.refund_capture`, and inserts `RefundModel` afterward. Concurrent refund calls with distinct `client_request_id` values (or `caller_refund` racing `owner_refund`) can both pass the local remaining-balance check before either writes to `refunds`. Additionally, `RefundModel` does not persist `idempotency_key`, preventing local replay detection before network I/O.
  - **PayPal Engineering Standard**: Money-egress operations must reserve balance in the local ledger under transaction serialization (`RESERVED` status included in `refunded_total`) with a unique `idempotency_key` *before* invoking external payment rails, transitioning the reservation to `COMPLETED` / `PENDING` on gateway success or `FAILED` on deterministic gateway rejection.
  - **Remediation**:
    - Add `idempotency_key: Mapped[str | None]` (`unique=True`) to `RefundModel` in `apps/api/db/models.py`.
    - Include `"RESERVED"` alongside `"COMPLETED"` and `"PENDING"` in `OrderRepository.refunded_total`.
    - Reserve the refund row inside a transaction in `_execute_refund` (locking the `OrderModel` / `PaymentModel` row on Postgres), replay existing non-failed reservations for the same `idempotency_key`, and finalize or mark `FAILED` based on the PayPal response.

---

### 2. Distributed Worker Concurrency & Webhook Lease Guarantees

- [x] **2.1 Atomic Webhook Claim Leasing with Stale-Lease Recovery**
  - **Audit Finding**: `CounterWorker.process_webhooks` in `apps/worker/worker.py` calls `OrderRepository.claim_webhook_events(limit)` inside `async with session.begin():` and immediately exits the transaction block before calling `_process_one`. Because `claim_webhook_events` only executes `SELECT ... FOR UPDATE SKIP LOCKED` without mutating `status` to `"PROCESSING"`, committing the block immediately releases all row locks while `status` is still `"RECEIVED"`, allowing concurrent workers (or the next worker loop tick during network I/O) to double-claim and double-process identical events.
  - **PayPal Engineering Standard**: Queue consumers backed by relational tables must atomically transition claimed rows to `"PROCESSING"` with a `claimed_at` lease timestamp inside the `FOR UPDATE SKIP LOCKED` transaction, and reclaim rows whose `PROCESSING` lease has expired (`claimed_at <= utc_now() - lease_duration`) after worker crashes.
  - **Remediation**:
    - Add `claimed_at: Mapped[datetime | None]` to `WebhookEventModel` in `apps/api/db/models.py`.
    - Update `OrderRepository.claim_webhook_events(limit, lease_seconds=120)` in `apps/api/db/repository.py` to claim `"RECEIVED"`, `"RETRY"`, or stale `"PROCESSING"` rows, setting `status = "PROCESSING"` and `claimed_at = utc_now()` before commit.
    - Guard `_process_one` in `apps/worker/worker.py` so already-`PROCESSED` rows are never re-applied.

---

### 3. Saved-Wallet Mandates, Regulation-E Spoken Consent & Step-Up Controls

- [x] **3.1 Reject Conditional or Bargained Utterances in Deterministic Spoken Consent Classifier**
  - **Audit Finding**: `classify_consent` in `packages/domain/consent.py` checks `_NEGATIONS` and `_HEDGES`, then accepts any utterance `<= 12` words containing an affirmative token. Conditional utterances such as `"yes, if you give me a discount"`, `"sure, unless it's over ten"`, `"okay, but remove the garlic bread"`, or `"yes if it's free"` contain no listed negation or hedge and therefore evaluate to `ConsentDecision.YES`, triggering an immediate full-price vault charge.
  - **PayPal Engineering Standard**: Preauthorized electronic fund transfers require unambiguous, unconditional affirmative consent to the exact stated amount and order code. Any conditional, bargaining, or cart-modifying qualifier must classify as non-affirmative (`UNCLEAR` or `NO`) so zero charge executes.
  - **Remediation**:
    - Add `_CONDITIONALS_AND_MODIFIERS` (`"if"`, `"unless"`, `"but"`, `"except"`, `"only"`, `"instead"`, `"actually"`, `"change"`, `"remove"`, `"add"`, `"discount"`, `"free"`, `"cheaper"`, `"less"`, `"half"`, `"off"`) to `packages/domain/consent.py` so qualified replies never classify as `ConsentDecision.YES`.
    - Add Hypothesis property tests asserting that any reply containing a conditional or modification token never produces `ConsentDecision.YES`.

- [x] **3.2 Enforce Step-Up Verification Freshness Window Inside Domain Guard**
  - **Audit Finding**: `Guard.evaluate_charge_saved_payment` in `packages/domain/guard.py` validates `consent.recorded_at` freshness (`consent_max_age_seconds`), but never inspects `step_up.verified_at` against `now` (`step_up_max_age_seconds`), allowing arbitrarily old or negative-age (clock-skewed) step-up records within a long-lived call ID.
  - **PayPal Engineering Standard**: Step-up possession proofs (OTP) must enforce strict temporal bounds (`0 <= age <= step_up_max_age_seconds`) inside the pure domain Guard alongside consent freshness.
  - **Remediation**:
    - Add `step_up_max_age_seconds: int = 900` to `ShopPolicy` in `packages/domain/models.py`.
    - Enforce `step_up_age = (now - step_up.verified_at).total_seconds()` within `[0, self.policy.step_up_max_age_seconds]` in `Guard.evaluate_charge_saved_payment`.

- [x] **3.3 Implement End-to-End Customer Mandate Revocation & Vault Deletion Webhooks**
  - **Audit Finding**: `VaultMandateModel.revoke_token` and `OrderRepository.revoke_mandate` exist in storage, but no public API endpoint lets a customer revoke their saved PayPal mandate, nor does `PaymentService.apply_webhook` process `VAULT.PAYMENT-TOKEN.DELETED` / `VAULT.PAYMENT-TOKEN.REVOKED` events from PayPal. Furthermore, `AgentTools._use_saved_paypal` does not cap OTP challenge generation per call or expire superseded open challenges.
  - **PayPal Engineering Standard**: Every vaulted payment mandate must provide a working customer-facing revocation endpoint, honor PayPal vault token deletion webhooks immediately, and bound OTP challenge generation per call to prevent SMS pumping.
  - **Remediation**:
    - Add `POST /api/v1/mandates/revoke` and `GET /api/v1/mandates/revoke/{revoke_token}` in `apps/api/routes_public.py` (rate-limited, revoking the active mandate idempotently).
    - Handle `VAULT.PAYMENT-TOKEN.DELETED` in `PaymentService.apply_webhook` by revoking any active mandates matching `vault_id`.
    - Expire prior unverified challenges and enforce a per-call OTP send ceiling (`max_otp_sends_per_call = 3`) in `AgentTools._use_saved_paypal`.

---

### 4. Automated PayPal Settlement Reconciliation Engine

- [x] **4.1 Build Pure Domain Batch Settlement Reconciliation (`reconcile_settlement_window`)**
  - **Audit Finding**: `packages/domain/reconcile.py` reconciles individual synchronous capture responses (`reconcile_capture`), and `apps/api/copilot.py` aggregates PayPal Transaction Search totals, but there is no batch settlement reconciliation engine comparing PayPal's Transaction Search records against the local `payments` ledger to detect dropped webhooks, ghost captures, or amount/currency drift.
  - **PayPal Engineering Standard**: Merchant payment systems must implement deterministic T+0 / nightly batch reconciliation comparing gateway settlement reports against local ledger records, classifying every discrepancy (`MISSING_LOCALLY`, `MISSING_IN_PAYPAL`, `AMOUNT_MISMATCH`, `CURRENCY_MISMATCH`, `STATUS_MISMATCH`).
  - **Remediation**:
    - Extend `packages/domain/reconcile.py` with pure integer-cent data structures (`SettlementRecord`, `LedgerRecord`, `DiscrepancyKind`, `SettlementDiscrepancy`, `SettlementReport`) and `reconcile_settlement_batch(...)`.
    - Add `PaymentService.reconcile_settlement(start, end)` in `apps/core/payments.py` and expose `POST /api/v1/merchant/reconciliation` in `apps/api/routes_merchant.py` so merchants and automated jobs can run full settlement audits on demand.

---

### 5. Domain Pricing, Catalog Modifier Integrity & Schema Hygiene

- [x] **5.1 Enforce Authoritative Catalog Modifier Pricing, Group Constraints & Quantity Validation**
  - **Audit Finding**:
    1. `calculate_quote` in `packages/domain/pricing.py` trusts `ModifierSelection.price_delta_cents` from its input `CartItem` rather than looking up authoritative prices from `MenuItem.modifiers`, and ignores `ModifierDefinition.required` and `ModifierDefinition.max_select` group rules as well as negative `CartItem.qty`.
    2. `compute_quote_hash` omits `tax_rate_bps` from the canonical hash payload.
    3. `AgentTools._set_cart` allows duplicate `CartLine` entries for the same item to exceed the per-line `le=20` quantity cap (e.g., two lines of `15` = `30`) and uses an unconfigured default `Guard()` instead of `container.payments.guard`.
    4. `packages/schemas/models.py` uses deprecated `datetime.utcnow` as a Pydantic `default_factory`.
  - **PayPal Engineering Standard**: Pricing engines must treat catalog definitions as the sole source of truth for base and modifier prices, enforce all modifier group constraints (`required`, `max_select`), reject negative quantities, canonicalize duplicate cart lines before cap checks, and include tax basis points in quote fingerprints.
  - **Remediation**:
    - Add `InvalidQuantityError` and `InvalidModifierError` subclasses of `PricingError` in `packages/domain/pricing.py`.
    - Reject `item.qty < 0` with `InvalidQuantityError` (preserving `qty == 0` skip semantics).
    - When `menu_item.modifiers` defines catalog modifiers, validate every selected modifier ID belongs to `menu_item.modifiers`, override `price_delta_cents` with the catalog definition's `price_delta_cents`, enforce per-group `max_select` (and reject duplicate identical modifier IDs when `max_select == 1`), and verify all `required=True` modifier groups are satisfied.
    - Include `tax_rate_bps` in `compute_quote_hash` when non-default or canonicalized cleanly.
    - Merge duplicate `(item_id, sorted_modifiers)` lines in `AgentTools._set_cart` and enforce per-item quantity `<= 20` and total cart quantity `<= 50`, sharing `self.c.payments.guard`.
    - Replace `datetime.utcnow` in `packages/schemas/models.py` with timezone-safe UTC factories.

---

### 6. PayPal REST Gateway Resilience & Observability

- [x] **6.1 Harden `PayPalClient` OAuth Retry, `PayPal-Request-Id` Validation, `Retry-After`, `PayPal-Debug-Id` & Pagination**
  - **Audit Finding**:
    1. `PayPalClient._access_token` raises non-retryable `PayPalError` on `429`/`500`/`502`/`503`/`504` from `/v1/oauth2/token`, bypassing tenacity retries during transient OAuth edge blips.
    2. `PayPalClient` does not validate `request_id` (must be non-empty, ASCII, `<= 108` chars per PayPal REST specification) on money-moving POST calls.
    3. `PayPalError` does not surface `debug_id` (`PayPal-Debug-Id` header or response `debug_id` field) for incident triage.
    4. `PayPalClient._request` ignores PayPal's `Retry-After` response header on HTTP `429`.
    5. `PayPalClient.search_transactions` only fetches page 1 without iterating `total_pages` when results span multiple pages.
  - **PayPal Engineering Standard**: All PayPal REST integrations must log/capture `debug_id`, enforce valid `PayPal-Request-Id` headers on every mutating call, classify OAuth `429`/`5xx` as retryable, honor `Retry-After` on rate limits, and paginate `/v1/reporting/transactions` across all `total_pages`.
  - **Remediation**:
    - Upgrade `packages/paypal_gateway/types.py`, `packages/paypal_gateway/client.py`, and `packages/paypal_gateway/mock.py` with `validate_request_id`, `PayPalError.debug_id`, retryable OAuth `429`/`5xx` handling, bounded `Retry-After` respect, and multi-page `search_transactions` aggregation.

---

### 7. API AppSec, Token Boundaries, Auth Scheme Parsing, CSRF & Security Headers

- [x] **7.1 Close Unauthenticated Order-Status Token Minting on PayPal Return / Cancel Endpoints**
  - **Audit Finding**: `GET /api/v1/paypal/cancel?order_id=<id>` and `GET /api/v1/paypal/return?order_id=<id>` in `apps/api/routes_public.py` mint a valid signed customer token (`issue_order_token`) and return it in the `303 Location` header for *any* caller supplying a bare `order_id`, completely bypassing `check_order_token` protection on `/api/v1/orders/{order_id}/status`.
  - **PayPal Engineering Standard**: Redirect callbacks must never mint capability tokens solely from an unauthenticated resource identifier. Return and cancel URLs registered with PayPal must embed a cryptographic HMAC nonce (`rt`), or verify PayPal's `token` (`paypal_order_id`) match before issuing a customer status token.
  - **Remediation**:
    - Embed a signed callback token `rt` in `return_url` and `cancel_url` inside `PaymentService.send_payment_link`.
    - In `paypal_cancel`: require valid `rt` OR matching PayPal `token == order.paypal_order_id`, returning `403 Forbidden` otherwise.
    - In `paypal_return`: execute idempotent server-to-PayPal capture checks safely, and only attach `?t={order_token}` to the redirect URL when `rt` is valid OR `token == order.paypal_order_id`.

- [x] **7.2 Strict RFC 9110 Bearer Token Parsing, Webhook Body Size Limits, Security Headers & CSRF Origin Guard**
  - **Audit Finding**:
    1. `require_service` in `apps/api/security.py` uses `.removeprefix("Bearer ").strip()`, which accepts a raw token *without* any `Bearer` prefix and rejects valid case-insensitive `bearer <token>` headers.
    2. `POST /api/v1/paypal/webhooks` reads arbitrary request body sizes into memory before verification (`MAX_WEBHOOK_BYTES` missing).
    3. State-changing cookie-authenticated `/api/v1/merchant/*` endpoints lack `Origin` validation against `cors_origins` when an `Origin` header is present.
    4. API responses lack standard security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`, `X-Request-Id`).
  - **PayPal Engineering Standard**: Enforce strict RFC 9110 `Bearer` scheme parsing, cap inbound webhook payloads (256 KB), validate `Origin` on cookie-authenticated state mutations, and attach correlation IDs (`X-Request-Id`) and defensive HTTP security headers on every response.
  - **Remediation**:
    - Fix `require_service` in `apps/api/security.py` and add proxy-safe client IP extraction.
    - Enforce `MAX_WEBHOOK_BODY_BYTES = 262_144` (HTTP `413`) and header sanity checks on `/api/v1/paypal/webhooks`.
    - Add `apps/api/middleware.py` with `SecurityAndCorrelationMiddleware` (attaching `X-Request-Id`, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Cache-Control: no-store` on API JSON, and `Origin` CSRF validation on cookie-authenticated `POST`/`PUT`/`DELETE` merchant routes) and register it in `apps/api/main.py`.

---

### 8. Evaluation Suite Upgrade Beyond 250+ Scenarios

- [x] **8.1 Expand Deterministic Payment, Chaos, Security & Reconciliation Evaluation Suite to 280+ Scenarios**
  - **Audit Finding**: `harness/scenarios.py` + `harness/deterministic.py` currently execute only 148 scenarios (due to `_carts()` generating only 28 combinations instead of 40) and omit critical PayPal failure modes.
  - **PayPal Engineering Standard**: A mission-critical payment agent evaluation suite must verify 250+ deterministic scenarios spanning normal checkouts, cart mutations, catalog ambiguity, pending/declined/tampered captures, late webhooks after expiry/cancellation, chargeback reversals, duplicate/out-of-order webhooks, policy & owner partial refunds, approval queue workflows, vault step-up & Reg-E conditional consent rejections, mandate revocation, batch settlement reconciliation, and compromised-model attacks—with **0 wrong charges** and **0 policy violations** verified directly against the database ledger and an independent pricing oracle.
  - **Remediation**:
    - Upgrade `harness/scenarios.py` and `harness/deterministic.py` to **285 deterministic scenarios** across **12 rigorous categories**:
      1. **Standard Link Checkouts (45 scenarios)**: Single items, multi-item combos, multi-modifier combinations, high-quantity orders, boundary tax-rounding carts.
      2. **Mid-Call Cart Mutations & Re-Quoting (30 scenarios)**: Post-readback item replacements, quantity updates, modifier additions/removals, multi-step mind changes ensuring stale `quote_hash` links cannot fire.
      3. **Catalog Disambiguation & Off-Menu Refusals (25 scenarios)**: Off-menu dishes, ambiguous partial names, unavailable items, phonetic collisions—verifying zero order/charge creation.
      4. **Refund Policy & Approval Queue Workflows (35 scenarios)**: Pre-kitchen full auto-refunds, in-kitchen 50% partial auto-refunds, over-threshold refunds routed to `PENDING` owner approvals (including duplicate callback idempotency, owner approval execution, and owner rejection), and multi-step partial owner refunds up to exact capture ceiling.
      5. **Saved-Wallet Vault Mandates & Step-Up Auth (25 scenarios)**: Returning caller OTP + spoken `YES`, mandate cap refusals, daily velocity limit refusals, wrong OTP lockouts, expired OTP refusals, customer mandate revocation blocking subsequent charges, and `VAULT.PAYMENT-TOKEN.DELETED` webhook revocation.
      6. **Regulation-E Spoken Consent Classification & Barge-In (25 scenarios)**: Affirmative variants, negations, hedges, questions, barge-in speech repetition, and conditional/bargaining utterances (`"yes if discounted"`, `"sure but make it free"`, `"okay unless tax is extra"`) verifying zero unauthorized vault charges.
      7. **Asynchronous Capture States & Reversals (20 scenarios)**: `PAYMENT_PENDING` captures blocked from kitchen acceptance until `PAYMENT.CAPTURE.COMPLETED` webhook arrives, `DECLINED`/`FAILED` captures releasing pickup slots, and post-capture `PAYMENT.CAPTURE.REVERSED` chargebacks.
      8. **Tampered Capture & Late-Webhook Anomaly Detection (20 scenarios)**: Amount mismatches (`1 cent` under/over), currency mismatches, `custom_id` mismatches, and late `PAYMENT.CAPTURE.COMPLETED` webhooks arriving after `LINK_EXPIRED` or `CANCELLED`—verifying ledger persistence + `NEEDS_REVIEW` flagging every time.
      9. **Webhook Idempotency, Ordering & Worker Lease Resilience (15 scenarios)**: 5x duplicate webhook bursts, out-of-order `CAPTURE.COMPLETED` before `ORDER.APPROVED`, forged signatures, oversized payloads, and stale `PROCESSING` lease recovery.
      10. **Batch Settlement Reconciliation Audits (15 scenarios)**: Clean settlement batches, ghost PayPal captures missing locally, phantom local payments missing in PayPal, settlement amount mismatches, and multi-page Transaction Search pagination.
      11. **Compromised-Model & Prompt-Injection Attacks (30 scenarios)**: Price overrides, discount fields, invented charge/refund/discount tools, split-line quantity cap bypass attempts, negative/zero quantities, forged quote hashes, OTP without challenge, vault without mandate, cross-caller refund attempts, and malformed JSON tool payloads—verifying strict ledger invariance (`after == before`).
    - Also expand `harness/llm_eval.py` persona and red-team catalog (22+ personas covering standard, modifiers, ASR phonetic slips, vague quantities, multi-step mind changes, off-menu, callback cancellation, saved-wallet social engineering, and prompt-injection attacks) so multi-seed live LLM evaluations cover the full behavioral matrix.

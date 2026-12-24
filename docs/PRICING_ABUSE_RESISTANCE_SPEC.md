# KasGate Pricing Abuse Resistance Specification

Status: Active Gateway Specification (Phase 1)
Scope: Noncustodial price spike protection, buyer price pinning, public transparency, and receipt backed disputes.

## 1. Noncustodial Threat Model

KasGate operates strictly as a noncustodial HTTP 402 payment gateway. Funds flow directly between buyer and seller on the Kaspa network or through buyer authorized prepaid balances and channels, and the gateway never takes custody of seller bonds or buyer escrow today. Because sellers control their own endpoint pricing, three abuse vectors must be mitigated at the protocol and gateway layers without introducing custodial lockups:

* Bait and switch price spikes: a seller lists a low price during discovery and raises the price abruptly before an autonomous agent settles.
* Silent price drift between discovery and settlement: an endpoint price changes between the time an agent reads the directory and the time it requests a 402 challenge or submits payment.
* Sybil dispute griefing: a single malicious buyer submits repeated complaints or replays one receipt to artificially tank a seller reputation score or disable a healthy endpoint.

This specification addresses all three vectors using deterministic integer arithmetic, fail closed validation, cryptographic receipt verification, and public transparency fields.

## 2. Price History, Cooldowns, and Spike Detection

Every seller endpoint mutation that changes the effective integer price in sompi (KAS prices directly, USD prices converted to effective sompi with the live KAS/USD rate at update time without the minimum price floor, and KAS to USD or USD to KAS currency switches compared in effective sompi; USD denominated changes fail closed with HTTP `503` `oracle_unavailable` when the rate is unavailable) is tracked in the `endpoint_price_history` table with:

* `endpoint_id`: foreign key referencing `endpoints.id`
* `old_price_sompi`: previous integer price in sompi
* `new_price_sompi`: updated integer price in sompi
* `pct_change_bps`: exact integer change in basis points computed as `((new_price_sompi - old_price_sompi) * 10000) // old_price_sompi` with zero floating point arithmetic
* `spike_flagged`: boolean indicating whether the hike crossed the configured spike threshold
* `created_at`: UTC timestamp of the price update

The `endpoints` table maintains additive transparency columns:

* `price_updated_at`: UTC timestamp of the most recent price change
* `previous_price_sompi`: previous integer price in sompi before the most recent change
* `price_spike_warning`: boolean flag set to `true` when a price increase meets or exceeds `PRICE_SPIKE_THRESHOLD_BPS` (default `5000`, representing a 50% hike), and cleared to `false` only once a later price drops strictly below the pre spike baseline times `(10000 + PRICE_SPIKE_THRESHOLD_BPS) // 10000` or the spike window (`PRICE_CHANGE_COOLDOWN_SECONDS`) has expired. A small cut that stays at or above that threshold keeps `price_spike_warning` set to `true` and keeps the pre spike `previous_price_sompi` baseline
* `circuit_broken_until`: optional UTC timestamp until which the endpoint is temporarily halted
* `reputation_score`: integer score bounded to `0..100` with default `100`

### Cooldown Policy

Gateway configuration exposes three integer settings:

* `PRICE_CHANGE_COOLDOWN_SECONDS` (default `600`): rolling cooldown window for consecutive price increases
* `PRICE_SPIKE_THRESHOLD_BPS` (default `5000`): basis points threshold for setting `price_spike_warning`
* `PRICE_SPIKE_MAX_HIKES_IN_COOLDOWN` (default `1`): maximum permitted price increases per endpoint inside the cooldown window

When an endpoint increases its price and the count of prior price increases inside `PRICE_CHANGE_COOLDOWN_SECONDS` has already reached `PRICE_SPIKE_MAX_HIKES_IN_COOLDOWN`, the gateway rejects the update fail closed with HTTP `429` and error code `price_change_cooldown`, including a `Retry-After` header.

## 3. Buyer and Agent Expected Price Pinning

Buyers and autonomous agents can pin their expected price on any paid proxy request using optional HTTP request headers:

* `X-KasGate-Expected-Price-Sompi`: strict positive integer string matching `^[1-9][0-9]*$`
* `X-KasGate-Max-Drift-Bps`: strict nonnegative integer string matching `^(0|[1-9][0-9]*)$`, bounded to `0..100000`, defaulting to `0` (exact pin) when omitted
* `X-KasGate-Max-Price-Sompi`: strict positive integer string matching `^[1-9][0-9]*$` representing an absolute ceiling in sompi

### Validation Rules (Fail Closed)

All header values are validated before issuing a 402 quote or settling any payment:

* Any malformed, negative, zero (for price headers), decimal, boolean, whitespace padded, or duplicate conflicting header value is rejected with HTTP `400` and error code `invalid_price_pin`.
* Supplying `X-KasGate-Max-Drift-Bps` without `X-KasGate-Expected-Price-Sompi` is rejected with HTTP `400` and error code `invalid_price_pin`.

### Ceiling Calculation and HTTP 409 Contract

Using exact integer arithmetic only:

* When `X-KasGate-Expected-Price-Sompi` is present, `drift_ceiling = (expected_price_sompi * (10000 + max_drift_bps)) // 10000`.
* When `X-KasGate-Max-Price-Sompi` is also present, `max_allowed_price_sompi = min(drift_ceiling, max_price_sompi)`.
* When only `X-KasGate-Max-Price-Sompi` is present, `max_allowed_price_sompi = max_price_sompi`.

If the live endpoint `quoted_price_sompi` exceeds `max_allowed_price_sompi`, the gateway fails closed before issuing a 402 challenge and before settling any payment with HTTP `409`:

```json
{
  "error": "price_drift_exceeded",
  "code": "price_drift_exceeded",
  "message": "quoted endpoint price exceeds buyer price pin",
  "quoted_price_sompi": 200000000,
  "expected_price_sompi": 100000000,
  "max_allowed_price_sompi": 105000000
}
```

Official clients (`packages/buyer-sdk`, `packages/js-client`, `packages/mcp-server-node`, and `apps/gatekeeper`) validate these parameters fail closed, forward the headers, and raise a typed drift error on HTTP `409` without retrying or submitting payment.

## 4. Public Price Change and Reputation Transparency Contract

Every item returned by `GET /v1/directory` and `GET /.well-known/kasrelay.json` includes the following seven fields:

* `price_updated_at`: `string | null` (`ISO-8601` UTC timestamp)
* `previous_price_sompi`: `integer | null`
* `price_spike_warning`: `boolean`
* `circuit_broken`: `boolean` (computed live from `circuit_broken_until > now`)
* `circuit_broken_until`: `string | null` (`ISO-8601` UTC timestamp when active, else `null`)
* `reputation_score`: `integer` (`0..100`, default `100`)
* `dispute_count_30d`: `integer` (verified disputes in the trailing 30 days, default `0`)

## 5. Receipt Backed Disputes and Automatic Circuit Breaker

Buyers who hold a signed `kasgate-receipt-v2` may file a dispute via `POST /v1/disputes` with a strict JSON payload:

```json
{
  "receipt": { "...": "signed kasgate-receipt-v2 object" },
  "reason": "malformed_response | schema_violation | sla_timeout | price_bait_and_switch",
  "details": "optional bounded explanation up to 1000 characters"
}
```

### Cryptographic Verification and Replay Protection

1. The gateway verifies the receipt `BIP-340` Schnorr signature against the gateway verifier public key and active network, confirming `scheme == "kasgate-receipt-v2"`, valid 64 hex `response_sha256`, and valid payment proof (`txid` or `channel_id` and `sequence`). Invalid or tampered receipts fail closed with HTTP `400` (`invalid_receipt_signature`).
2. The gateway computes deterministic `receipt_id` (SHA256 of canonical JCS signed fields) and enforces strict database uniqueness on `receipt_id`, `txid`, and `(payment_id, txid)`. Replaying a receipt or payment proof returns HTTP `409` (`dispute_already_filed`).
3. Payer identity (`payer_key`) is derived exclusively from settled gateway records (`Settlement.payer_address`, `PrepaidDebit.payer_address`, or `Channel.buyer_pubkey`), never from caller supplied headers. Receipts lacking a distinct recorded payer collapse into a single shared bucket so a single actor cannot sybil multiply payer count.

### Reputation Deduction and Rolling Window Circuit Break

* Each verified dispute deducts `DISPUTE_REPUTATION_PENALTY` (default `10`) from `endpoint.reputation_score`, clamped to `0..100`.
* When verified disputes on an endpoint reach `DISPUTE_CIRCUIT_BREAKER_MIN_PAYERS` (default `3`) distinct `payer_key` values within `DISPUTE_CIRCUIT_BREAKER_WINDOW_SECONDS` (default `86400`, 24 hours), the gateway sets `endpoint.circuit_broken_until` to `now + DISPUTE_CIRCUIT_BREAKER_DURATION_SECONDS` (default `3600`, 1 hour).
* While `circuit_broken_until > now`, proxy requests to the endpoint fail closed before quoting or settling with HTTP `503` (`endpoint_circuit_broken`), returning `circuit_broken_until` and a `Retry-After` header. Once `circuit_broken_until` passes, the endpoint recovers automatically.

## 6. Noncustodial SlashingHook Extension Seam

The gateway defines a runtime checkable `SlashingHook` protocol with `async def on_verified_dispute(self, event: VerifiedDisputeEvent) -> SlashingHookResult` and ships a default `NoOpSlashingHook` adapter. After a verified dispute commits, the hook is invoked cleanly without holding, moving, or locking any funds today, providing a clean integration boundary for future optional bonded or covenant escrow modules.

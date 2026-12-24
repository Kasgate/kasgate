# Kaspa L1 Webhooks and Inspector APIs Specification

## Overview

KasGate provides real time Kaspa L1 address webhooks for merchants and metered Kaspa L1 and KCC20 inspector APIs in the public directory. All endpoints run directly against the gateway Kaspa node and public indexer with no external paid API keys.

## Database Schema (Migration 0037)

### Table: `l1_webhook_subscriptions`

Stores merchant subscriptions watching a single Kaspa address on the configured gateway network.

* `id`: UUID primary key
* `merchant_id`: UUID foreign key referencing `merchants.id` with `ON DELETE CASCADE`
* `address`: validated network matched Kaspa address (`kaspa:` on Mainnet, `kaspatest:` on Testnet 10)
* `target_url`: validated public `https://` webhook receiver URL
* `secret_ciphertext`: Fernet encrypted HMAC signing secret
* `events`: JSON list containing at least one of `utxo.incoming`, `utxo.outgoing`, `utxo.confirmed`
* `min_confirmations`: integer from 1 to 1000 (default 10)
* `status`: `active`, `paused`, or `disabled` (default `active`)
* `last_utxo_snapshot`: JSON map of the most recent UTXO set snapshot
* `last_polled_at`: UTC timestamp of the last watcher poll
* `consecutive_failures`: count of consecutive dead letter deliveries
* `billing_mode`: `prepaid` or `402`
* `paid_until`: UTC expiration timestamp of the active billing window
* `deliveries_used`: count of successful deliveries consumed in the window
* `deliveries_quota`: maximum deliveries allowed in the window (default 1000)

Indexes: `(status, paid_until)` and `(merchant_id, status)`.

### Table: `l1_webhook_deliveries`

Stores idempotent outbound webhook delivery attempts.

* `id`: UUID primary key
* `subscription_id`: UUID foreign key referencing `l1_webhook_subscriptions.id` with `ON DELETE CASCADE`
* `event_id`: unique event identifier per subscription (`UNIQUE(subscription_id, event_id)`)
* `event_type`: `utxo.incoming`, `utxo.outgoing`, `utxo.confirmed`, or `l1.webhook.test`
* `payload_json`: canonical JSON event envelope
* `status`: `pending`, `delivered`, `failed`, or `dead`
* `attempts`: integer attempt counter
* `next_attempt_at`: UTC timestamp for the next scheduled retry
* `last_http_status`: HTTP status code from the receiver
* `last_error`: clipped error detail (up to 300 characters)
* `delivered_at`: UTC timestamp when a 2xx response was received

## Merchant Webhook API

All routes require merchant authentication. Ownership is strictly enforced and foreign subscription IDs return HTTP 404.

### `GET /api/l1-webhooks/subscriptions`

Returns the authenticated merchant subscriptions and active limits:

```json
{
  "subscriptions": [],
  "limits": {
    "max_active": 10,
    "create_fee_sompi": 100000000,
    "window_days": 30,
    "deliveries_quota": 1000
  }
}
```

Signing secrets are never returned by list or update routes.

### `POST /api/l1-webhooks/subscriptions`

Creates a new L1 webhook subscription for 100,000,000 sompi (1.0 KAS) covering 30 days and 1,000 deliveries.

Request body:

* `address`: network matched Kaspa address
* `target_url`: public `https://` URL (private, loopback, link local, CGNAT, metadata IPs, and credentials are rejected)
* `events`: non empty list of `utxo.incoming`, `utxo.outgoing`, `utxo.confirmed`
* `min_confirmations`: optional integer 1..1000 (default 10)
* `billing_mode`: optional `prepaid` or `402`

Billing modes:

* `402`: without `PAYMENT-SIGNATURE`, returns HTTP 402 with `PAYMENT-REQUIRED` for 100,000,000 sompi. Replaying a transaction ID or nonce returns HTTP 409.
* `prepaid`: atomically debits 100,000,000 sompi from a spendable prepaid balance via `X-KasGate-Prepaid` or the merchant prepaid balance. Insufficient spendable balance returns HTTP 402.

Returns HTTP 201 with `subscription` and `signing_secret` (`whsec_...`), displayed once on creation. Existing UTXOs are seeded into `last_utxo_snapshot` on creation so historical outputs do not trigger synthetic incoming events.

### `PATCH /api/l1-webhooks/subscriptions/{sub_id}`

Updates `status` (`active` or `paused`), `target_url` (revalidated for SSRF), `events`, or `min_confirmations`. Billing fields and `address` cannot be modified.

### `DELETE /api/l1-webhooks/subscriptions/{sub_id}`

Deletes the subscription and cascades its delivery history. Returns HTTP 204.

### `GET /api/l1-webhooks/subscriptions/{sub_id}/deliveries?limit=25`

Returns recent deliveries ordered newest first (`limit` bounded 1..100, default 25).

### `POST /api/l1-webhooks/subscriptions/{sub_id}/test`

Rate limited synthetic `l1.webhook.test` signed delivery through the SSRF guarded webhook client. Returns HTTP 200 with the delivery record.

## Signed Delivery and Watcher

Outbound requests use the SSRF guarded webhook client with redirects disabled and response reads capped at 64 KiB.

Headers sent on every delivery:

* `X-KasGate-Signature`: `t=<unix>,v1=<hex HMAC SHA256>`
* `X-KasGate-Event`: event type
* `X-KasGate-Delivery-Id`: delivery UUID
* `X-KasGate-Network`: configured Kaspa network (`kaspa:testnet-10` or `kaspa:mainnet`)

Pruned node UTXO watching tracks the newest 2,000 outpoints per address. Seeding and polling read that window directly, so addresses with more than 2,000 unspent outputs report changes only inside the newest 2,000 outpoints.

Failed deliveries retry with exponential backoff up to 5 attempts before transitioning to `dead`. Repeated dead deliveries automatically set the subscription status to `disabled`. Both per subscription delivery quotas and hourly delivery caps are enforced.

## Metered Kaspa L1 and KCC20 Directory Endpoints

Internal feed routes require `X-KasGate-Feed-Secret` and return HTTP 404 without it. Public access is exposed through `/p/{slug}` at 60,000,000 sompi (0.6 KAS) under category `kaspa` with 1 free trial call.

* `/p/kaspa-utxos` (`GET /internal/feeds/kaspa-utxos?address=...&limit=100&min_confirmations=0`): live on Testnet 10 and Mainnet.
* `/p/kaspa-tx-decode` (`GET /internal/feeds/kaspa-tx-decode?tx_id=...`): live on Testnet 10 and Mainnet.
* `/p/kcc20-decode` (`GET /internal/feeds/kcc20-decode?tx_id=...`): live on Testnet 10 only. Returns HTTP 404 on Mainnet, and `scripts/register_kaspa_l1_apis.py` skips registering it on Mainnet.

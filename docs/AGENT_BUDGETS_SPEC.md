# Scoped Agent Budget Keys Specification

## Overview

Scoped agent budget keys (`kgb_...`) allow a KasGate account holder to grant an autonomous client or MCP server a bounded spending budget for paid `/p/{slug}` API calls without exposing a wallet private key or unlimited balance. Every budget key enforces server side per call, daily (UTC), and lifetime total sompi limits, optional endpoint slug allowlists, optional expiry timestamps, and instant revocation.

## Database Schema (Migration `0038_agent_budget_keys`)

### Table: `agent_budget_keys`

| Column | Type | Notes |
| --- | --- | --- |
| `id` | UUID (PK) | Unique key identifier |
| `merchant_id` | UUID (FK `merchants.id`, `ON DELETE CASCADE`) | Owning KasGate account |
| `key_prefix` | `VARCHAR(16)` | First 12 characters of the minted `kgb_...` token for display |
| `key_hash` | `VARCHAR(64)` (unique) | Lowercase SHA256 hex digest of the raw key; plaintext is never stored |
| `label` | `VARCHAR(120)` | Human readable label |
| `max_per_call_sompi` | `BIGINT` | Strict positive per call spending cap |
| `daily_limit_sompi` | `BIGINT` | Strict positive UTC daily spending cap (`>= max_per_call_sompi`) |
| `total_limit_sompi` | `BIGINT` | Strict positive lifetime spending cap (`>= daily_limit_sompi`) |
| `spent_today_sompi` | `BIGINT` | Spend accumulated on `spent_today_date` (default `0`) |
| `spent_today_date` | `VARCHAR(10)` | UTC calendar date (`YYYY-MM-DD`) |
| `spent_total_sompi` | `BIGINT` | Lifetime spend accumulated by this key (default `0`) |
| `allowed_endpoint_slugs` | `JSONB` / `JSON` (nullable) | Optional slug allowlist; `NULL` allows all active endpoints |
| `expires_at` | `TIMESTAMPTZ` (nullable) | Optional expiry timestamp in UTC |
| `status` | `VARCHAR(16)` | `active`, `revoked`, or `expired` |
| `created_at` | `TIMESTAMPTZ` | Creation timestamp |
| `last_used_at` | `TIMESTAMPTZ` (nullable) | Most recent successful debit timestamp |
| `revoked_at` | `TIMESTAMPTZ` (nullable) | Revocation timestamp |

### Prepaid Ledger Kinds

Migration `0038_agent_budget_keys` extends `ck_prepaid_ledger_entries_kind_known` to include:

* `agent_budget_debit` (direction `debit`): recorded atomically when an agent budget key pays for a `/p/{slug}` call.
* `agent_budget_refund` (direction `credit`): recorded atomically when a failed upstream delivery reverses an agent budget debit.

## Account Management API

All management routes require authenticated account credentials (`Authorization: Bearer ...`) and return `Cache-Control: no-store`.

### `GET /api/agent-budgets/keys`

Returns `{"keys": [...]}` for the authenticated account. Each item contains:

`id`, `key_prefix`, `label`, `max_per_call_sompi`, `daily_limit_sompi`, `total_limit_sompi`, `spent_today_sompi`, `spent_total_sompi`, `allowed_endpoint_slugs`, `expires_at`, `status`, `created_at`, `last_used_at`.

Daily spend automatically computes as `0` once the UTC date advances past `spent_today_date`, and `status` automatically reports `expired` when `expires_at <= now` (unless already `revoked`). Neither `key_hash` nor the plaintext secret is ever returned.

### `POST /api/agent-budgets/keys`

Request body:

```json
{
  "label": "Research client",
  "max_per_call_sompi": 50000000,
  "daily_limit_sompi": 500000000,
  "total_limit_sompi": 5000000000,
  "allowed_endpoint_slugs": ["kaspa-utxos"],
  "expires_at": "2027-01-01T00:00:00Z"
}
```

Validation rules:

* `0 < max_per_call_sompi <= daily_limit_sompi <= total_limit_sompi`
* `allowed_endpoint_slugs` (optional): at most 50 slugs matching `^[a-z0-9][a-z0-9._-]{0,99}$`
* `expires_at` (optional): must be strictly in the future
* Active key limit per account (default `25`) enforced under a `SELECT ... FOR UPDATE` row lock on `merchants.id`

Returns `201 Created` with `Cache-Control: no-store` and `{"key": "kgb_...", "item": { ... }}`. The plaintext `key` is shown once only.

### `POST /api/agent-budgets/keys/{key_id}/revoke`

Idempotently sets `status = "revoked"` and `revoked_at = now`. Strict ownership isolation returns `404` for any key not owned by the authenticated account. Returns `200 OK` with `{"item": { ... }}`.

## Proxy Enforcement on `/p/{slug}`

Clients send `X-KasGate-Agent-Key: kgb_...` alone (combining it with another payment header returns `400 invalid_payment_header`). The gateway strips `X-KasGate-Agent-Key` from all forwarded upstream requests so the secret never leaves KasGate.

### Tenant Isolation and Backing Balance

Each budget key is backed exclusively by the `prepaid_balances` row belonging to `(merchant_id = endpoint.merchant_id, payer_public_key = payer_public_key(owner.kaspa_address))`, where `owner` is the account that minted the key. A budget key can never debit another account's or another buyer's prepaid balance.

### Atomic Accounting and Error Codes

Within a single database transaction, the gateway locks `agent_budget_keys` (`FOR UPDATE`), performs UTC midnight rollover if `spent_today_date != today_utc`, validates limits in deterministic order, and locks the backing `prepaid_balances` row (`FOR UPDATE`):

| HTTP Status | Error Code | Condition |
| --- | --- | --- |
| `401` | `invalid_agent_key` | Malformed, unknown, or inactive owner key |
| `401` | `agent_key_revoked` | Key has been revoked |
| `401` | `agent_key_expired` | Key expiry timestamp has passed |
| `403` | `endpoint_not_allowed` | Target slug is not in `allowed_endpoint_slugs` |
| `403` | `per_call_limit_exceeded` | Quoted call price exceeds `max_per_call_sompi` |
| `403` | `daily_limit_exceeded` | `spent_today_sompi + price_sompi > daily_limit_sompi` |
| `403` | `total_limit_exceeded` | `spent_total_sompi + price_sompi > total_limit_sompi` |
| `403` | `insufficient_prepaid_balance` | Backing prepaid spendable balance is below call price |

### Failed Delivery Auto Credit Reversal

If the upstream connection fails (`502 upstream_error`) or returns an HTTP `5xx` status, the gateway atomically reverses the debit in a single transaction (locking `agent_budget_keys` then `prepaid_balances` in the same order): it restores `prepaid_balances`, records an `agent_budget_refund` ledger entry, and decrements `spent_total_sompi` (and `spent_today_sompi` when still on the same UTC date).

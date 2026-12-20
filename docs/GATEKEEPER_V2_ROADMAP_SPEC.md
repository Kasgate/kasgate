# GateKeeper v2 — Autonomous Agent Spend Controls (Post-Mainnet Roadmap)

- **Status:** Post-Mainnet Roadmap Specification *(Mainnet Beta ships first; not live on testnet yet)*
- **Base Commit:** `4da94d3` (`main`)
- **Author:** KasGate Engineering
- **Scope:** Non-custodial spend-policy engine, real-time observability & kill switches, and programmable escrow for autonomous AI agents paying HTTP 402 APIs on Kaspa L1

---

## 1. Overview & Roadmap Positioning

GateKeeper is KasGate's non-custodial spend-control layer for autonomous AI agents. While **Mainnet Beta** prioritizes core Kaspa L1 HTTP 402 settlement, merchant onboarding, and the unified multi-wallet experience, **GateKeeper v2** is the post-mainnet architecture for teams deploying production AI agents with real KAS budgets.

> **Status Notice:** Features described in this specification are **Post-Mainnet Roadmap** items and are **not yet live on Testnet-10**. Mainnet Beta ships first without blocking on GateKeeper v2.

### Non-Custodial Guardrails
- **Zero custody & zero pooled funds:** GateKeeper enforces spend policies without taking custody of treasury seed phrases or pooling funds across users. Agents sign transactions locally or via scoped, revocable session keys with strict spending envelopes.
- **Fail-closed policy evaluation:** Any policy parsing error, stale oracle feed, unreachable verification dependency, or budget ambiguity halts payment signing rather than failing open.
- **Deterministic auditability:** Every approved or blocked payment attempt produces a structured, verifiable policy decision record bound to the underlying Kaspa L1 settlement or zero-knowledge receipt.

---

## 2. High-Level Non-Custodial Architecture

```text
+-------------------------------------------------------------------------+
|                        Autonomous Agent Runtime                         |
|   (SDK / MCP Client / Agent Framework + Scoped TTL Session Keypair)     |
+------------------------------------+------------------------------------+
                                     |
                                     v
+-------------------------------------------------------------------------+
|                       GateKeeper v2 Policy Engine                       |
|  1. Velocity & Budget Windows (per-call / hourly / daily KAS & USD)     |
|  2. Merchant & Endpoint Allowlist / Denylist Matcher                    |
|  3. Slippage & Quote-Deviation Guardrails (oracle & 402 challenge diff) |
|  4. Circuit Breaker & Emergency Kill-Switch State Check                 |
+------------------+-----------------------------------+------------------+
                   | Deny (Fail-Closed)                | Allow
                   v                                   v
     +---------------------------+       +--------------------------------+
     |  Structured Denial Event  |       |  Local / Scoped Session Signer |
     |  + Live Alert Dispatch    |       |  -> Kaspa L1 Payment / Escrow  |
     +---------------------------+       +----------------+---------------+
                                                          |
                                                          v
                                         +--------------------------------+
                                         |  Policy-Bound Audit Receipt    |
                                         |  (L1 txid / ZK receipt + hash) |
                                         +--------------------------------+
```

### Core Components
1. **Policy Manifest (`gatekeeper.policy.json` / signed policy object):** Versioned, immutable-by-hash policy document signed by the treasury owner and loaded by the GateKeeper engine.
2. **Scoped Session Key Authority:** Short-lived, purpose-bound agent signing keys with explicit expiration (`ttl_seconds`), maximum cumulative spend, and allowed endpoint scopes — revocable immediately without rotating the root treasury key.
3. **Stateful Velocity Ledger (Local or Self-Hosted Redis/SQLite):** Tracks rolling and fixed-window spend counters in both integer sompi (KAS) and USD equivalent using signed, timestamped price snapshots.
4. **Alert & Webhook Dispatcher:** Non-blocking fan-out for threshold warnings, policy denials, anomaly triggers, and kill-switch activations.

---

## 3. Phased Rollout Plan

### Phase 1 — Core Spend Controls

> **Implementation status:** Phase 1 (Milestone GK-2.1), Phase 2 (Milestone GK-2.2) and Phase 3 (Milestone GK-2.3) are implemented in `apps/gatekeeper/`. Phase 1 adds the versioned policy manifest, multi-window KAS & USD velocity limits, merchant/endpoint allowlists and denylists, quote-deviation guardrails, and scoped TTL session keys, exposed under `/v2/policy` and `/v2/session-keys`. Phase 2 adds policy-bound audit receipts with optional Kaspa L1 txid / ZK receipt binding (`/v2/audit/receipts`), manual kill switches and automated circuit breakers for consecutive upstream 5xx responses, denial bursts and price-spike streaks (`/v2/kill-switch/*`, `/v2/circuit-breaker/*`), non-blocking HMAC-SHA256 signed HTTP webhook, Telegram and Slack alerts with SSRF protection, and optional SQLite durability for the spend ledger, session keys, audit receipts and manual kill switches (`GATEKEEPER_V2_DB_PATH`). Phase 3 (Milestone GK-2.3) adds conditional hold-and-release escrow (`/v2/escrow/lock`, `/v2/escrow`, `/v2/escrow/{escrow_id}`, `/v2/escrow/{escrow_id}/audit-and-release`, `/v2/escrow/{escrow_id}/refund`), automated response auditing (HTTP status, non-empty payload, JSON validity and required keys, SHA-256 content-hash binding, latency SLA and upstream signature checks), and signed dispute evidence bundles (`/v2/disputes`) that pause further spend to the failing origin through the Phase 2 circuit breaker and emit a `dispute_triggered` alert; escrow records and dispute bundles are persisted alongside the other v2 state when `GATEKEEPER_V2_DB_PATH` is set, and dispute bundles are HMAC-SHA256 signed when `GATEKEEPER_DISPUTE_SIGNING_SECRET` is configured. Settlement goes through a pluggable covenant adapter whose default is a deterministic, non-custodial reference adapter that never holds keys or moves funds, ready for Kaspa L1 covenant primitives once they are finalized. GateKeeper v2 stays disabled unless a policy is configured (`GATEKEEPER_POLICY_PATH`), so GateKeeper v1 behaviour is unchanged by default. Phases 1–3 are implemented in `apps/gatekeeper/`; Testnet-10 deployment and verification plus Red-Team sign-off are pending before any Mainnet Beta promotion.

Focus: Prevent runaway agent spend, rogue endpoints, and manipulated quotes before a single transaction is signed.

| Capability | Specification |
| --- | --- |
| **Multi-Window KAS & USD Velocity Limits** | Enforce simultaneous caps per request (`max_per_call_sompi` / `max_per_call_usd`), rolling 1-hour, rolling 24-hour, and monthly windows. Evaluation uses integer sompi arithmetic and timestamped USD spot quotes; stale quotes beyond `max_quote_age_sec` fail closed. |
| **Strict Merchant & Endpoint Allowlists / Denylists** | Match by verified merchant ID, canonical origin (`https://host`), and normalized route prefix. Support `allowlist_only` mode (deny everything not explicitly listed) and explicit `denylist` overrides that always take precedence over allowlists. |
| **Slippage & Quote-Deviation Guardrails** | Compare the HTTP 402 payment challenge amount against (a) the endpoint's cataloged baseline price, (b) the agent's quoted expectation, and (c) live KAS/USD spot pricing. Block execution if price drift or swap slippage exceeds configurable `max_deviation_bps` (e.g., 150 bps). |
| **Scoped TTL Agent Session Keys** | Issue ephemeral agent keypairs bound to a specific policy hash, expiration timestamp (`expires_at`), max cumulative spend, and allowed destination set. Expired or revoked session keys are rejected immediately prior to signing. |

### Phase 2 — Real-Time Observability & Circuit Breakers

Focus: Give operators instant visibility into autonomous spend and one-click/automated emergency stops.

| Capability | Specification |
| --- | --- |
| **Policy-Bound L1 & ZK Audit Receipts** | Attach a deterministic `policy_hash`, `session_key_id`, and decision timestamp to each paid request's audit log, linking directly to the Kaspa L1 transaction ID or zero-knowledge payment receipt for verifiable post-hoc accounting. |
| **Instant Kill-Switch Circuit Breakers** | Support both **manual kill switches** (per-agent, per-session-key, or global freeze via API/CLI/dashboard) and **automated circuit breakers** triggered by consecutive HTTP 5xx responses after payment, rapid denial bursts, or unexpected price spikes. |
| **Live Telegram, Slack & HTTP Webhook Alerts** | Emit signed JSON webhook payloads (`HMAC-SHA256`) and formatted notifications to Telegram and Slack on: budget utilization milestones (50% / 80% / 100%), policy denials, quote-deviation blocks, and circuit-breaker trips. |

### Phase 3 — Programmable Escrow & Automated Dispute Triggers

Focus: Protect high-value or multi-step agent purchases where response quality or delivery cannot be verified prior to payment.

| Capability | Specification |
| --- | --- |
| **Conditional Hold-and-Release Escrow** | Utilize non-custodial Kaspa L1 covenant/escrow primitives so funds are locked into a time-bounded release contract rather than transferred unconditionally upfront, releasing to the merchant upon verified delivery or refunding to the buyer after timeout. |
| **Automated Response Auditing** | Validate upstream API responses against policy-defined assertions (HTTP 2xx status, schema/JSON validity, non-empty payload, content-hash binding, and latency SLA) before authorizing escrow release. |
| **Dispute Triggers** | When an upstream endpoint fails audit checks (e.g., malformed payload, timeout, or signature mismatch), automatically emit a signed dispute evidence bundle, pause further spend to that endpoint via the Phase 2 circuit breaker, and route to refund/dispute resolution. |

---

## 4. Rollout Sequence & Dependencies

1. **Prerequisite (Mainnet Beta):** Stable Kaspa mainnet HTTP 402 settlement, merchant directory, and unified multi-wallet signing.
2. **Milestone GK-2.1 (Phase 1):** Ship versioned policy schema, sompi/USD multi-window counters, allowlist/denylist engine, quote-deviation checks, and scoped TTL session keys across the GateKeeper service and Buyer SDKs.
3. **Milestone GK-2.2 (Phase 2):** Ship policy-bound audit receipt exports, manual + automated kill-switch circuit breakers, and Telegram/Slack/HMAC webhook alerting.
4. **Milestone GK-2.3 (Phase 3):** Integrate Kaspa L1 covenant-backed conditional escrow, automated response-auditor hooks, and dispute evidence bundles once mainnet covenant primitives are finalized and audited.

---

## 5. Staging & CI Verification Gates

Every GateKeeper v2 phase must pass the following automated gates in CI and on a dedicated staging environment before mainnet promotion:

- **Fail-Closed Policy Suite:** Unit and property tests proving that malformed policies, expired session keys, stale price feeds, and counter-store outages always return `DENY` and never emit a signed transaction.
- **Boundary & Race-Condition Tests:** Concurrent agent spend bursts hitting exact per-call, hourly, and daily caps must never exceed configured limits (atomic check-and-increment semantics verified under parallel load).
- **Slippage & Manipulation Simulation:** Adversarial mock HTTP 402 servers returning inflated quotes, swapped recipient addresses, or spoofed USD equivalents must be blocked deterministically with structured denial events.
- **Kill-Switch Latency Gate:** Manual freeze and automated circuit-breaker triggers must halt subsequent signing attempts within `< 500ms` across active agent workers, verified with end-to-end integration tests.
- **Webhook Security & Delivery Gate:** Outbound Telegram, Slack, and custom HTTP webhooks must enforce SSRF protection on target URLs, sign payloads with `HMAC-SHA256`, and retry with bounded exponential backoff without blocking payment evaluation.
- **Escrow Timeout & Refund Drills (Phase 3):** Full L1 staging tests demonstrating both happy-path audited release and failed-delivery timeout refund with zero custodial intervention.

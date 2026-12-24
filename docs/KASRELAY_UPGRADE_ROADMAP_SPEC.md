# KasRelay Upgrade — Pay-Per-Call Node Access, Agent Routing & Operator Payouts (Post-Mainnet Roadmap)

- **Status:** Core Gateway and GateKeeper implementation complete (enriched 402 challenge, 1.5% KasRelay billing, proof of delivery receipts with `response_bytes`, `Idempotency-Key` safe retries, partial failure safety, `/.well-known/kasrelay.json` manifest, and GateKeeper reputation aware routing)
- **Base Commit:** `4781d4e` (`main`)
- **Author:** KasGate Engineering
- **Scope:** A full-stack upgrade of KasRelay, KasGate's companion layer for selling Kaspa node (and, later, compute and bandwidth) access per call over HTTP 402, integrated with GateKeeper agent discovery and spend guardrails and with KasGate Pay non-custodial settlement

---

## 1. Overview & Roadmap Positioning

KasRelay lets anyone who runs a Kaspa node sell read access to it, one paid call at a time, through KasGate. Today a node operator publishes a node API, lists it as a `kaspa-node` endpoint, and buyers pay the listed price per call like any other paid endpoint. The directory and catalog show a health badge (Synced, Syncing or Down) with latency and 24-hour uptime, and node sellers earn a reputation score from paid calls. Payment channels, signed receipts on channel calls and Private 402 are supported on the KasRelay path on testnet-10.

The **KasRelay Upgrade** turns this into a production-grade, agent-friendly marketplace for node access: a precise 402 challenge for unit-priced calls, proof-of-delivery receipts, safe retries, GateKeeper-aware discovery and spend limits, non-custodial operator payouts in KAS or stablecoins, and a simple, reproducible operator deployment.

> **Status Notice:** The core Gateway and GateKeeper implementation described in this specification, including **1.5% KasRelay billing**, is **live on Testnet-10 and Mainnet**. The product grid shows KasRelay as live. Later phases listed below keep their own status.

### Non-Custodial Guardrails
- **Strictly non-custodial and stateless:** no pooled operator balances and no escrow held by KasGate. Payments settle directly on Kaspa L1 to the operator's own address, or through the existing non-custodial KasGate Pay stablecoin settlement route.
- **Deterministic and idempotent:** a retried paid request is served at most once per payment, and every paid call can be tied to a verifiable receipt.
- **Configuration parity:** the same configuration model is used on testnet-10 and Mainnet Beta, with the network chosen explicitly and validated at start-up.
- **Fee:** KasRelay's platform fee is **1.5%**, active for `kaspa-node` endpoints. The fee is always shown separately from the operator payout.

---

## 2. Status Today

| Area | Today |
| --- | --- |
| Node listing | Operators list a node API as a paid endpoint with the `kaspa-node` role; buyers filter the directory and catalog with `role=kaspa-node`. |
| Health | About once a minute KasGate checks the node's `/v1/info`; buyers see Synced / Syncing / Down, latency, 24 h uptime and last check time. |
| Payments | Per-call HTTP 402 payments, payment channels and prepaid credit, with signed receipts; Private 402 supported on the relay path. |
| Operator accounting | Merchant operator statement (`kasgate-operator-statement-v1`) with CSV export. |
| Covenants | KasRelay node staking vault exists as a testnet-10 SilverScript contract (`docs/COVENANTS_V2.md`). |
| Missing | A KasRelay-specific 402 challenge for unit pricing, proof-of-delivery binding to response size or payload hash, a machine-readable KasRelay manifest for agents, partial-failure metering, stablecoin operator payouts, and KasRelay billing at the 1.5% fee. (Update: the core implementation, including 1.5% KasRelay billing, is now live.) |

---

## 3. Phased Rollout Plan

### Phase 1 — HTTP 402 Loop, Proof of Delivery & Safe Retries

Focus: make every KasRelay paid call precisely priced, verifiable and safe to retry.

| Capability | Specification |
| --- | --- |
| **Exact 402 challenge schema** | A documented challenge for KasRelay calls that states the unit price, the settlement route (direct L1 or vault/channel), a one-time nonce and a short time-to-live, reusing the existing `PAYMENT-REQUIRED` envelope so existing buyers keep working. |
| **Proof-of-delivery receipts** | Signed receipts binding the payment (transaction id or channel voucher) to the delivered payload hash and, where relevant, the response byte count, verifiable with the existing SDK receipt verifiers. |
| **Idempotency & ordering safety** | Support for an `Idempotency-Key` on paid retries so a network retry never charges twice, and clear rules for which payment is honoured when duplicate or out-of-order requests arrive. |

### Phase 2 — GateKeeper Integration for Autonomous Agents

Focus: let AI agents discover, compare and safely pay KasRelay nodes.

| Capability | Specification |
| --- | --- |
| **Discovery manifest** | A machine-readable `/.well-known/kasrelay.json` manifest listing a node's paid routes, unit prices, supported payment modes, health summary and network, consistent with the public catalog. |
| **Session spend caps & allowlists** | Edge-enforced per-session spend caps and endpoint/node allowlists for agents, aligned with the GateKeeper v2 policy model and scoped agent keys. |
| **Partial-failure metering & abort rules** | Documented rules for metering when a node answers partially, times out or fails mid-stream, including when a call is aborted, not charged, or credited back through failed-delivery auto-credit. |

### Phase 3 — Non-Custodial Operator Payouts & Fee Splits

Focus: pay node operators cleanly and transparently.

| Capability | Specification |
| --- | --- |
| **Direct KAS or stablecoin payout** | Operator payouts settle directly on Kaspa L1 in KAS, or through KasGate Pay's non-custodial 1:1 USDC/USDT settlement, with no escrow held by KasGate. |
| **Auditable fee split** | The operator share, the 1.5% KasRelay platform fee and the L1 network fee (passed through at cost) are shown as separate, auditable line items in receipts, statements and exports. |

### Phase 4 — Operator Packaging, Routing & Hardening

Focus: make running a KasRelay node simple, observable and resilient.

| Capability | Specification |
| --- | --- |
| **Single-container deployment & CLI** | One Docker container plus a setup CLI with strict environment validation and automatic, explicit testnet-10 / mainnet selection. |
| **Health & readiness probes** | Standard liveness and readiness endpoints, feeding the existing node health badge and GateKeeper routing. |
| **Reputation-aware routing** | GateKeeper routing that weighs node health, latency, uptime and seller reputation when choosing a node. |
| **Chaos & load test checklist** | A published test checklist covering node drops, slow responses, sync loss and traffic bursts before any mainnet promotion. |

---

## 4. Scope & Non-Goals

**In scope:** the 402 challenge and receipt extensions for KasRelay calls, agent discovery and spend controls, operator payouts and fee transparency, and operator packaging.

**Non-goals:**
- No custody, pooled balances or escrow held by KasGate.
- No change to the core payment verification rules of existing 402, channel or prepaid payments.
- No requirement for node operators to give up control of their node or keys.
- No real-world-asset tokenisation.

---

## 5. Rollout Sequence & Dependencies

1. **Prerequisite (Mainnet Beta):** stable mainnet HTTP 402 settlement, KasGate Pay settlement and the GateKeeper service on mainnet.
2. **Milestone KR-1 (Phase 1):** challenge schema, proof-of-delivery receipts and idempotent retries, after Mainnet Beta.
3. **Milestone KR-2 (Phase 2):** discovery manifest, session caps and allowlists, partial-failure rules; depends on KR-1 and aligns with the GateKeeper v2 roadmap and scoped agent keys.
4. **Milestone KR-3 (Phase 3):** operator payouts and auditable fee split; depends on KasGate Pay stablecoin settlement on mainnet and on KasRelay billing.
5. **Milestone KR-4 (Phase 4):** operator packaging, probes, routing and the chaos/load checklist.

---

## 6. Testing & Verification

- **Challenge & receipt conformance:** contract tests proving the KasRelay challenge matches the documented schema, older buyers still pay existing endpoints, and receipts verify in both the Python and JavaScript SDKs; a one-byte payload change fails verification.
- **Idempotency & replay suite:** concurrent and retried paid requests with the same idempotency key or payment settle exactly once; replays and mismatched requests are refused.
- **Partial-failure tests:** simulated timeouts, 5xx responses, truncated streams and node drops produce the documented metering outcome, with no double charge.
- **Spend-cap tests:** agent sessions never exceed per-call or session caps or reach non-allowlisted nodes, including under parallel load.
- **Payout & fee-split checks:** on-chain payout amounts and fee line items match receipts and statements to the sompi.
- **Network parity:** the same configuration is validated on testnet-10 and against mainnet settings, with wrong-network configurations refused at start-up.
- **Chaos & load checklist:** the Phase 4 checklist passes before mainnet promotion.

# Agent Keys & Earn/Spend Hooks (Post-Mainnet Roadmap)

- **Status:** Phase 1 and Phase 2 Implemented in `@kasgate/mcp-server` (`packages/mcp-server-node`) *(scoped revocable agent sub keys, BIP 340 `X-KasGate-Agent-Sig` provenance, receipt bound earn hooks, and unified earn/spend ledger export; covenant vault binding remains post mainnet)*
- **Base Commit:** `4781d4e` (`main`)
- **Author:** KasGate Engineering
- **Scope:** Scoped, revocable agent sub-keys in `kasgate-mcp` and the buyer SDKs, followed by receipt-bound earn hooks that let agents and workers get paid for the services they provide across KasRelay and KasGate Pay

---

## 1. Overview & Roadmap Positioning

Autonomous AI agents increasingly both **spend** KAS (paying HTTP 402 APIs and node access) and **earn** KAS (selling their own paid endpoints). Today an agent typically signs with a single buyer key, and the MCP server enforces client-side per-call and session spend caps.

This roadmap introduces **agent keys**: keys that are separate from the owner's treasury key, limited to a defined budget, scope and lifetime, and revocable at any time. It then adds **earn/spend hooks** so an agent can publish priced 402 endpoints and be paid only after a matching delivery receipt, with settlement going to the owner's KAS address or a KasGate Pay destination.

> **Status Notice:** Features described in this specification are **Post-Mainnet Roadmap** items and are **not yet live on Testnet-10 or Mainnet Beta**. They are sequenced after Mainnet Beta and after the covenant pay-as-you-go addendum's testnet sign-off. The GateKeeper v2 roadmap (`docs/GATEKEEPER_V2_ROADMAP_SPEC.md`) already describes scoped TTL agent session keys as part of its Phase 1 spend controls; this specification details the agent-key model and the earn side.

### Principles
- **Agent keys separate from treasury:** an agent never needs the owner's main wallet key.
- **Permissionless:** no KYC or card gates to create or use agent keys.
- **Non-custodial two-way settlement:** both spending and earning settle directly on-chain to the parties' own addresses; KasGate holds no funds.
- **Fail closed:** an expired, revoked, out-of-scope or over-budget agent key never signs a payment.

---

## 2. Status Today

| Area | Today |
| --- | --- |
| Buyer spend limits | The Python buyer SDK has a client-side spend cap; the MCP server pays under a per-call maximum and a session spend cap. |
| GateKeeper routing | The GateKeeper smart router checks a per-call cap and circuit breaker before every payment and reserves against a spend guard. |
| Agent discovery | Public catalog (`/.well-known/x402`, `/v1/catalog`, `/llms.txt`) and `KasGateClient.discover()`. |
| Missing | Scoped agent sub-keys, per-agent revocation, binding an agent key to one vault or voucher, provenance signatures, and receipt-bound payout hooks for agents that earn. |

---

## 3. Phased Rollout Plan

### Phase 1 — Scoped Agent Sub-Keys (Spend)

Focus: let owners hand agents limited spending power.

| Capability | Specification |
| --- | --- |
| **Per-agent or ephemeral spender keys** | Agent keys generated or delegated separately from the treasury key, optionally bound to one streaming vault or compute-voucher UTXO. |
| **Scope limits** | Each agent key is limited to allowed endpoints and KasRelay tags, a per-call price ceiling, an epoch (rolling or fixed window) spend cap, and an expiry expressed as a DAA score or timestamp. |
| **Revocation** | Owners can revoke an agent key immediately without rotating the treasury key. |
| **Provenance (optional)** | An optional `X-KasGate-Agent-Sig` header and owner attestation let sellers and auditors see which agent key authorised a call and which owner delegated it. |
| **SDK & MCP support** | `kasgate-mcp`, the Python buyer SDK and the JavaScript client can create, load, use and revoke agent keys. |

### Phase 2 — Earn Hooks (Get Paid for Services)

Focus: let agents sell services and be paid safely.

| Capability | Specification |
| --- | --- |
| **Agent-published endpoints** | Agents publish priced 402 endpoints, discoverable through the public catalog and the planned KasRelay manifest. |
| **Receipt-bound payouts** | An agent or worker is marked as paid only after a matching signed receipt with the expected `response_sha256`, so payment is tied to verified delivery. |
| **Payout destinations** | Earnings settle to the owner's KAS address or a KasGate Pay destination (including non-custodial stablecoin settlement), chosen by the owner. |
| **Earn/spend ledger** | A per-agent view of spend and earnings, exportable for accounting. |

---

## 4. Scope & Non-Goals

**In scope:** agent key issuance, scoping, revocation, provenance, SDK/MCP support, and receipt-bound earn hooks.

**Non-goals:**
- No custody of agent or owner funds by KasGate.
- No KYC, identity or card requirements.
- No change to on-chain settlement verification rules.
- Broader policy features (velocity windows, kill switches, escrow) remain in the GateKeeper v2 roadmap.

---

## 5. Rollout Sequence & Dependencies

1. **Prerequisite:** Mainnet Beta launched, and the covenant pay-as-you-go addendum signed off on testnet.
2. **Milestone AK-1 (Phase 1):** scoped agent sub-keys in `kasgate-mcp` and the SDKs.
3. **Milestone AK-2 (Phase 2):** receipt-bound agent/worker payout hooks across KasRelay and KasGate Pay.

Dependencies: signed receipts (`kasgate-receipt-v1`/`v2`), GateKeeper v2 policy model, covenant streaming vaults and compute vouchers, KasGate Pay settlement.

---

## 6. Testing & Verification

- **Scope enforcement:** agent keys cannot pay endpoints outside their allowlist, above the per-call ceiling, beyond the epoch cap, or after expiry; all such attempts fail closed before signing.
- **Revocation:** a revoked key is refused immediately across SDK and MCP processes.
- **Isolation:** compromise of an agent key never exposes or authorises use of the treasury key; spend is bounded by the key's limits and its bound vault or voucher.
- **Provenance:** `X-KasGate-Agent-Sig` and owner attestations verify, and tampered or mismatched signatures are rejected.
- **Earn hooks:** payouts are recorded only with a matching verified receipt; mismatched `response_sha256`, replayed receipts or wrong destinations are refused.
- **Concurrency:** parallel agent calls never exceed epoch caps.
- **Security review:** red-team pass on key delegation, revocation and payout binding before mainnet promotion.

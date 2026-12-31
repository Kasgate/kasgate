# GateKeeper v2 Addendum: Covenant-Backed Pay-As-You-Go Rails (Post-Mainnet Roadmap)

- **Status:** Implemented for Testnet-10 (Milestones CV-1, CV-2, CV-3 complete; strictly non-custodial)
- **Base Commit:** `4781d4e` (`main`)
- **Author:** KasGate Engineering
- **Scope:** Wire the GateKeeper smart router (`POST /v1/gatekeeper/route`) into the testnet-10 SilverScript covenant primitives (Streaming Micro-Call Vaults and Compute-Credit Vouchers) so agents can pay many small calls off-chain from user-funded covenant UTXOs
- **Related:** `docs/GATEKEEPER_V2_ROADMAP_SPEC.md`, `docs/COVENANTS_V2.md`

---

## 1. Overview & Roadmap Positioning

KasGate's covenant upgrades (`docs/COVENANTS_V2.md`) include a **streaming micro-call vault**, where a buyer funds a vault once and pays many calls with signed cumulative vouchers, and a **compute-credit voucher**, a covenant-bound prepaid credit. The GateKeeper smart router already pays by sub-cent channel voucher, falling back to prepaid and then on-chain.

This addendum connects the two: GateKeeper routing gains covenant payment modes so agents pay for streams of micro-calls from vaults and vouchers, with funds always held in user-funded L1 covenant UTXOs and per-call settlement done off-chain through signed cumulative state.

> **Status Notice:** This addendum is a **Post-Mainnet Roadmap** item. The covenant contracts exist on testnet-10, but the GateKeeper integration described here is **not yet live**. Mainnet ships first and is not blocked by this work.

### Non-Custodial Guardrails
- Funds stay in user-funded L1 covenant UTXOs; KasGate never holds vault or voucher funds and never signs for users.
- Per-call settlement is off-chain via signed cumulative state (sequence and cumulative settled amount), bound to the delivered response.
- Unspent funds return to the buyer through the covenant's cooperative close, seller close or timeout refund paths.

---

## 2. Status Today

| Area | Today |
| --- | --- |
| Streaming micro-call vault | Testnet-10 SilverScript contract with `coop_close`, seller `batch_close` and buyer `refund` after timeout (`docs/COVENANTS_V2.md`). |
| Compute-credit voucher | Testnet-10 covenant-bound voucher, single-spend with a single active redeemer. |
| Covenant gateway API | `/v1/covenants/*` compiles scripts, derives addresses and verifies signatures and figures; the gateway holds no keys. |
| GateKeeper router | Pays by channel voucher, then prepaid, then on-chain, under per-call caps and a circuit breaker. |
| Implemented (Testnet-10) | `covenant_streaming_vault` & `covenant_compute_voucher` routing modes, fail-closed UTXO/DAA/cap pre-flight, cumulative BIP-340 state signing & close/refund paths, `vault_open`/`vault_check`/`vault_close` MCP tools, and `/v1/gatekeeper/covenants/metrics` (JSON & Prometheus). |

---

## 3. Phased Rollout Plan

### Phase 1 — Covenant Payment Modes & Pre-Flight Checks

| Capability | Specification |
| --- | --- |
| **New payment modes** | Add `covenant_streaming_vault` and `covenant_compute_voucher` payment modes to GateKeeper routing, tried first on Testnet 10 when the caller prefers a vault or the call is below 20 KAS. The gateway accepts direct L1 payment at every amount from the 0.6 KAS minimum, with the same fee. On Testnet 10, the GateKeeper client pays from a funded vault or prepaid balance first below 20 KAS when one exists, falling back to direct L1. That fallback is not guaranteed: a failed vault preflight raises an error without falling back, and routing stops with an error if its attempts run out. On Mainnet, vaults and payment channels are disabled, and payment is direct L1 at any amount from the 0.6 KAS minimum. As a separate option, the Python SDK on either network uses an existing prepaid balance first below 20 KAS and falls back to direct L1 when that balance is unavailable or insufficient. |
| **Vault-aware pre-flight** | Before paying, check that the vault UTXO is unspent, that the remaining allowance covers the 402 price within the agent's budget caps, and that the current DAA score is below the vault expiry minus the close buffer. Fail closed on any failed check. |

### Phase 2 — Cumulative State Signing & Close Paths

| Capability | Specification |
| --- | --- |
| **Cumulative state signing** | SDKs and `kasgate-mcp` sign cumulative state per call: sequence, `cumulative_settled_sompi`, and the verified `response_sha256` of the delivered response. |
| **Close paths** | Support cooperative close (`coop_close`), unilateral seller `batch_close` before the close cut-off, and buyer refund after the vault timeout. |
| **Transferable compute vouchers** | Compute vouchers can be tied to agent policies (for example, scoped agent keys) and redeemed within their expiry. |

### Phase 3 — Tooling & Observability

| Capability | Specification |
| --- | --- |
| **MCP tools** | New `kasgate-mcp` tools to open, check and close a vault. |
| **Covenant health metrics** | Metrics for open vaults, accepted vouchers, closes, refunds and failed pre-flight checks. |

---

## 4. Scope & Non-Goals

**In scope:** GateKeeper routing integration, SDK/MCP signing and tooling, close and refund flows, and metrics.

**Non-goals:**
- No custody and no pooled funds.
- No change to the covenant scripts' on-chain rules without a separate review.
- No real-world-asset tokenisation; KAS only.
- Mainnet covenant parameters are published separately when final.

---

## 5. Rollout Sequence & Dependencies

1. **Prerequisite:** Mainnet launched; covenant contracts reviewed for the target network.
2. **Milestone CV-1 (Phase 1):** covenant payment modes and pre-flight checks.
3. **Milestone CV-2 (Phase 2):** cumulative state signing and all close paths.
4. **Milestone CV-3 (Phase 3):** MCP tools and metrics.
5. The agent keys roadmap follows this addendum's testnet sign-off.

Dependencies: `docs/COVENANTS_V2.md` contracts and `/v1/covenants/*` API, covenant payment channels, signed receipts, GateKeeper router.

---

## 6. Testing & Verification

Testnet sign-off criteria:

- A `kasgate-mcp` agent funds a Streaming Micro-Call Vault UTXO and runs **50 consecutive paid calls** through `/v1/gatekeeper/route` with **zero per-call L1 transactions**.
- Each call increments the sequence and `cumulative_settled_sompi` and binds a verified `response_sha256`.
- A cooperative close (`coop_close`) and a `batch_close` after a simulated node drop both settle correctly on-chain.
- Expired test vaults refund unspent funds to the buyer.

Additional checks:

- **Pre-flight fail-closed tests:** spent vaults, insufficient allowance, over-budget prices and vaults past the close cut-off are refused before any voucher is signed.
- **Replay & ordering:** replayed or out-of-order cumulative states are refused; concurrent calls never double-count.
- **Minimum close:** closes respect the 0.41 KAS minimum vault close.
- **Red-team pass** on voucher forgery, covenant id mismatch and close-vs-refund races.

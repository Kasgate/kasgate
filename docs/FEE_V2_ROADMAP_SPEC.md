# Fee v2 — Service Fee Structure & Backward-Compatible Rollout (Roadmap)

- **Status:** Approved fee structure; Milestones F2-1 through F2-4 implemented in gateway (KasGate Pay 0.75% / 0% Testnet 10 launch tier, GateKeeper / 402 1.0%, and KasRelay 1.5% active for `kaspa-node` endpoints)
- **Base Commit:** `4781d4e` (`main`)
- **Author:** KasGate Engineering
- **Scope:** The approved per-service fee structure for KasGate Pay, GateKeeper / HTTP 402 and KasRelay, the routing rules between direct L1 payments and the vault path, and the backward-compatible rollout for existing clients

---

## 1. Overview

GateKeeper and HTTP 402 charge a platform fee of `max(ceil(1% of price), 0.2 KAS)` on `kaspa-exact-v1` and k402, rounded up to a whole sompi. The x402 v2 `exact` scheme carries no platform fee. KasGate Pay has its own fee schedule.

---

## 2. Approved Fee Structure

| Item | Approved value |
| --- | --- |
| **KasGate Pay** | **0.75%** (0% launch tier on Testnet-10); direct L1 from **26.67 KAS** |
| **GateKeeper / HTTP 402** | **max(ceil(1.0% of price), 0.2 KAS)**; direct L1 from **0.6 KAS**; no platform fee on x402 v2 `exact` |
| **KasRelay** | **1.5%** (active for `kaspa-node` endpoints) |
| **Minimum fee output** | **0.2 KAS** |
| **Minimum fee output** | **0.2 KAS**, the practical minimum size of a separate fee output on L1 |
| **L1 network fees** | Passed through at cost, never merged into the KasGate fee |
| **Stablecoin settlement** | The swap spread is shown on its own line item, separate from the KasGate Pay fee |
| **Setup / monthly fees** | None |

Split HTTP 402 payments settle directly on L1 from 0.6 KAS, using the minimum fee output on smaller payments. Prepaid credit remains an optional payment method for repeated calls and for calls below 0.6 KAS. On Mainnet, vaults and payment channels are disabled; payment channels are optional on Testnet 10. KasGate Pay orders below 26.67 KAS may report an advisory vault route, but this does not enable vaults on Mainnet.

---

## 3. Status Today

- [CONTRACTS.md](CONTRACTS.md) and the root README describe the current fee rules.
- Fee v2 gateway and SDK changes are being prepared; the `/pay` demo stablecoin fix is handled separately.
- The one-step fund-and-pay vault flow is logged as a fast-follow after this rollout.

---

## 4. Milestones

### Milestone F2-1 — Gateway Fee Rules
- Per-service fee rates: KasGate Pay 0.75% (0% Testnet-10 launch tier), GateKeeper / 402 1.0%.
- Routing: 402 split payments settle directly on L1 from 0.6 KAS. Mainnet uses direct L1, apart from optional prepaid credit. Pay orders below 26.67 KAS report an advisory vault route; Pay vault and channel payments are limited to Testnet 10.
- Keep the 0.2 KAS minimum fee output and the 0.41 KAS minimum vault close.

### Milestone F2-2 — Backward-Compatible 402 Rate Change
Existing buyer SDKs check the legacy 1.5% split, which applies on Testnet only, so the change to 1.0% is rolled out with two supported rates on Testnet:
- **Upgraded clients** identify themselves with an explicit fee-version signal on each 402 request. The gateway then issues the 402 challenge at 1.0% and states the fee version and rate in the challenge, which upgraded SDKs validate.
- **Older clients** that do not send the signal receive the existing 1.5% challenge unchanged on Testnet only, so they keep working there.
- Receipts issued at either rate verify with the receipt verifiers.
- The legacy 1.5% fallback on testnet is retired after a short deprecation window following publication of the new SDK. On Mainnet, standard 402 endpoints use the 1.0% rate only.

### Milestone F2-3 — SDKs, MCP, Receipts, UI & Docs Together
- Python buyer SDK, JavaScript client and `kasgate-mcp` updated to send the fee-version signal and validate the advertised rate (fail closed on unexpected rates).
- Receipt checks, dashboard fee displays, the public fee summary and docs updated in the same release so existing clients and users are not confused or broken.
- Stablecoin swap spread shown separately from the KasGate Pay fee in checkout and receipts.

### Milestone F2-4 — KasRelay Billing
- KasRelay billing implements the 1.5% fee as part of the KasRelay upgrade roadmap, and it is active.

---

## 5. Scope & Non-Goals

**In scope:** fee rates, routing cut-offs, client compatibility, and fee transparency across SDKs, receipts, UI and docs.

**Non-goals:**
- No custody changes; payments still settle directly on-chain.
- No change to payment verification rules beyond the fee split.
- No setup or monthly fees.

---

## 6. Dependencies

- Buyer SDK and `kasgate-mcp` releases that understand the new fee version.
- Optional prepaid credit for HTTP 402, and optional payment channels on Testnet 10 only. Mainnet does not enable vaults or payment channels. Pay orders below 26.67 KAS report an advisory vault route.
- KasGate Pay stablecoin settlement for the separate swap-spread line.

---

## 7. Testing & Verification

- **Rate correctness:** fee amounts for Pay, 402 and vault closes match the approved rates and minimums to the sompi, including boundary values around 20 KAS, 26.67 KAS, the 0.2 KAS minimum fee output and the 0.41 KAS minimum vault close.
- **Routing:** HTTP 402 offers direct L1 payment from 0.6 KAS. Mainnet pays on direct L1, apart from optional prepaid credit, and does not enable vaults. Pay orders below 26.67 KAS report an advisory vault route, and orders at or above it settle directly on L1.
- **Compatibility:** older SDKs without the fee-version signal complete payments at 1.5% unchanged on Testnet only; upgraded SDKs pay at 1.0%; mixed traffic works.
- **Fail closed:** upgraded clients reject challenges advertising an unexpected or out-of-range rate.
- **Receipts:** receipts at both rates verify in both SDKs.
- **Transparency:** UI, dashboard and docs show the same rates, and the swap spread appears on its own line.
- **Regression:** full gateway, SDK, MCP and web test suites plus a red-team pass on fee tampering (short, missing or redirected fee outputs).

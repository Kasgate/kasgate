# Fee v2 — Service Fee Structure & Backward-Compatible Rollout (Roadmap)

- **Status:** Approved fee structure; Milestones F2-1 through F2-4 implemented in gateway (KasGate Pay 0.75% / 0% Testnet 10 launch tier, GateKeeper / 402 1.0%, and KasRelay 1.5% active for `kaspa-node` endpoints)
- **Base Commit:** `4781d4e` (`main`)
- **Author:** KasGate Engineering
- **Scope:** The approved per-service fee structure for KasGate Pay, GateKeeper / HTTP 402 and KasRelay, the routing rules between direct L1 payments and the vault path, and the backward-compatible rollout for existing clients

---

## 1. Overview

Today KasGate charges a single platform fee of 1.5% with a 0.2 KAS minimum on paid calls, channel closes and KasGate Pay accounting. **Fee v2** replaces this flat fee with a per-service structure, makes fees and routing transparent in the UI, receipts and docs, and keeps existing clients working during the transition.

---

## 2. Approved Fee Structure

| Item | Approved value |
| --- | --- |
| **KasGate Pay** | **0.75%** (0% launch tier on Testnet-10); direct L1 from **26.67 KAS** |
| **GateKeeper / HTTP 402** | **1.0%** of metered spend; direct L1 from **20 KAS** (smaller calls route through the vault path) |
| **KasRelay** | **1.5%** (planned; implemented when KasRelay billing is built) |
| **Minimum fee output** | **0.2 KAS** |
| **Minimum vault close** | **0.41 KAS** |
| **L1 network fees** | Passed through at cost, never merged into the KasGate fee |
| **Stablecoin settlement** | The swap spread is shown on its own line item, separate from the KasGate Pay fee |
| **Setup / monthly fees** | None |

The direct-L1 cut-offs exist because a percentage fee on a small payment would fall below the minimum fee output and because very small outputs run into Kaspa's storage-mass (KIP-9) limits. Calls below the cut-off are paid through the vault path (payment channel or prepaid credit), where the fee is charged once per close or deposit.

---

## 3. Status Today

- The public docs and README describe the current flat 1.5% fee with a 0.2 KAS minimum.
- Fee v2 gateway and SDK changes are being prepared; the `/pay` demo stablecoin fix is handled separately.
- The one-step fund-and-pay vault flow is logged as a fast-follow after this rollout.

---

## 4. Milestones

### Milestone F2-1 — Gateway Fee Rules
- Per-service fee rates: KasGate Pay 0.75% (0% Testnet-10 launch tier), GateKeeper / 402 1.0%.
- Routing: 402 calls below 20 KAS and Pay orders below 26.67 KAS go through the vault path.
- Keep the 0.2 KAS minimum fee output and the 0.41 KAS minimum vault close.

### Milestone F2-2 — Backward-Compatible 402 Rate Change
The 402 fee is checked by existing buyer SDKs against the current 1.5% split, so the change to 1.0% is rolled out with two supported rates:
- **Upgraded clients** identify themselves with an explicit fee-version signal on each 402 request. The gateway then issues the 402 challenge at 1.0% and states the fee version and rate in the challenge, which upgraded SDKs validate.
- **Older clients** that do not send the signal receive the existing 1.5% challenge unchanged, so they keep working.
- Receipts issued at either rate verify with the receipt verifiers.
- The legacy 1.5% fallback on testnet is retired after a short deprecation window following publication of the new SDK. Mainnet Beta uses the 1.0% rate only.

### Milestone F2-3 — SDKs, MCP, Receipts, UI & Docs Together
- Python buyer SDK, JavaScript client and `kasgate-mcp` updated to send the fee-version signal and validate the advertised rate (fail closed on unexpected rates).
- Receipt checks, dashboard fee displays, the public fee summary and docs updated in the same release so existing clients and users are not confused or broken.
- Stablecoin swap spread shown separately from the KasGate Pay fee in checkout and receipts.

### Milestone F2-4 — KasRelay Billing
- KasRelay billing implements the planned 1.5% fee as part of the KasRelay upgrade roadmap.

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
- Vault path (payment channels and prepaid credit) for calls below the cut-offs.
- KasGate Pay stablecoin settlement for the separate swap-spread line.

---

## 7. Testing & Verification

- **Rate correctness:** fee amounts for Pay, 402 and vault closes match the approved rates and minimums to the sompi, including boundary values around 20 KAS, 26.67 KAS, the 0.2 KAS minimum fee output and the 0.41 KAS minimum vault close.
- **Routing:** calls below each cut-off route through the vault path; calls at or above it settle directly on L1.
- **Compatibility:** older SDKs without the fee-version signal complete payments at 1.5% unchanged; upgraded SDKs pay at 1.0%; mixed traffic works.
- **Fail closed:** upgraded clients reject challenges advertising an unexpected or out-of-range rate.
- **Receipts:** receipts at both rates verify in both SDKs.
- **Transparency:** UI, dashboard and docs show the same rates, and the swap spread appears on its own line.
- **Regression:** full gateway, SDK, MCP and web test suites plus a red-team pass on fee tampering (short, missing or redirected fee outputs).

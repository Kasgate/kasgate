# One-Step Fund-and-Pay Vault Flow (Post-Mainnet Roadmap)

- **Status:** Implemented in Gateway and MCP Client (Phases 1 to 3 complete; additive and opt-in)
- **Base Commit:** `4781d4e` (`main`)
- **Author:** KasGate Engineering
- **Scope:** Let a first-time caller fund a micro-call vault (payment channel) and make its first paid call in a single step, instead of funding, waiting for confirmation, registering and then paying separately

---

## 1. Overview & Roadmap Positioning

Small HTTP 402 calls cannot always be paid with one on-chain transaction each: very small outputs run into Kaspa's storage-mass (KIP-9) limits, and a minimum fee output applies. For those calls, KasGate routes the caller through a vault path (payment channel or prepaid credit), where the caller deposits once and then pays many calls off-chain.

With the approved fee structure, calls below the direct-L1 cut-off route automatically through the vault path:

- **GateKeeper / HTTP 402:** 1.0% of metered spend; calls below **20 KAS** route through the vault path.
- **KasGate Pay:** 0.75%; direct L1 from **26.67 KAS**.
- **Minimum fee output:** 0.2 KAS. **Minimum vault close:** 0.41 KAS. L1 network fees are passed through at cost.

> **Status Notice:** Phases 1 to 3 are implemented as an additive, opt-in extension in the gateway (`POST /v1/prepaid/fund-and-pay`, `POST /v1/channels` with optional `first_voucher` and `idempotency_key`, and 402 discovery advertisement), `@kasgate/mcp-server` (`fundAndPay` helper with automatic two-step fallback), and `docs/CONTRACTS.md`.

---

## 2. Status Today

The existing two-step vault flow works, but a first-time caller needs more than one step:

1. The buyer's SDK fetches the channel parameters and funds the channel covenant with its own funding transaction.
2. The buyer waits for the funding transaction to be confirmed.
3. The buyer registers the channel with the gateway (signed channel registration).
4. Only then does the buyer sign the first voucher and make the first paid call.

For a caller that only wants one or two small calls, these steps add delay and friction. The goal is to collapse them into one user action without weakening any settlement rule.

---

## 3. Goal

A first-time caller who hits a vault-routed 402 can, in one SDK call (and one wallet approval for human users), fund a vault **and** have the first paid call served, with the same non-custodial guarantees as today: funds stay in the user-funded covenant, vouchers are signed by the buyer, and unspent funds return to the buyer.

---

## 4. Phased Rollout Plan

### Phase 1 — Contract & Design

| Item | Specification |
| --- | --- |
| **Wire contract** | Specify how a channel open/registration can carry the first voucher (sequence 1), or how a prepaid deposit can carry the first debit, as an additive, opt-in extension in `docs/CONTRACTS.md`. |
| **Confirmation policy** | Define the risk policy for serving the first call while funding is not yet confirmed (for example, a per-vault cap on unconfirmed first calls, or waiting for acceptance), with fail-closed behaviour if funding is never seen. |
| **Idempotency keys** | Define idempotency for the combined fund-and-pay request so retries never fund twice or debit twice. |

### Phase 2 — Gateway & SDK Implementation

| Item | Specification |
| --- | --- |
| **Gateway** | Accept the combined open-with-first-voucher (or deposit-with-first-debit), verify funding exactly as today, and record the first call atomically. |
| **Buyer SDKs & MCP** | Python SDK, JavaScript client and `kasgate-mcp` get a one-step helper that funds, registers and pays in one call, falling back to the existing two-step flow when the gateway does not advertise support. |
| **Automatic routing** | Vault-routed 402 challenges can advertise one-step support so SDKs choose it automatically for first-time callers. |

### Phase 3 — Refunds, Edge Cases & UX

| Item | Specification |
| --- | --- |
| **Failure handling** | If the first call's upstream fails, the first voucher/debit is handled by the existing failed-delivery rules; if funding fails, nothing is registered. |
| **Refunds** | Unspent vault funds return to the buyer through the existing cooperative close, seller close or timeout refund paths; the 0.41 KAS minimum vault close is respected. |
| **Plain-language UX** | Dashboard and docs explain the one-step flow in plain language ("Fund once, pay as you go"). |

---

## 5. Scope & Non-Goals

**In scope:** additive protocol extension, gateway verification, SDK/MCP helpers, retries, refunds and docs.

**Non-goals:**
- No custody: KasGate never holds or signs for vault funds.
- No change to covenant scripts' settlement rules or to the existing two-step flow, which remains supported.
- No change to fee rates or cut-offs.

---

## 6. Rollout Sequence & Dependencies

1. **Prerequisite:** fee v2 structure live (vault routing below the cut-offs) and Mainnet Beta launched.
2. **Milestone OS-1 (Phase 1):** contract and risk policy agreed and published.
3. **Milestone OS-2 (Phase 2):** gateway and SDK/MCP one-step support, opt-in and backward compatible.
4. **Milestone OS-3 (Phase 3):** failure, refund and UX completion.

Dependencies: covenant payment channels (`kasgate-channels-v1`), prepaid credit (`kasgate-prepaid-v1`), signed channel registration, and signed receipts on channel calls.

---

## 7. Testing & Verification

- **Happy path:** a first-time caller funds and completes the first call in one SDK call; the vault is funded on-chain exactly once and the first voucher is recorded.
- **Idempotency:** repeated or concurrent one-step requests with the same idempotency key create one vault and one first debit.
- **Funding failures:** missing, underfunded, wrong-script or wrong-network funding is refused and nothing is registered.
- **Confirmation policy:** behaviour while funding is unconfirmed matches the documented risk policy; funding that never confirms never leaves a payable vault.
- **Upstream failure:** a failed first call follows the existing failed-delivery rules without double debit.
- **Close & refund:** cooperative close, seller close and timeout refund return the correct amounts, respecting the 0.41 KAS minimum vault close.
- **Backward compatibility:** existing two-step clients keep working unchanged.
- **Red-team pass:** replay, front-running and race attempts on the combined request.

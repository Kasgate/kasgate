# KasGate Multi-Wallet Expansion — Implementation Spec (Post-Wave 4C)

- **Status:** Spec-Only Checkpoint (Implementation queued for after weekly usage reset — Thu Dec 17, 2026, 4:05 PM ICT)
- **Base Commit:** `a2c9d0c55097c4e3b753c883b19aa98d9e8adab8` (`main` after Wave 4C)
- **Owner:** `01 - KasGate Architect`
- **Target Execution Split:** 3 non-overlapping parallel PRs (`02`, `04`, `05`) + `01` cross-review & `00` merge gate

---

## 1. Goals & Non-Goals

### Goals
1. **Universal `kaspa:` QR + Direct Address Fallback (Mobile & Hardware Wallets):** Every human checkout surface (`auto.js` sheet, `/pay` hosted checkout, prepaid top-up, and refund payout flows) supports scanning a standard `kaspa:` URI QR code or copying exact payment details with zero browser extension required — supporting **Kaspium, Tangem, Ledger (KasVault), OneKey, and Kaspa NG**.
2. **Unified Multi-Wallet Connector Modal (`KasWare | Kastle | KaspaCom | Pay via QR`):** Replace direct `window.kasware` coupling with a single `WalletAdapter` interface and a shared connector modal so buyers and merchants connect once with their preferred Kaspa wallet.
3. **Headless / Programmatic Signing for AI Agents:** Keep SDK (`packages/buyer-sdk`, `packages/js-client`), `auto.js` programmatic hooks, and CLI keypair signing first-class and clearly documented alongside the human wallet modal for autonomous HTTP 402 and atomic 2-output stablecoin flows.

### Non-Goals
- No custodial key storage or wallet seed handling in KasGate web/gateway.
- No changes to on-chain settlement verification rules (`KaspaL1SettlementVerifier`, Wave 4B/4C 2-output invariants, or `kaspa:testnet-10` default network).
- No third-party remote QR image APIs (QR SVGs must be generated locally in-bundle so payment addresses/amounts never leak to an external QR service).

---

## 2. Pillar 1 — Universal `kaspa:` QR + Direct Address Fallback

### 2.1 URI Format & Determinism
- **Direct KAS single-output checkout / prepaid / refund:**
  - Canonical URI: `<address>?amount=<exact_kas_decimal>` (note: Kaspa addresses already include their `kaspa:` or `kaspatest:` HRP prefix, so NEVER double-prefix `kaspa:kaspa:...` or `kaspa:kaspatest:...`).
  - Optional `&message=<url_encoded_payload>` ONLY when a checkout memo/order binding is requested and wallet-safe (ASCII, <= 64 bytes).
  - Amount formatting: exact integer-sompi to decimal KAS conversion (`BigInt` arithmetic, strip trailing fractional zeros, never `Number` floating-point rounding).
- **Atomic 2-output stablecoin checkout (Wave 4C):**
  - Standard single-output `kaspa:` QR URIs cannot encode two distinct outputs (`swap_input_sompi -> deposit_address` + `protocol_fee_sompi -> treasury_address`) in most mobile/hardware wallets.
  - **Fail-closed UX rule:** For atomic 2-output stablecoin checkouts, QR/manual mode MUST clearly state that **both outputs must be in ONE Kaspa transaction** (or guide the buyer to a wallet/SDK supporting multi-output send: KasWare multi-send / Kastle / KaspaCom / Buyer SDK), displaying:
    1. Output 1: exact `swap_input_sompi` (KAS + sompi) + copyable `swap_deposit_address`
    2. Output 2: exact `protocol_fee_sompi` (KAS + sompi) + copyable `treasury_address`
    3. Exact `buyer_kas_txid` submission box (or auto-detection via existing gateway polling) verified by the existing Wave 4B/4C `KaspaL1SettlementVerifier`.
  - Never generate a single-output QR for a 2-output stablecoin order that would cause a buyer to send only Output 1 and fail verification.

### 2.2 Local QR Rendering & Copy UX
- Render crisp local SVG QR codes (`errorCorrectionLevel: "M"`, quiet zone >= 4 modules, high-contrast black-on-white frame on both light and dark themes) using a tiny zero-network client generator (shared helper in `apps/web/lib/kaspa-qr.ts`; inline minimal QR encoder or pre-rendered data URI for `auto.js`).
- Always pair the QR with:
  - Copyable full address (monospace, full wrap, one-click Copy + "Copied" state)
  - Copyable exact KAS amount (and sompi tooltip/caption)
  - Network badge (`Testnet-10` until Mainnet cutover) + countdown timer matching quote/order `expires_at`
  - "I've sent the payment — check status / paste txid" fallback wired to the existing gateway verification endpoints (`/v1/pay/orders/{id}/confirm` and `/v1/pay/stablecoin/settlements/{id}/payment`).

---

## 3. Pillar 2 — Unified `WalletAdapter` Interface & Connector Modal

### 3.1 Shared `WalletAdapter` Contract (`apps/web/lib/wallets/types.ts`)
```ts
export type WalletId = "kasware" | "kastle" | "kaspacom" | "qr";

export type WalletNetworkId =
  | "mainnet"
  | "testnet-10"
  | "testnet-11"
  | "testnet-12"
  | "devnet"
  | "simnet"
  | "unknown";

export interface WalletCapabilities {
  connect: boolean;
  signMessage: boolean;
  sendSingleOutput: boolean;
  sendMultiOutput: boolean; // Required for atomic 2-output stablecoin checkout
  networkSwitch: boolean;
}

export interface WalletAccount {
  address: string;
  publicKey?: string;
  network: WalletNetworkId;
}

export interface WalletSendOutput {
  address: string;
  sompi: bigint;
}

export interface WalletSendOptions {
  priorityFeeSompi?: bigint;
  payload?: string;
}

export interface WalletAdapter {
  readonly id: WalletId;
  readonly label: string;
  readonly capabilities: WalletCapabilities;
  isAvailable(): boolean;
  connect(expectedGatewayNetwork: string): Promise<WalletAccount>;
  getAccount(): Promise<WalletAccount | null>;
  getNetwork(): Promise<WalletNetworkId>;
  signMessage(message: string): Promise<{ signature: string; publicKey?: string }>;
  sendKaspa(toAddress: string, sompi: bigint, options?: WalletSendOptions): Promise<{ txid: string }>;
  sendAtomicTwoOutput?(
    outputs: readonly [WalletSendOutput, WalletSendOutput],
    options?: WalletSendOptions,
  ): Promise<{ txid: string }>;
  disconnect?(): Promise<void>;
}
```

### 3.2 Provider Implementations (`apps/web/lib/wallets/`)
1. **KasWare (`kasware-adapter.ts`):**
   - Wraps existing `apps/web/lib/kasware.ts` (`window.kasware`), preserving `normalizeKaswareNetwork`, `kaswareNetworkRefusal`, `isPublicKey`, `isSignatureToken`, `txIdFromSendResult`, and Schnorr/ECDSA message signing for `wallet-proof.tsx`, `buyer-refunds.tsx`, `refunds-panel.tsx`, and `onboarding-wizard.tsx`.
   - Zero regression to existing KasWare flows.
2. **Kastle Wallet (`kastle-adapter.ts` — priority add):**
   - Detects `window.kastle` (extension + mobile injected browser).
   - Implements `connect` (`connect()` / `getAccount()`), `getNetwork()` normalized through shared `normalizeWalletNetwork()`, `signMessage()` (returns signature + public key normalized to gateway shape), and `sendKaspa()` (maps Kastle's `sendKaspa` / `signAndBroadcastTx` API and extracts 64-hex lowercase `txid`).
   - Fail-closed network check: refuses signing/sending if Kastle reports a network different from `expectedGatewayNetwork` (e.g. `mainnet` while on `kaspa:testnet-10`), plus address-prefix guard (`kaspatest:` vs `kaspa:`).
3. **KaspaCom Wallet (`kaspacom-adapter.ts` — priority add):**
   - Zero-install web wallet connector (browser popup / postMessage or deep-link bridge per KaspaCom's official web-wallet protocol, verified against pinned origin allowlist — NEVER `postMessage(..., "*")` for signed payloads).
   - Supports account connection, network verification, message signing, and single/multi-output payment handoff without requiring a browser extension.
   - Graceful timeout + popup-blocked fallback pointing directly to `Pay via QR`.
4. **QR / Hardware Fallback (`qr-adapter.ts`):**
   - Always `isAvailable() === true`; opens the Pillar 1 QR + Copy panel for Kaspium, Tangem, Ledger/KasVault, OneKey, and Kaspa NG.

### 3.3 Unified Connector Modal (`apps/web/components/wallet-connector-modal.tsx`)
- Renders 4 clear choices in order: **KasWare | Kastle | KaspaCom | Pay via QR**.
- Shows live detection badges (`Detected` / `Install` / `Web Wallet` / `Mobile & Hardware`).
- Persists last-selected `WalletId` in `localStorage` (non-sensitive preference only; never stores keys or signatures).
- Exposes React context/hook (`useWallet()`) so `wallet-proof.tsx`, `buyer-refunds.tsx`, `refunds-panel.tsx`, `onboarding-wizard.tsx`, `login-form.tsx`, and `/pay` all consume the same adapter without duplicating wallet detection logic.
- Responsive & accessible: verified at **375x812** and **1280x800** with zero horizontal overflow and zero `innerHTML` / `dangerouslySetInnerHTML`.

---

## 4. Pillar 3 — Headless / Programmatic Signing for AI Agents

- **Zero breaking changes** to `packages/buyer-sdk` (`KasGateClient`, `pay_atomic_two_output`) or `packages/js-client` (`KasGateClient`, `payAtomicTwoOutput`).
- Add a concise **"Humans vs. Autonomous Agents"** signing matrix in `apps/web/app/docs/pay/page.tsx` and `apps/web/app/quickstart/page.tsx` covering:
  - Human browser buyers: KasWare, Kastle, KaspaCom, or Universal QR (Kaspium / Tangem / Ledger / OneKey / Kaspa NG).
  - Autonomous AI agents: Python `kasgate-client` / MCP server, JS `@kasgate/client` (`kaspa-wasm`), and headless CLI keypair signing (HTTP 402 direct KAS + atomic 2-output stablecoin settlement).
- In `auto.js`, keep programmatic event hooks (`kasgate:order-created`, `kasgate:itemized-receipt`) and expose an optional `window.KasGatePay.setWalletAdapter(adapter)` hook so custom dApp shells or agent browsers can plug in any `WalletAdapter`.

---

## 5. Security & Fail-Closed Invariants

1. **Strict Network & Prefix Guard:** Every adapter enforces BOTH `getNetwork()` match (when reported) AND address HRP prefix match (`kaspatest:` on TN10, `kaspa:` on Mainnet) before signing or broadcasting.
2. **Exact Sompi Integrity:** All amounts stay `bigint` sompi end-to-end; URI decimal formatting uses pure `BigInt` division/modulo (zero `parseFloat` / IEEE-754 drift).
3. **Origin-Pinned Web Wallet Bridge:** KaspaCom popup/message bridge validates `event.origin` against an explicit HTTPS allowlist and binds every request/response with a per-call random nonce.
4. **No Untrusted DOM Injection:** QR SVG rendering and `auto.js` wallet buttons use `createElementNS` / React JSX exclusively (zero `innerHTML`, zero `dangerouslySetInnerHTML`, zero remote QR image URLs).
5. **Gateway Signature Verification Parity:** Verify Kastle and KaspaCom `signMessage` outputs against `apps/gateway/app/security.py` / `apps/gateway/app/trials.py` Schnorr/ECDSA normalization — fail closed on malformed signatures or mismatched pubkey-to-address derivation.

---

## 6. Non-Overlapping PR Split (Ready for Post-Reset Parallel Execution)

| PR | Owner | Branch | Strict File Scope | Deliverable |
|---|---|---|---|---|
| **PR-MW-1** | `02` (Kaspa Blockchain Eng) | `feat/mw-signature-and-uri-spec` | `apps/gateway/app/security.py`, `apps/gateway/app/trials.py`, `apps/gateway/tests/test_wallet_signatures.py` | Verify/normalize Kastle & KaspaCom Schnorr/ECDSA `signMessage` formats + pubkey-to-address derivation tests; confirm exact compatibility with existing `KaspaL1SettlementVerifier` & trial/prepaid/refund verification (zero breaking changes). |
| **PR-MW-2** | `04` (SaaS & UI Eng) | `feat/mw-unified-wallet-and-qr` | `apps/web/lib/wallets/**`, `apps/web/lib/kaspa-qr.ts`, `apps/web/lib/kasware.ts`, `apps/web/lib/kasgate-pay-auto-js.ts`, `apps/web/components/wallet-connector-modal.tsx`, `apps/web/components/kaspa-qr-card.tsx`, `apps/web/components/{wallet-proof,buyer-refunds,refunds-panel,onboarding-wizard,login-form,kasgate-pay-sandbox,stablecoin-settlement-panel}.tsx`, `apps/web/app/{pay,docs/pay,quickstart}/page.tsx`, `apps/web/lib/*.test.mjs` | Local `kaspa:` QR + Copy fallback (Pillar 1), unified `WalletAdapter` + KasWare/Kastle/KaspaCom/QR adapters + Connector Modal (Pillar 2), and Humans-vs-Agents docs + `auto.js` adapter hook (Pillar 3). 375px + 1280px Playwright verification. |
| **PR-MW-3** | `05` (Buyer SDK & Red-Team QA) | `feat/mw-redteam-and-sdk-docs` | `packages/buyer-sdk/README.md`, `packages/js-client/README.md`, `packages/js-client/tests/wallet-uri.test.ts`, `apps/gateway/tests/test_mw_redteam.py` | Red-Team test suite (URI double-prefix/float-rounding/network-spoof probes, KaspaCom origin-spoof/nonce-replay probes, malformed Kastle/KaspaCom signature vectors, atomic 2-output single-QR refusal check) + updated headless agent signing docs in JS/Python SDK READMEs. |

*(Zero file overlap across PR-MW-1, PR-MW-2, PR-MW-3. `03` is not needed unless PR-MW-1 uncovers a proxy-route contract gap.)*

---

## 7. Merge Gate & QA Checklist (Post-Reset)
- [ ] All 3 PRs pass 7/7 GitHub CI (`Gateway`, `Buyer SDK & MCP`, `Integration offline`, `Web`, `JS SDK`, `KasRelay`, `GateKeeper`).
- [ ] `01` Architect sign-off at exact head SHA on each PR.
- [ ] `05` QA PASS on PR-MW-1 & PR-MW-2 (including 375x812 + 1280x800 Playwright check for PR-MW-2); `02` Peer QA PASS on PR-MW-3.
- [ ] `00` Merge Gate approval -> single batched squash-merge (branches kept) -> single batched TN10 deploy (`testnet.kasgate.app`, `kaspa:testnet-10`).

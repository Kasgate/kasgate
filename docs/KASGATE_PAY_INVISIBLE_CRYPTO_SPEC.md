# KasGate Pay — "Invisible Crypto" Retail Upgrade (Post-Mainnet Roadmap)

- **Status:** Post-Mainnet Roadmap Specification *(Mainnet cutover remains separate and unblocked; only the unified wallet adapter + clean fiat display are prioritized for Mainnet launch)*
- **Base Commit:** `4da94d3` (`main`)
- **Author:** KasGate Engineering
- **Scope:** Consumer-grade, fiat-first retail & point-of-sale checkout powered by instant, non-custodial Kaspa L1 settlement

---

## 1. Overview & Launch Guardrails

KasGate Pay brings instant Kaspa L1 settlement to everyday commerce without forcing shoppers or store staff to learn blockchain mechanics. While **Mainnet** stays lean and unblocked, shipping with the unified wallet adapter and clean fiat-first price display, this specification outlines the **Post-Mainnet "Invisible Crypto" Retail Upgrade** for both buyers and merchants.

> **Status Notice:** This specification covers **Post-Mainnet Roadmap** enhancements. Mainnet launch is separate and unblocked by these workstreams.

### Non-Negotiable Architecture Guardrails
- **100% non-custodial:** KasGate never holds buyer or merchant private keys, wallet seeds, or withdrawal permissions.
- **Stateless settlement:** Funds move directly on-chain from buyer (or non-custodial on-ramp provider) to the merchant's own destination address or atomic swap settlement route.
- **Zero pooled funds & zero company floats:** KasGate never aggregates merchant balances into omnibus wallets and never fronts liquidity or float capital.
- **Fiat-first, zero-jargon UX:** Shoppers see familiar currency amounts (e.g., `$12.50`), a clear rate-lock countdown, and plain-language payment states — never raw sompi, UTXO mechanics, or mempool jargon.

---

## 2. Part 1 — Buyer-Side Experience

### 2.1 1-Tap Mobile QR & Pre-Filled `kaspa:` URI Deep-Link Checkout
- Generate deterministic, locally rendered SVG QR codes and 1-tap mobile deep links using canonical `kaspa:` URIs containing:
  - Merchant destination address (exact HRP prefix, no double-prefixing)
  - Exact KAS amount (computed via integer-sompi arithmetic to prevent rounding drift)
  - Short payment memo / intent ID binding the transaction to the checkout order
- Seamless compatibility across desktop, mobile, and hardware wallets:
  - **Browser / Mobile:** KasWare, Kastle, KaspaCom, Kaspium
  - **Hardware:** Tangem, Ledger
- Real-time Kaspa L1 detection confirms payment in seconds and transitions the checkout screen automatically without requiring manual txid copy-paste.

### 2.2 Embedded Non-Custodial Fiat-to-KAS On-Ramp Widget
- For shoppers who do not yet hold KAS, embed a third-party, non-custodial fiat-to-KAS on-ramp widget supporting **Apple Pay, Google Pay, and debit/credit cards**.
- **Direct-to-settlement routing:** The on-ramp is parameterized with the exact order amount and the merchant/settlement destination address so purchased KAS routes directly into settlement — **zero custody is ever held by KasGate**.
- Clear fee and rate disclosure before confirmation, with live order status tracking from card authorization through L1 settlement confirmation.

### 2.3 Fiat-First, Zero-Jargon UX
- **Primary fiat display:** Show the checkout total prominently in the merchant's chosen fiat currency (e.g., `$12.50 USD`), with the exact KAS conversion shown cleanly as secondary metadata.
- **Locked-rate countdown:** Display a clear, calm countdown timer showing how long the current exchange quote is locked, with automatic 1-click quote refresh if the timer expires before payment.
- **Plain-language status states:** Replace technical blockchain states with clear human steps:
  - `Ready to pay` -> `Payment detected` -> `Confirmed` (and actionable recovery guidance for `Quote expired` or `Underpaid`).

---

## 3. Part 2 — Seller-Side Experience

### 3.1 Mobile & Tablet `/pos` Counter Mode
- Purpose-built full-screen point-of-sale view (`/pos`) optimized for phones, iPads, and countertop tablets (375px mobile through 1280px+ desktop/tablet):
  - Fast fiat keypad entry (or preset item buttons) that generates an instant customer-facing QR screen.
  - **Instant visual & audio confirmation:** Crisp green confirmation animation and optional chime upon verified Kaspa L1 payment or 1:1 USDC/USDT settlement completion.
  - **Read-only Staff PIN isolation:** Front-of-house cashiers unlock `/pos` with a scoped Staff PIN that can *only* create charge QRs and view today's register receipts — completely isolated from merchant owner keys, API keys, refund actions, and payout address settings.

### 3.2 Shareable No-Code Payment Links & E-Commerce Plugins
- **No-code payment links (`kasgate.app/pay/...`):** Merchants create reusable or single-use hosted checkout links (fixed price or customer-entered amount) directly from the dashboard — ready to drop into invoices, social bios, or DMs.
- **Automated webhooks:** Signed `HMAC-SHA256` webhooks (`payment.detected`, `payment.confirmed`, `settlement.completed`, `payment.expired`) for instant order fulfillment in any backend or automation tool.
- **E-Commerce plugin scoping (Shopify & WooCommerce):**
  - **WooCommerce:** Lightweight PHP payment gateway plugin invoking hosted KasGate Pay checkout sessions and verifying signed fulfillment webhooks.
  - **Shopify:** Scoped integration using Shopify's supported off-site payment/checkout extension flows with webhook-driven order status updates.

### 3.3 Tax & Bookkeeping Exports + Non-Custodial Off-Ramp Hooks
- **Accounting-ready CSV/JSON exports:** Filterable by date range and settlement asset, exporting every completed order with:
  - Order ID & UTC/local timestamp
  - Original fiat amount & fiat currency
  - Settlement currency & exact settled amount (KAS, USDC, or USDT)
  - Exchange rate snapshot at settlement
  - Verifiable Kaspa L1 transaction hash (and EVM/Tron settlement transaction hash for stablecoin settlements)
- **Non-custodial off-ramp hooks:** Deep links and merchant-configured webhook hooks allowing merchants to route settled USDC/USDT or KAS from their own self-custodied wallet directly into their preferred regulated fiat off-ramp partner without KasGate ever touching the funds.

#### CSV export rows

CSV export: `GET /v1/pay/export.csv`. Each order has one order row, followed by one row for each completed refund. The JSON export `GET /v1/pay/export.json` keeps one entry per order.

In the Orders and Bookkeeping CSV exports, `fiat_amount` and `fiat_currency` are the price in the currency the merchant set, for example 5.00 and EUR. Orders without a stored price currency show the USD amount and USD. `gross_fiat_usd` is the order value in USD. All three are empty on refund rows.

Date filters (`from_ts`, `to_ts`, `from` and `to`) use the order creation date, so refunds appear in the period of their order, even when a refund was completed later.

The export includes at most 10000 orders. Refund rows do not count toward this limit, and every completed refund of an included order is exported with it. The `X-KasGate-Export-Truncated` response header is `true` when more orders matched.

These columns are appended to the CSV, after all earlier columns:

| Column | Meaning |
| --- | --- |
| `row_type` | `order` or `refund` |
| `refund_id` | Identifier of the individual refund |
| `refund_txid` | Transaction id of the refund payout |
| `refund_kas` | Amount of the individual refund in KAS, with 8 decimal places |
| `refund_date_utc` | UTC time when the refund was completed |
| `refund_asset` | Asset of the refund: `KAS`, `USDC` or `USDT` |
| `refund_asset_amount` | Exact amount refunded in `refund_asset`: 8 decimal places for `KAS`, 6 for `USDC` and `USDT` |
| `refund_kas_usd_rate` | USD per KAS captured when the refund completed, with 8 decimal places. Empty for order rows and refunds without a stored rate |
| `refund_usd_value` | Refund value in USD, with 2 decimal places, rounded half up. `KAS` amount multiplied by `refund_kas_usd_rate`; `USDC` and `USDT` use the refunded asset amount at one USD per token. Empty whenever `refund_kas_usd_rate` is empty |
| `filing_currency` | Filing currency snapshotted when the order was created. Empty on orders recorded before this field existed |
| `kas_filing_rate_at_sale` | Filing currency per KAS at sale, on order rows. Empty when no sale snapshot was stored |
| `kas_filing_rate_at_refund` | Filing currency per KAS at refund completion, on refund rows. Empty when no completion snapshot was stored |

Refund rows link to their order through `session_id` and `order_id`. Order rows leave the individual refund columns empty and keep the existing refund summary columns (`refund_count`, `refunded_kas`, `refunded_usd` and `refund_tx_hashes`).

When a refund completes, the gateway captures the KAS/USD rate from the same oracle used by Pay checkout. If the oracle is unavailable, the refund still completes and both new fields remain empty. No fallback rate or backfill is used. Merchant refund objects, including `refunds[]` in `GET /v1/pay/orders/{session_id}` and `GET /v1/pay/orders/{session_id}/refunds`, return these fields as decimal strings, or `null` when unavailable.

---

## 4. Prioritization: Quick Wins vs. Deeper Integrations

| Track | Phase | Deliverables | Key Dependencies |
| --- | --- | --- | --- |
| **Mainnet (Pre-Requisite)** | Launch | Unified multi-wallet adapter + clean fiat-first price display | Existing KasGate Pay checkout & L1 settlement verifier |
| **Phase A — Quick Wins** | Post-Mainnet Wave 1 | 1-tap `kaspa:` URI QR & mobile deep links (KasWare, Kastle, KaspaCom, Kaspium, Tangem, Ledger); plain-language status states & locked-rate countdown; shareable no-code `kasgate.app/pay/...` links + webhooks; tax/bookkeeping CSV & JSON exports | Local QR generator, merchant link CRUD API, settlement ledger query endpoint |
| **Phase B — Countertop & Storefront** | Post-Mainnet Wave 2 | Mobile/tablet `/pos` Counter Mode with visual/audio 1:1 USDC/USDT confirmation and read-only Staff PIN isolation; WooCommerce payment gateway plugin | Scoped Staff PIN session token model (strictly non-privileged), plugin webhook verification SDK |
| **Phase C — Deeper Integrations** | Post-Mainnet Wave 3 | Embedded non-custodial fiat-to-KAS on-ramp widget (Apple Pay / Google Pay / card); Shopify integration; merchant non-custodial off-ramp partner hooks | Third-party non-custodial on-ramp provider agreement & sandbox API, Shopify partner app review |

---

## 5. Staging & Acceptance Criteria

Before any phase moves from staging to mainnet production, it must clear the following checks:

- **Non-Custodial Invariant Audit:** Verify zero private keys, seed phrases, or custodial balances exist anywhere in web, gateway, or POS storage; verify on-ramp destination addresses route straight to merchant/settlement outputs.
- **Wallet Interoperability Matrix:** End-to-end checkout tests on staging confirming `kaspa:` URI scanning, exact sompi amount parsing, and confirmation across KasWare, Kastle, KaspaCom, Kaspium, Tangem, and Ledger.
- **Staff PIN Privilege-Escalation Gate:** Automated security tests verifying a `/pos` Staff PIN token receives HTTP `403` on all merchant settings, payout-address updates, API-key rotation, and refund endpoints.
- **Responsive Viewport & Accessibility Check:** Verified clean layouts with zero horizontal overflow at `375px` mobile, `768px` tablet (`/pos`), and `1280px` desktop, plus legible high-contrast QR rendering in both light and dark modes.
- **Accounting Export Accuracy:** Automated reconciliation tests confirming exported CSV/JSON fiat amounts, settlement amounts, timestamps, and L1/EVM tx hashes match underlying database and on-chain records to the exact unit.
- **Webhook Reliability & Security:** Signed `HMAC-SHA256` payloads verified with replay-resistant timestamps, bounded retry backoff, and SSRF protection on merchant webhook URLs.

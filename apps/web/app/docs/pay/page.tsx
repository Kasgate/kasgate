import { IS_TESTNET } from "@/lib/config";
import { GuidedStoreSetupDocsNote } from "@/components/guided-store-setup-docs-note";
import { readSessionToken } from "@/lib/server/session";
import { merchantCtaHref } from "@/lib/store-onboarding";
import type { Metadata } from "next";
import { networkSample } from "@/lib/network-copy";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { PaySurfaces } from "@/components/pay-surfaces";
import { BUY_KAS_WITH_CARD_PATH, CASH_OUT_KAS_PATH } from "@/lib/pay-phase-c";
import { buildEmbedSnippet, getRail, KASGATE_PAY_SCRIPT_URL, PAY_STEPS, PAY_WEBHOOK_EVENTS, RECONCILIATION_STATUSES, KUSDT_TILE, RAIL_PICKER_RAILS, isComingSoonRail } from "@/lib/kasgate-pay";
import { KUSDT_TN10_COVENANT_ID } from "@/lib/kusdt-checkout";

const KUSDT_ROW_STATUS = KUSDT_TILE.enabled ? "experimental" : "coming_soon";
import { MAINNET_GATEWAY_URL, pageMetadata, TESTNET_GATEWAY_URL } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "KasGate Pay: 60 Second Merchant Guide",
  description: IS_TESTNET
    ? "Add non custodial KasGate Pay to any page with one script tag on Kaspa Testnet 10: Direct KAS and stablecoin settlement rails, price attributes, the window.KasGatePay API and signed receipt verification."
    : "Add non custodial KasGate Pay to any page with one script tag on Kaspa Mainnet: Direct KAS and stablecoin settlement rails, price attributes, the window.KasGatePay API and signed receipt verification.", path: "/docs/pay" });

const SNIPPET = buildEmbedSnippet({ merchant: "My Store", settlement: "usdc:base", address: getRail("usdc:base").sampleAddress });

const PRICE_MARKUP = `<!-- Any one of these is detected -->
<span data-kasgate-price="4.99" data-kasgate-item="Sticker pack">$4.99</span>

<div itemscope itemtype="https://schema.org/Product">
  <h3 itemprop="name">T-shirt</h3>
  <span itemprop="price" content="29.00">$29.00</span>
</div>

<div data-kasgate-item="Node starter kit">
  <span class="kasgate-price">$149.00</span>
</div>`;

const STABLECOIN_ENDPOINT_MARKUP = `<!-- Cross-origin store: point auto.js at YOUR server's stablecoin proxy -->
<script src="${KASGATE_PAY_SCRIPT_URL}" data-merchant="My Store" data-settlement="usdc:base"
  data-address="0x8080ba8A09D295Db21441702c4e4b06EF4CAB20d" data-mode="testnet"
  data-usdc-base-address="0x8080ba8A09D295Db21441702c4e4b06EF4CAB20d"
  data-stablecoin-endpoint="https://my-store.example/kasgate/stablecoin" async><\/script>`;

const STABLECOIN_ENDPOINT_CONTRACT = `// data-stablecoin-endpoint = the base URL of YOUR server. auto.js calls these paths under it (no redirects, 10 s timeout,
// JSON bodies, responses over 256 KiB are discarded). Forward each one to the gateway with YOUR kg_ API key; never put the key in the page.
GET   {endpoint}/config                         ->  GET  /v1/pay/stablecoin/config                       (public)
POST  {endpoint}/quote                          ->  POST /v1/pay/stablecoin/quote
        { "settlement_rail": "base:usdc", "merchant_payout_usd": "49.99" }
POST  {endpoint}/settlements                    ->  POST /v1/pay/stablecoin/settlements          (201)
        { "session_id": "pay_<32 hex>", "settlement_rail": "base:usdc", "merchant_payout_address": "0x...", "buyer_refund_address": "${IS_TESTNET ? "kaspatest:" : "kaspa:"}..." }
GET   {endpoint}/settlements/{id}               ->  GET  /v1/pay/stablecoin/settlements/{id}
POST  {endpoint}/settlements/{id}/payment       ->  { "buyer_kas_txid": "<64 hex>" }
POST  {endpoint}/settlements/{id}/sync          ->  polls the swap provider and binds the three hashes

// Success bodies are the gateway's, unchanged (quote: swap_input_sompi + protocol_fee_sompi = total_buyer_sompi;
// settlement: status, outputs[2], buyer_kas_txid, swap_order_id, swap_tx_hash, merchant_stablecoin_tx_hash). auto.js verifies the
// session, rail, amounts (merchant_payout_usd must equal the checkout price) and both outputs, and refuses anything that does not match.

// Errors: either shape is accepted. A machine code is mapped to plain copy and never shown raw.
// Gateway shape:  HTTP 4xx/5xx  { "error": "swap_cap_exceeded", "message": "above the $250 per-checkout cap" }
// Proxy shape:    HTTP 4xx/5xx  { "error": "above the $250 per-checkout cap", "code": "swap_cap_exceeded" }

// CORS (your page and your endpoint are on different origins): answer the preflight and allow your page's origin, the Content-Type
// header and the GET/POST methods. auto.js sends no cookies to a cross-origin endpoint, so authenticate the call yourself.`;

const ORDER_MARKUP = `<!-- Page-wide order references on the script tag -->
<script src="${KASGATE_PAY_SCRIPT_URL}" data-merchant="My Store" data-settlement="usdc:base"
  data-address="0x8080ba8A09D295Db21441702c4e4b06EF4CAB20d" data-mode="testnet"
  data-order-id="ORD-1001" data-invoice-id="INV-2026-0001" async></script>

<!-- Per product: its own SKU, or itemized lines that must add up to the price -->
<div data-kasgate-item="Starter bundle" data-sku="BNDL-01"
     data-items='[{"name":"Sticker pack","sku":"STK-5","quantity":2,"unit_usd":"4.99"},
                  {"name":"T-shirt","sku":"TEE-01","quantity":1,"unit_usd":"24.00"}]'>
  <span data-kasgate-price="33.98">$33.98</span>
</div>`;

const ITEMIZED_SAMPLE = `// The gateway's itemized_receipt on a settled session (GET /v1/pay/sessions/{session_id}, GET /v1/pay/orders/{session_id}).
// Copy JSON / Download JSON export exactly this object, so its BIP-340 signature verifies against the canonical JSON.
{
  "scheme": "kasgate-pay-itemized-receipt-v1",
  "network": "${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}",
  "key_id": "<64 hex: signing public key>",
  "receipt_id": "rcpt_<32 hex>",
  "session_id": "pay_0123456789abcdef0123456789abcdef",
  "order_id": "ORD-1001",
  "invoice_id": "INV-2026-0001",
  "issued_at_utc": "2026-12-12T00:05:00Z",
  "line_items": [
    { "name": "Sticker pack", "sku": "STK-5", "quantity": 2, "unit_usd": "4.99" },
    { "name": "T-shirt", "sku": "TEE-01", "quantity": 1, "unit_usd": "24.00" }
  ],
  "gross_usd": "33.98",
  "kas_amount": "339.80000000",
  "kas_usd_rate": "0.10000000",
  "rate_locked_at": "2026-12-12T00:00:00Z",
  "rate_expires_at": "2026-12-12T00:15:00Z",
  "rate_lock_seconds": 900,
  "merchant_id": "mrc_<id>",
  "merchant_authenticated": true,
  "deposit_address": "${IS_TESTNET ? "kaspatest:" : "kaspa:"}q...",
  "settlement_receipt_sha256": "<64 hex: sha256 of the canonical kasgate-receipt-v1 settlement receipt>",
  "platform_fee_kas": "5.09700000",
  "net_settlement_kas": "334.70300000",
  "kas_tx_id": "<64 lowercase hex: L1 payment txid, or null for a sandbox settlement>",
  "settlement_tx_hash": "<64 lowercase hex: L1 txid or 1:1 sandbox settlement reference>",
  "settlement_mode": "tn10_sandbox",
  "payment_kind": "pay",
  "signature": "<128 hex: BIP-340>"
}`;

const REFUND_SAMPLE = `# 1. Create a refund (merchant session or API key). Omit both amounts for a full refund.
curl -sS -X POST "$GATEWAY/v1/pay/orders/pay_0123456789abcdef0123456789abcdef/refunds" \
  -H "Authorization: Bearer $KASGATE_TOKEN" -H "Content-Type: application/json" \
  -d '{"asset":"KAS","amount_kas":"12.5","recipient_address":"${IS_TESTNET ? "kaspatest:" : "kaspa:"}qr22...","reason":"damaged item"}'
# -> {"refund_id":"rfd_<32 hex>","session_id":"pay_0123...","order_id":"ORD-1001","invoice_id":"INV-2026-0001",
#     "original_receipt_id":"rcpt_<32 hex>","status":"awaiting_payout","asset":"KAS","chain":"kaspa",
#     "refund_kas":"12.50000000","refund_sompi":1250000000,"refund_usd":"1.25","recipient_address":"${IS_TESTNET ? "kaspatest:" : "kaspa:"}qr22...",
#     "payout_uri":"${IS_TESTNET ? "kaspatest:" : "kaspa:"}qr22...?amount=12.50000000&message=kasgate:v1:pay-refund:rfd_...","memo":"kasgate:v1:pay-refund:rfd_...",
#     "reason":"damaged item","tx_hash":null,"settlement_mode":null,"refund_receipt":null,"created_at":"...","completed_at":null}
# A USDC / USDT refund returns payout_uri "usdc:base:0x...?amount=1.25&message=..." or "usdt:bnb:0x...?amount=...".

# 2. Send the payout from YOUR wallet (scan the QR or open payout_uri), then log its tx hash:
curl -sS -X POST "$GATEWAY/v1/pay/orders/pay_0123456789abcdef0123456789abcdef/refunds/rfd_<32 hex>/confirm" \
  -H "Authorization: Bearer $KASGATE_TOKEN" -H "Content-Type: application/json" \
  -d '{"tx_hash":"<64-hex KAS payout txid>"}'   # TN10 stablecoin refunds and demo orders: {"sandbox_simulate":true}
# -> {"refund_id":"rfd_<32 hex>","status":"completed","tx_hash":"...","settlement_mode":"l1","refund_receipt":{...}, ...}`;

const EXPORT_SAMPLE = `# Orders, filtered (all parameters optional)
curl -sS "$GATEWAY/v1/pay/orders?status=reconciled&order_id=ORD-1001&from_ts=2026-12-01T00:00:00Z&to_ts=2026-12-11T23:59:59Z&limit=50&offset=0" \
  -H "Authorization: Bearer $KASGATE_TOKEN"        # -> {"orders":[...],"total":1,"limit":50,"offset":0,"summary":{"order_count":1,...,"by_reconciliation_status":{...}}}

# Accounting & tax exports
curl -sS -o kasgate-pay-orders.csv  "$GATEWAY/v1/pay/export.csv?from_ts=2026-12-01T00:00:00Z&to_ts=2026-12-11T23:59:59Z"  -H "Authorization: Bearer $KASGATE_TOKEN"
curl -sS -o kasgate-pay-orders.json "$GATEWAY/v1/pay/export.json?status=reconciled&order_id=ORD-1001"                      -H "Authorization: Bearer $KASGATE_TOKEN"`;

const API_SAMPLE = `// Open a checkout yourself (for carts, custom buttons, SPAs)
window.KasGatePay.openCheckout({
  amount: "29.00",            // USD, max two decimals
  item: "T-shirt",
  merchant: "My Store",       // optional, defaults to data-merchant
  merchantId: "my-store",     // optional, defaults to data-merchant-id or a slug of the name
  settlement: "usdc:base",   // optional, defaults to data-settlement
  address: "0x17c84a8830744d0e437ec040b8E0af076e8EABD3",
  orderId: "ORD-1001",        // optional, data-order-id
  invoiceId: "INV-2026-0001", // optional, data-invoice-id
  sku: "TEE-01",              // optional, data-sku
  items: [{ name: "T-shirt", sku: "TEE-01", quantity: 1, unit_usd: "29.00" }], // optional, must total amount
});

// Itemized receipt of a settled checkout (rendered in the checkout sheet too)
window.addEventListener("kasgate-pay:itemized-receipt", (event) => {
  const { session_id, itemized_receipt } = event.detail;
});

// Re-scan after your page renders new prices (buttons are never duplicated)
window.KasGatePay.scan();

// React to completed checkouts (fired only for gateway-issued receipts)
window.addEventListener("kasgate-pay:receipt", (event) => {
  const { session_id, receipt } = event.detail; // "pay_<32 hex>" and the kasgate-receipt-v1 object
  // Never trust the browser: send the session id to your server, which calls
  // GET /v1/pay/sessions/{session_id} on the gateway and verifies the receipt (see below) before fulfilling.
  fetch("/orders/confirm", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id, txid: receipt.txid }),
  });
});

// With data-demo="true" only: unsigned local demo receipts (backend unreachable) use a separate event.
window.addEventListener("kasgate-pay:demo-receipt", (event) => {
  console.log("Demo only, do not fulfil:", event.detail.session_id, event.detail.receipt);
});

window.KasGatePay.version; // "1.0.0"`;

const SESSION_SAMPLE = `// GET /v1/pay/sessions/{session_id} once settled (abridged; *_sompi are integers on the gateway)
{
  "session_id": "pay_0123456789abcdef0123456789abcdef",
  "status": "settled",
  "network": "${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}",
  "merchant_id": "My-Store",
  "amount_usd": "29.00",
  "quoted_sompi": 29000000000,
  "kas_usd_rate": "0.10000000",
  "settlement_asset": "USDT",
  "settlement_chain": "bnb",
  "settlement_address": "0x17c84a8830744d0e437ec040b8E0af076e8EABD3",
  "deposit_address": "${IS_TESTNET ? "kaspatest:" : "kaspa:"}...",
  "settlement_kind": "l1",
  "txid": "<64 lowercase hex: Kaspa testnet-10 payment txid>",
  "payout": {
    "router": "tn10-sandbox-bridge",
    "mode": "swap_bridge_1to1_usd",
    "payout_asset": "USDT",
    "payout_chain": "bnb",
    "payout_amount_usd": "29.00",
    "status": "simulated_settled",
    "...": "..."
  },
  "receipt": {
    "endpoint_slug": "pay/My-Store",
    "key_id": "<64 lowercase hex: gateway receipt public key>",
    "request_sha256": "<sha256 of the JCS quote>",
    "response_sha256": "<sha256 of the JCS payout>",
    "response_status": 200,
    "scheme": "kasgate-receipt-v1",
    "settled_at": "2026-12-11T10:00:00.000Z",
    "txid": "<same L1 txid>",
    "gateway_signature": "<128 lowercase hex: BIP-340 signature>"
  }
}`;

const VERIFY_SAMPLE = `import { schnorr } from "@noble/curves/secp256k1.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, concatBytes, hexToBytes, utf8ToBytes } from "@noble/hashes/utils.js";
import { pageMetadata } from "@/lib/seo";

// RFC 8785 (JCS) for the flat JSON these objects contain: sorted keys, no whitespace.
const jcs = (v) =>
  v === null || typeof v !== "object"
    ? JSON.stringify(v)
    : "{" + Object.keys(v).sort().map((k) => JSON.stringify(k) + ":" + jcs(v[k])).join(",") + "}";
const sha = (s) => bytesToHex(sha256(utf8ToBytes(s)));
const toInt = (v) => (v === null ? null : Number(v)); // the web proxy returns *_sompi as strings

function taggedHash(tag, msg) {
  const t = sha256(utf8ToBytes(tag));
  return sha256(concatBytes(t, t, msg));
}

export function verifyPaySession(session, publishedKeys /* receipt_signing_pubkeys */) {
  const { receipt, payout } = session;
  if (!receipt || receipt.scheme !== "kasgate-receipt-v1") return false;
  if (!publishedKeys.some((k) => k.key_id === receipt.key_id)) return false;
  // 1. The gateway signed the receipt.
  const { gateway_signature, ...fields } = receipt;
  const digest = taggedHash("KasGate-Receipt-v1", utf8ToBytes(jcs(fields)));
  if (!schnorr.verify(hexToBytes(gateway_signature), digest, hexToBytes(receipt.key_id))) return false;
  // 2. The receipt commits to this exact quote and payout.
  const quote = {
    amount_usd: session.amount_usd, deposit_address: session.deposit_address, merchant_id: session.merchant_id,
    network: session.network, quoted_sompi: toInt(session.quoted_sompi), session_id: session.session_id,
    settlement_address: session.settlement_address, settlement_asset: session.settlement_asset,
    settlement_chain: session.settlement_chain,
  };
  if (sha(jcs(quote)) !== receipt.request_sha256) return false;
  if (sha(jcs({ ...payout, payout_amount_sompi: toInt(payout.payout_amount_sompi) })) !== receipt.response_sha256) return false;
  return receipt.endpoint_slug === "pay/" + session.merchant_id && receipt.txid === session.txid;
}`;

const RECONCILIATION_HELP: Record<(typeof RECONCILIATION_STATUSES)[number], string> = {
  pending: "Quote created; waiting for the buyer's KAS payment.",
  kas_confirmed: IS_TESTNET ? "The L1 KAS payment is verified on testnet-10." : "The L1 KAS payment is verified on Kaspa mainnet.",
  stablecoin_settled: IS_TESTNET ? "The instant swap partner delivers the 1:1 USDC or USDT payout to the merchant destination address (simulated on the TN10 sandbox)." : "The instant swap partner delivers the 1:1 USDC or USDT payout to the merchant destination address.",
  reconciled: "Payment, payout and receipt are matched to the order. Direct KAS orders reconcile once KAS is confirmed.",
};

export default async function KasGatePayDocsPage() {
  const merchantHref = merchantCtaHref((await readSessionToken()) !== null, "/dashboard#dash-pay");
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <p className="text-sm text-zinc-500">
        <Link href="/docs" className="hover:text-zinc-300">
          Docs
        </Link>{" "}
        / KasGate Pay
      </p>
      <div className="mt-2 flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">KasGate Pay in 60 seconds</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet-10</span>
        ) : (
          <span className="badge border-[#6bb5a3] bg-[#6bb5a3] font-mono text-[#0a1412]">LIVE</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        KasGate Pay turns any web page into a KAS checkout with one script tag. Buyers pay in KAS on Kaspa L1; you choose how you are paid. {IS_TESTNET ? (
          <>
            Everything here runs on Kaspa testnet-10: test KAS has no value and no real funds move. Try it first in the{" "}
            <Link href="/pay" className="text-kas-400 hover:text-kas-300">
              live sandbox
            </Link>
            .
          </>
        ) : (
          <>
            KasGate Pay runs on Kaspa mainnet with real KAS. KasGate never holds funds or private keys. Start with small amounts. See the{" "}
            <Link href="/pay" className="text-kas-400 hover:text-kas-300">
              integration guide
            </Link>
            .
          </>
        )}
      </p>

      <PaySurfaces merchantHref={merchantHref} />

      <section aria-labelledby="pay-suite-heading" className="mt-10 min-w-0" data-docs-pay-suite="">
        <h2 id="pay-suite-heading" className="text-xl font-semibold text-zinc-50">
          The complete KasGate Pay suite
        </h2>
        <p className="mt-2 text-sm text-zinc-400">
          The one line HTML embed below is one of several ways to accept KasGate Pay. Every option uses the same settlement rails, automatic confirmation, and signed receipts.
        </p>
        <ul className="mt-4 grid min-w-0 gap-3 sm:grid-cols-2">
          {[
            { href: merchantHref, title: "Pay Links", body: "Shareable hosted checkout links for invoices, chats, and social posts, created in the merchant dashboard." },
            { href: "/pos", title: "In Person POS", body: "Register and counter checkout for physical stores, with staff PINs and QR charges." },
            { href: "/docs/woocommerce", title: "WooCommerce", body: "Accept KasGate Pay in your WooCommerce store with the KasGate Pay plugin." },
            { href: "/docs/shopify", title: "Shopify", body: "Accept KasGate Pay at Shopify checkout as an offsite payment method." },
          ].map((item) => (
            <li key={item.href} className="min-w-0">
              <Link href={item.href} className="card block h-full min-w-0 p-4 transition hover:border-zinc-600">
                <span className="text-sm font-medium text-zinc-100">{item.title}</span>
                <span className="mt-1 block text-sm text-zinc-400">{item.body}</span>
              </Link>
            </li>
          ))}
        </ul>
        <ul className="mt-4 list-disc space-y-2 pl-5 text-sm text-zinc-400">
          <li>
            <span className="text-zinc-200">One line HTML embed (auto.js).</span> Paste one script tag to add a Pay with KasGate Pay button next to each price on any page. Steps 1 to 3 below
            walk through it.
          </li>
          <li>
            <span className="text-zinc-200">Direct KAS and multichain USDC/USDT settlement.</span> Choose Direct KAS, USDC on Base, USDT on Base, USDT on BNB, or USDT on Solana. See{" "}
            <a href="#settlement-rails" className="text-kas-400 hover:text-kas-300">
              settlement rails
            </a>
            .
          </li>
          <li>
            <span className="text-zinc-200">Automatic onchain confirmation.</span> KasGate watches Kaspa for the payment and confirms it on its own, so buyers never have to submit a
            transaction id by hand. Your store or server learns about confirmed payments through signed webhooks.
          </li>
          <li>
            <span className="text-zinc-200">BIP-340 signed receipts.</span> Settled payments carry a gateway signed receipt. The public signing keys are published at{" "}
            <code className="break-all font-mono text-zinc-300">{(IS_TESTNET ? TESTNET_GATEWAY_URL : MAINNET_GATEWAY_URL)}/.well-known/kasgate-keys.json</code> and in{" "}
            <code className="break-all font-mono text-zinc-300">{(IS_TESTNET ? TESTNET_GATEWAY_URL : MAINNET_GATEWAY_URL)}/.well-known/x402</code>.
          </li>
          <li>
            <span className="text-zinc-200">Buy and sell KAS.</span> Buyers who need KAS can{" "}
            <a href={BUY_KAS_WITH_CARD_PATH} target="_blank" rel="noopener noreferrer" className="text-kas-400 hover:text-kas-300">
              buy KAS by card
              <span className="sr-only"> (opens in a new tab)</span>
            </a>
            , and merchants can{" "}
            <a href={CASH_OUT_KAS_PATH} target="_blank" rel="noopener noreferrer" className="text-kas-400 hover:text-kas-300">
              sell KAS for cash
              <span className="sr-only"> (opens in a new tab)</span>
            </a>
            . Both open a third party service in a new tab.
          </li>
        </ul>
      </section>

      <section id="pos-setup" aria-labelledby="pos-setup-heading" className="mt-12 min-w-0 scroll-mt-24" data-docs-pos-setup="">
        <h2 id="pos-setup-heading" className="text-xl font-semibold text-zinc-50">
          In Person POS: how it works
        </h2>
        <p className="mt-2 text-sm text-zinc-400">
          In Person POS turns any phone or tablet into a KasGate Pay register for your counter. Set it up in three quick steps:
        </p>
        <ol className="mt-3 list-decimal space-y-2 pl-5 text-sm text-zinc-400">
          <li>
            In the{" "}
            <Link href="/dashboard#dash-pay" className="text-kas-400 hover:text-kas-300">
              Merchant Dashboard
            </Link>
            , create a staff PIN with 4 to 8 digits for each person who uses the register.
          </li>
          <li>
            Open{" "}
            <Link href="/pos" className="text-kas-400 hover:text-kas-300">
              the POS register
            </Link>{" "}
            on any phone or tablet, enter your Merchant ID and the staff PIN, and tap Unlock Register.
          </li>
          <li>
            Ring up each sale and show the QR charge to the customer. The payment confirms instantly on screen, and staff never see or change your
            owner payout settings.
          </li>
        </ol>
      </section>

      <section id="walletless-onboarding" aria-labelledby="walletless-onboarding-heading" className="mt-12 min-w-0 scroll-mt-24" data-docs-walletless-onboarding="">
        <h2 id="walletless-onboarding-heading" className="text-xl font-semibold text-zinc-50">
          Open a store without a crypto wallet
        </h2>
        <p className="mt-2 text-sm text-zinc-400">
          You do not need a Kaspa wallet to start selling with KasGate Pay. Create your store or sign in with any of these:
        </p>
        <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
          <li>
            <span className="text-zinc-200">Email code.</span> Enter your email and type the 6 digit code we send you. No password and no wallet needed.
          </li>
          <li>
            <span className="text-zinc-200">Passkey.</span> After you create your account with email, add a passkey in Security and Passkeys for one tap sign in with your fingerprint, face, or device PIN.
          </li>
          <li>
            <span className="text-zinc-200">Kaspa wallet.</span> Sign in with your Kaspa wallet as before.
          </li>
        </ul>
        <p className="mt-3 text-sm text-zinc-400">
          Start at{" "}
          <Link href="/onboarding" className="text-kas-400 hover:text-kas-300">
            Get started
          </Link>{" "}
          or{" "}
          <Link href="/login" className="text-kas-400 hover:text-kas-300">
            sign in
          </Link>
          . Stores opened with email add a payout address before they accept live payments.
        </p>
      </section>

      <GuidedStoreSetupDocsNote platform="pay" className="mt-12" />

      <section id="buyer-tax-receipts" aria-labelledby="buyer-tax-receipts-heading" className="mt-12 min-w-0 scroll-mt-24" data-docs-buyer-tax-receipts="">
        <h2 id="buyer-tax-receipts-heading" className="text-xl font-semibold text-zinc-50">
          Buyer tax receipts and the unified order view
        </h2>
        <p className="mt-2 text-sm text-zinc-400">
          When a payment settles, the paid confirmation screen shows a unified order audit and tax receipt. The buyer does not need to sign up to use it.
        </p>
        <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
          <li>
            <span className="text-zinc-200">Download Tax CSV.</span> One click downloads a 25 column tax CSV with the order ids, line items, USD totals, the locked KAS rate, and the transaction hashes.
          </li>
          <li>
            <span className="text-zinc-200">Print or Save PDF.</span> Prints a clean 1 page receipt, so saving as PDF gives an accountant ready copy.
          </li>
          <li>
            <span className="text-zinc-200">Permanent receipt link.</span> Every settled order has a receipt page at{" "}
            <code className="break-all font-mono text-zinc-300">/pay/receipt/&lt;session_id&gt;</code> that the buyer can bookmark or print later. Add{" "}
            <code className="font-mono text-zinc-300">?print=1</code> to open the print dialog automatically.
          </li>
          <li>
            <span className="text-zinc-200">Unified order view for merchants.</span> The merchant dashboard shows the same order details under Orders &amp; Receipts, with the Kaspa input transaction, the stablecoin payout transaction, and one click Tax CSV and Print or Save PDF buttons for every settled order.
          </li>
          <li>
            <span className="text-zinc-200">BIP 340 verification.</span> Receipts carry a BIP 340 signature. Anyone can check it against the public keys at{" "}
            <code className="break-all font-mono text-zinc-300">{(IS_TESTNET ? TESTNET_GATEWAY_URL : MAINNET_GATEWAY_URL)}/.well-known/kasgate-keys.json</code>.
          </li>
        </ul>
      </section>

      <section id="seller-faq" aria-labelledby="seller-faq-heading" className="mt-12 min-w-0 scroll-mt-24" data-docs-seller-faq="">
        <h2 id="seller-faq-heading" className="text-xl font-semibold text-zinc-50">
          Seller FAQ for stores new to crypto
        </h2>
        <p className="mt-2 text-sm text-zinc-400">
          Plain answers for store owners who have never used crypto before.
        </p>
        <dl className="mt-4 grid min-w-0 gap-3">
          <div className="card min-w-0 p-4">
            <dt className="text-sm font-medium text-zinc-100">What is KAS?</dt>
            <dd className="mt-1 text-sm text-zinc-400">
              KAS is the digital currency of Kaspa, a fast public network. Payments confirm within seconds and network fees are a tiny fraction of a cent. Buyers pay in KAS, and you can keep KAS or settle automatically into USDC or USDT on supported chains.
            </dd>
          </div>
          <div className="card min-w-0 p-4">
            <dt className="text-sm font-medium text-zinc-100">Do I need a crypto wallet to start?</dt>
            <dd className="mt-1 text-sm text-zinc-400">
              No. Open a store with a 6 digit email code and add a passkey for one tap sign in later. Kaspa wallet sign in also works. You only add a payout address before accepting live payments. See{" "}
              <a href="#walletless-onboarding" className="text-kas-400 hover:text-kas-300">
                opening a store without a crypto wallet
              </a>
              .
            </dd>
          </div>
          <div className="card min-w-0 p-4">
            <dt className="text-sm font-medium text-zinc-100">When do I get paid?</dt>
            <dd className="mt-1 text-sm text-zinc-400">
              As soon as the buyer&apos;s payment confirms on Kaspa. For Direct KAS that typically takes about a second, and the payment goes straight to your payout address with zero custody. KasGate never holds your funds. For USDC or USDT settlement, automatic conversion sends the funds straight to your chosen payout address.
            </dd>
          </div>
          <div className="card min-w-0 p-4">
            <dt className="text-sm font-medium text-zinc-100">How do I cash out?</dt>
            <dd className="mt-1 text-sm text-zinc-400">
              You can{" "}
              <a href={CASH_OUT_KAS_PATH} target="_blank" rel="noopener noreferrer" className="text-kas-400 hover:text-kas-300">
                cash out KAS to your bank or card
                <span className="sr-only"> (opens in a new tab)</span>
              </a>
              . Buyers who want KAS can{" "}
              <a href={BUY_KAS_WITH_CARD_PATH} target="_blank" rel="noopener noreferrer" className="text-kas-400 hover:text-kas-300">
                buy KAS by card
                <span className="sr-only"> (opens in a new tab)</span>
              </a>
              . Both links (<code className="font-mono text-zinc-300">/go/sell-kas</code> and <code className="font-mono text-zinc-300">/go/buy-kas</code>) open a non custodial third party partner in a new tab, and KasGate never holds the funds.
            </dd>
          </div>
        </dl>
      </section>

      <section id="merchants-showcase" aria-labelledby="merchants-showcase-heading" className="mt-12 min-w-0 scroll-mt-24" data-docs-merchants-showcase="">
        <h2 id="merchants-showcase-heading" className="text-xl font-semibold text-zinc-50">
          Merchants Accepting KasGate showcase
        </h2>
        <p className="mt-2 text-sm text-zinc-400">
          The{" "}
          <Link href="/merchants" className="text-kas-400 hover:text-kas-300">
            Merchants Accepting KasGate
          </Link>{" "}
          page is a public showcase of stores that accept KasGate payments. Listing is free and opt in: nothing appears unless you choose to list your store. It is separate
          from the{" "}
          <Link href="/directory" className="text-kas-400 hover:text-kas-300">
            API Directory
          </Link>
          , which lists pay per call APIs.
        </p>
        <ul className="mt-3 list-disc space-y-1 pl-5 text-sm text-zinc-400">
          <li>
            To list your store, open the{" "}
            <Link href="/dashboard?tab=showcase" className="text-kas-400 hover:text-kas-300">
              showcase tab in your dashboard
            </Link>
            , turn on the opt in switch, and fill in your business name, channel type, https:// website URL, category and a short description of up to 240 characters. City,
            country, an https:// logo URL and a Pay Link slug are optional.
          </li>
          <li>You need a verified email and an active KasGate Pay link or a connected store. The checklist in the dashboard shows what is missing.</li>
          <li>Every submission is reviewed before it goes live. Saving edits to an approved listing sends it for a quick new review. You can opt out at any time.</li>
          <li>
            Channel types: Online Store, Shopify, WooCommerce, Brick &amp; Mortar and Website. Categories: Retail &amp; Goods, Food &amp; Drink, Digital Goods, Services,
            Hospitality &amp; Travel, Gaming &amp; Media and Other.
          </li>
          <li>
            Developers can read the public list with{" "}
            <code className="break-all font-mono text-zinc-300">GET /v1/merchants?category=&amp;channel_type=&amp;q=&amp;limit=50&amp;offset=0</code> on the gateway (
            {(IS_TESTNET ? TESTNET_GATEWAY_URL : MAINNET_GATEWAY_URL)}). It returns approved merchants with the total and category and channel type counts.
          </li>
        </ul>
      </section>

      <h2 className="mt-10 text-xl font-semibold text-zinc-50">Step 1: add the script</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        Paste this before <code className="font-mono text-zinc-300">{"</body>"}</code>. The script is served from{" "}
        <code className="break-all font-mono text-zinc-300">{KASGATE_PAY_SCRIPT_URL}</code>, has no dependencies, and renders its UI in an isolated Shadow DOM so your CSS and its CSS never clash.
      </p>
      <CodeBlock code={networkSample(SNIPPET)} title="html" />
      <ul className="mt-3 list-disc space-y-1 pl-5 text-sm text-zinc-400">
        <li>
          <code className="font-mono text-zinc-300">data-merchant</code>: the name buyers see on the checkout sheet.
        </li>
        <li>
          <code className="font-mono text-zinc-300">data-settlement</code>: one of the rail ids in the table below.
        </li>
        <li>
          <code className="font-mono text-zinc-300">data-address</code>: your payout address on that rail (checked for format before any checkout opens).
        </li>
        <li>
          {IS_TESTNET ? (<><code className="font-mono text-zinc-300">data-mode=&quot;testnet&quot;</code>: required; KasGate Pay runs on testnet-10 only.</>) : (<><code className="font-mono text-zinc-300">data-mode=&quot;mainnet&quot;</code>: KasGate Pay runs on Kaspa mainnet with live payments only.</>)}
        </li>
        <li>
          Optional: <code className="font-mono text-zinc-300">data-merchant-id</code> (your stable id; defaults to a slug of the name),{" "}
          {IS_TESTNET ? (<><code className="font-mono text-zinc-300">data-demo=&quot;true&quot;</code> (sandbox sessions with the Simulate TN10 Payment button, plus a clearly labelled local simulation if the backend is unreachable; never use it on a live store),{" "}</>) : null}and{" "}
          <code className="font-mono text-zinc-300">data-api-base</code> (defaults to the script&apos;s origin).
        </li>
        <li>
          Optional stablecoin checkout: <code className="font-mono text-zinc-300">data-stablecoin-endpoint</code> (your server&apos;s proxy for the stablecoin routes),{" "}
          <code className="font-mono text-zinc-300">data-usdc-base-address</code> (see{" "}
          <a href="#stablecoin-endpoint" className="text-kas-400 hover:text-kas-300">
            stablecoin rails on your own site
          </a>
          ).
        </li>
        <li>
          Optional order matching: <code className="font-mono text-zinc-300">data-order-id</code>, <code className="font-mono text-zinc-300">data-invoice-id</code>,{" "}
          <code className="font-mono text-zinc-300">data-sku</code> and <code className="font-mono text-zinc-300">data-items</code> (see{" "}
          <a href="#orders" className="text-kas-400 hover:text-kas-300">
            orders and line items
          </a>
          ).
        </li>
      </ul>

      <h2 id="stablecoin-endpoint" className="mt-10 text-xl font-semibold text-zinc-50">
        Stablecoin rails on your own site: <code className="font-mono text-base">data-stablecoin-endpoint</code>
      </h2>
      <p className="mt-2 text-sm text-zinc-400">
        The gateway&apos;s USDC on Base route is merchant authenticated, so a browser on your site cannot call them directly. Add{" "}
        <code className="font-mono text-zinc-300">data-stablecoin-endpoint</code> pointing at a small proxy on your own server (it holds your API key), plus{" "}
        <code className="font-mono text-zinc-300">data-usdc-base-address</code> for the payout address.
        The checkout is non custodial: the on chain KasGate fee on stablecoin rails is 0% at every order size, so the buyer sends one single output {IS_TESTNET ? "testnet-10" : "Kaspa mainnet"} transaction to the instant swap partner&apos;s deposit address, and you receive exactly the invoice amount.
      </p>
      <ul className="mt-3 list-disc space-y-1 pl-5 text-sm text-zinc-400">
        <li>
          <span className="text-zinc-200">Without the attribute</span> on a cross origin site, the USDC and USDT options are disabled with the message{" "}
          <q>This merchant hasn&apos;t connected stablecoin settlement. Pay with Direct KAS.</q> and no request is sent. Direct KAS keeps working.
        </li>
        <li>
          On the KasGate site itself (same origin) the default <code className="font-mono text-zinc-300">/api/pay/stablecoin</code> proxy uses your signed in merchant session. {IS_TESTNET ? (<>With{" "}
          <code className="font-mono text-zinc-300">data-demo=&quot;true&quot;</code> the checkout runs a clearly labelled local sandbox simulation and calls nothing.</>) : "Without it, Direct KAS still works."}
        </li>
      </ul>
      <CodeBlock code={networkSample(STABLECOIN_ENDPOINT_MARKUP)} title="html" />
      <CodeBlock code={networkSample(STABLECOIN_ENDPOINT_CONTRACT)} title="request / response contract" />

      <h2 className="mt-10 text-xl font-semibold text-zinc-50">Step 2: mark your prices</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        auto.js looks for <code className="font-mono text-zinc-300">[data-kasgate-price]</code>, <code className="font-mono text-zinc-300">[itemprop=&quot;price&quot;]</code>,{" "}
        and <code className="font-mono text-zinc-300">.kasgate-price</code> only (generic hooks like <code className="font-mono text-zinc-300">.price</code> are not scanned). Prices are read
        in USD; negative, zero, NaN, malformed or over-$10,000 values are ignored. Visible price text must be a single standalone USD amount such as{" "}
        <code className="font-mono text-zinc-300">$1,299.00</code>: other currencies, ranges and prefixes like &quot;From $&quot; get no button. If an element has a price attribute and
        visible price text, the two must match to the cent. The price is reread when the buyer taps the button, so a changed or broken price never opens a stale checkout. Name the item with{" "}
        <code className="font-mono text-zinc-300">data-kasgate-item</code> or schema.org <code className="font-mono text-zinc-300">itemprop=&quot;name&quot;</code>. Add{" "}
        <code className="font-mono text-zinc-300">data-kasgate-ignore</code> to skip an element.
      </p>
      <CodeBlock code={networkSample(PRICE_MARKUP)} title="html" />

      <h2 className="mt-10 text-xl font-semibold text-zinc-50">Step 3: get paid</h2>
      <p className="mt-2 text-sm text-zinc-400">
        A <span className="text-zinc-200">Pay with KasGate Pay</span> button appears next to each price. The checkout sheet shows the USD price, a live {IS_TESTNET ? "testnet " : ""}KAS quote, your settlement rail, and a {IS_TESTNET ? "TN10 " : "Kaspa "}deposit address. Progress is shown live:
      </p>
      <ol className="mt-3 grid gap-2 sm:grid-cols-2">
        {PAY_STEPS.map((s, i) => (
          <li key={s.key} className="card flex items-center gap-3 p-3 text-sm text-zinc-300">
            <span className="flex h-6 w-6 flex-none items-center justify-center rounded-full border border-kas-700 font-mono text-xs text-kas-300">{i + 1}</span>
            {s.label}
          </li>
        ))}
      </ol>

      <h2 id="orders" className="mt-12 scroll-mt-20 text-xl font-semibold text-zinc-50">Orders, invoices and line items</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        Put <code className="font-mono text-zinc-300">data-order-id</code> and <code className="font-mono text-zinc-300">data-invoice-id</code> on the script tag for the whole page, or on a
        product element (or its <code className="font-mono text-zinc-300">data-kasgate-item</code> container) to override them. Ids are 1 to 128 characters of{" "}
        <code className="font-mono text-zinc-300">A-Z a-z 0-9 _ . : # / -</code>. <code className="font-mono text-zinc-300">data-sku</code> tags a single product;{" "}
        <code className="font-mono text-zinc-300">data-items</code> is a JSON array of up to 50 <code className="font-mono text-zinc-300">{"{name, sku?, quantity, unit_usd}"}</code> lines
        (whole quantities from 1 to 10,000, USD unit prices with at most two decimals). Checkout fails closed: malformed metadata, or line items that do not add up to the displayed price to the
        cent, open no checkout. The values are sent to <code className="font-mono text-zinc-300">POST /v1/pay/sessions</code> as <code className="font-mono text-zinc-300">order_id</code>,{" "}
        <code className="font-mono text-zinc-300">invoice_id</code>, <code className="font-mono text-zinc-300">sku</code> and <code className="font-mono text-zinc-300">line_items</code>, and a
        session that echoes a different order or invoice id is refused.
      </p>
      <CodeBlock code={networkSample(ORDER_MARKUP)} title="html" />

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">Locked in pricing and the 15 minute rate lock</h2>
      <p className="mt-2 text-sm text-zinc-400">
        Every quote locks the KAS/USD rate for 15 minutes (<code className="font-mono text-zinc-300">rate_lock_seconds: 900</code>, from{" "}
        <code className="font-mono text-zinc-300">rate_locked_at</code> to <code className="font-mono text-zinc-300">rate_expires_at</code>). The checkout shows the locked USD price next to the KAS
        quote (for stablecoin rails, the 1:1 USDC or USDT amount you receive) and a live <code className="font-mono text-zinc-300">MM:SS</code> countdown that ticks every second. At{" "}
        <code className="font-mono text-zinc-300">00:00</code> the quote can no longer be paid: the sheet shows <span className="text-zinc-200">Rate lock expired, refresh quote</span> and a
        one click <span className="text-zinc-200">Refresh quote</span> button that creates a new quote at the current rate.
      </p>

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">Itemized cryptographic receipts</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        When a checkout settles, the sheet renders an itemized receipt with Copy JSON and Download JSON buttons: <code className="font-mono text-zinc-300">receipt_id</code>, order and invoice ids,
        line items, gross USD, the KAS amount and spot rate, the platform fee (0% under 26.67 KAS, 0.75% from 26.67 KAS{IS_TESTNET ? "; 0% during the testnet-10 launch" : ""}), net settlement, the L1 <code className="font-mono text-zinc-300">kas_tx_id</code>,
        the settlement hash{IS_TESTNET ? (<> (with a <code className="font-mono text-zinc-300">tn10_sandbox</code> badge for simulated settlements)</>) : null} and the signature proof from the gateway signed
        kasgate-receipt-v1. The same object is dispatched as <code className="font-mono text-zinc-300">kasgate-pay:itemized-receipt</code>. As with every receipt, verify it on your server
        before fulfilling.
      </p>
      <CodeBlock code={networkSample(ITEMIZED_SAMPLE)} title="json" />

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">Reconciliation states</h2>
      <p className="mt-2 text-sm text-zinc-400">
        Each order moves along one track, reported as <code className="font-mono text-zinc-300">reconciliation_status</code> on sessions and orders and shown as a progress pill in the dashboard:
      </p>
      <ol className="mt-3 grid gap-2 sm:grid-cols-2">
        {RECONCILIATION_STATUSES.map((s, i) => (
          <li key={s} className="card flex min-w-0 items-start gap-3 p-3 text-sm text-zinc-300">
            <span className="flex h-6 w-6 flex-none items-center justify-center rounded-full border border-kas-700 font-mono text-xs text-kas-300">{i + 1}</span>
            <span className="min-w-0">
              <code className="font-mono text-zinc-100">{s}</code>
              <span className="block text-xs text-zinc-500">{RECONCILIATION_HELP[s]}</span>
            </span>
          </li>
        ))}
      </ol>

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">Pay webhook events</h2>
      <p className="mt-2 text-sm text-zinc-400">
        Subscribe to KasGate Pay events from the dashboard&apos;s webhooks panel. Deliveries are signed like every KasGate webhook; payloads carry the{" "}
        <code className="font-mono text-zinc-300">session_id</code>, <code className="font-mono text-zinc-300">order_id</code>, <code className="font-mono text-zinc-300">invoice_id</code> and{" "}
        <code className="font-mono text-zinc-300">reconciliation_status</code> so you can match them to your orders.
      </p>
      <ul className="mt-3 space-y-2 text-sm text-zinc-400">
        {PAY_WEBHOOK_EVENTS.map((e) => (
          <li key={e.type} className="flex min-w-0 flex-wrap gap-x-3 gap-y-1">
            <code className="font-mono text-zinc-200">{e.type}</code>
            <span className="min-w-0">{IS_TESTNET ? e.description : networkSample(e.description).replace(" (verified on L1, or simulated on the TN10 sandbox)", " (verified on L1)").replace(" in the TN10 sandbox", "")}</span>
          </li>
        ))}
      </ul>

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">Non custodial refunds</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        Refunds never pass through KasGate. From the dashboard&apos;s <span className="text-zinc-200">KasGate Pay operations</span> panel, choose Refund on a settled order, pick KAS, USDC or USDT,
        a full or partial amount and the customer&apos;s address (prefilled from the captured payer address). KasGate returns a prefilled wallet payout URI with a QR code and a memo; you send
        the refund from your own wallet. Only KAS refunds are confirmed by logging the 64 hex Kaspa tx hash, which the gateway verifies on {IS_TESTNET ? "Kaspa Testnet 10" : "Kaspa mainnet"} L1 and links a refund receipt to the original sale.{" "}{IS_TESTNET ? "" : "On Mainnet, USDC or USDT refund tx hashes cannot be confirmed, and the gateway refuses them."} {IS_TESTNET ? (<>TN10 stablecoin refunds and demo-order refunds can only be simulated (<code className="font-mono text-zinc-300">sandbox_simulate: true</code>). </>) : null}Refund ids are <code className="font-mono text-zinc-300">rfd_</code> followed by 32 hex characters.
      </p>
      <CodeBlock code={networkSample(REFUND_SAMPLE)} title="bash" />

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">Accounting and tax exports</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        Filter orders by status, order id and time range, and export them in one click as CSV or JSON from the dashboard (<code className="font-mono text-zinc-300">Export CSV</code> /{" "}
        <code className="font-mono text-zinc-300">Export JSON</code>), or straight from the gateway. <code className="font-mono text-zinc-300">from_ts</code> and{" "}
        <code className="font-mono text-zinc-300">to_ts</code> are ISO-8601 timestamps (UTC).
      </p>
      <p className="mb-3 mt-2 text-sm text-zinc-400">The dashboard order export filters orders by the time they were created, using the selected UTC dates with both the first and last day included. The gateway accepts <code className="font-mono text-zinc-300">from</code> and <code className="font-mono text-zinc-300">to</code>, or <code className="font-mono text-zinc-300">from_ts</code> and <code className="font-mono text-zinc-300">to_ts</code>, for this date filter.</p>
      <p className="mb-3 mt-2 text-sm text-zinc-400">Each export contains at most 10,000 orders, oldest first. If more orders match, narrow the date range to export the remaining orders.</p>
      <p className="mb-3 mt-2 text-sm text-zinc-400">In the Orders and Bookkeeping CSV exports, <code className="font-mono text-zinc-300">fiat_amount</code> and <code className="font-mono text-zinc-300">fiat_currency</code> are the price in the currency the merchant set, for example 5.00 and EUR. Orders without a stored price currency show the USD amount and USD. <code className="font-mono text-zinc-300">gross_fiat_usd</code> is the order value in USD. All three are empty on refund rows.</p>
      <p className="mb-3 mt-2 text-sm text-zinc-400">In CSV exports, each completed refund has its own row with <code className="font-mono text-zinc-300">refund_asset</code> and <code className="font-mono text-zinc-300">refund_asset_amount</code>. <code className="font-mono text-zinc-300">refund_asset</code> is KAS, USDC or USDT. <code className="font-mono text-zinc-300">refund_asset_amount</code> is the exact refunded amount at the asset&apos;s own decimals: 8 for KAS and 6 for USDC and USDT.</p>
      <p className="mb-3 mt-2 text-sm text-zinc-400">The Orders, Bookkeeping and Period &amp; tax CSV exports include <code className="font-mono text-zinc-300">refund_kas_usd_rate</code> (the KAS/USD rate stored when the refund completed) and <code className="font-mono text-zinc-300">refund_usd_value</code> (the USD value of that refund), followed by three filing currency columns at the end: <code className="font-mono text-zinc-300">filing_currency</code>, <code className="font-mono text-zinc-300">kas_filing_rate_at_sale</code>, and <code className="font-mono text-zinc-300">kas_filing_rate_at_refund</code>. Sale rows fill <code className="font-mono text-zinc-300">kas_filing_rate_at_sale</code> and refund rows fill <code className="font-mono text-zinc-300">kas_filing_rate_at_refund</code>.</p>
      <p className="mb-3 mt-2 text-sm text-zinc-400">Merchants can price payment links, POS charges, and checkout buttons in USD, EUR, GBP, CAD, AUD, JPY, CHF, NZD, SGD, HKD, SEK, NOK, DKK, or RON, with the 900 second exchange rate lock unchanged (JPY amounts must be whole numbers). Stablecoin payouts stay pegged to USD, even when you price in another currency.</p>
      <p className="mb-3 mt-2 text-sm text-zinc-400">Sale rows use the KAS/USD rate locked at checkout. Refund rows use the KAS/USD rate on the day the refund completed. Sale rows leave these two refund columns blank, as do older refunds that have no stored rate.</p>

      <CodeBlock code={networkSample(EXPORT_SAMPLE)} title="bash" />

      <h2 id="settlement-rails" className="mt-12 scroll-mt-24 text-xl font-semibold text-zinc-50">Settlement rails</h2>
      <p className="mt-2 text-sm text-zinc-400" data-rails-summary="">
        Direct KAS, USDC on Base, USDT on Base, USDT on BNB, and USDT on Solana are live. Stablecoin rails pay out 1:1 in USD value. Direct KAS is opt in and skips the payout leg. Coming soon rails
        cannot be selected for new checkouts yet: a session that asks for one is refused.
      </p>
      <div className="mt-4 hidden overflow-x-auto rounded-lg border border-zinc-800 sm:block">
        <table className="w-full min-w-[34rem] text-left text-sm">
          <thead className="bg-zinc-900/70 text-xs uppercase tracking-wide text-zinc-500">
            <tr>
              <th className="px-3 py-2 font-medium">data-settlement</th>
              <th className="px-3 py-2 font-medium">Payout</th>
              <th className="px-3 py-2 font-medium">Address format</th>
              <th className="px-3 py-2 font-medium">Status</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-zinc-800">
            {RAIL_PICKER_RAILS.map((r) => (
              <tr key={r.id} data-rail-row={r.id} data-rail-status={isComingSoonRail(r.id) ? "coming_soon" : "live"}>
                <td className="px-3 py-2 font-mono text-xs text-zinc-200">{r.id}</td>
                <td className="px-3 py-2 text-zinc-300">
                  {r.badge}
                  {r.direct ? <span className="ml-2 text-xs text-zinc-500">(opt in)</span> : null}
                </td>
                <td className="px-3 py-2 text-zinc-400">{r.formatHint}</td>
                <td className="px-3 py-2">
                  {isComingSoonRail(r.id) ? (
                    <span className="whitespace-nowrap rounded-full border border-amber-700/70 bg-amber-950/50 px-2 py-0.5 text-xs font-semibold text-amber-200">Coming soon</span>
                  ) : (
                    <span className="whitespace-nowrap rounded-full border border-emerald-700/70 bg-emerald-950/50 px-2 py-0.5 text-xs font-semibold text-emerald-200">Live</span>
                  )}
                </td>
              </tr>
            ))}
            <tr data-rail-row={KUSDT_TILE.id} data-rail-status={KUSDT_ROW_STATUS}>
              <td className="px-3 py-2 font-mono text-xs text-zinc-400">{KUSDT_TILE.id}</td>
              <td className="px-3 py-2 text-zinc-400">
                {KUSDT_TILE.title}
                <span className="block text-xs text-zinc-500">{KUSDT_TILE.sub}</span>
              </td>
              <td className="px-3 py-2 text-zinc-500">{KUSDT_TILE.enabled ? "kaspatest: address with a valid checksum" : "Not yet selectable"}</td>
              <td className="px-3 py-2">
                <span className="whitespace-nowrap rounded-full border border-amber-700/70 bg-amber-950/50 px-2 py-0.5 text-xs font-semibold text-amber-200">{KUSDT_TILE.status}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <ul className="mt-4 space-y-2 sm:hidden" data-rail-cards="">
        {RAIL_PICKER_RAILS.map((r) => (
          <li key={r.id} className="rounded-lg border border-zinc-800 p-3 text-sm" data-rail-row={r.id} data-rail-status={isComingSoonRail(r.id) ? "coming_soon" : "live"}>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-mono text-xs text-zinc-200">{r.id}</span>
              {isComingSoonRail(r.id) ? (
                <span className="whitespace-nowrap rounded-full border border-amber-700/70 bg-amber-950/50 px-2 py-0.5 text-xs font-semibold text-amber-200">Coming soon</span>
              ) : (
                <span className="whitespace-nowrap rounded-full border border-emerald-700/70 bg-emerald-950/50 px-2 py-0.5 text-xs font-semibold text-emerald-200">Live</span>
              )}
            </div>
            <p className="mt-1 text-zinc-300">
              {r.badge}
              {r.direct ? <span className="ml-2 text-xs text-zinc-500">(opt in)</span> : null}
            </p>
            <p className="mt-0.5 text-xs text-zinc-500">{r.formatHint}</p>
          </li>
        ))}
        <li className="rounded-lg border border-dashed border-zinc-800 p-3 text-sm text-zinc-400" data-rail-row={KUSDT_TILE.id} data-rail-status={KUSDT_ROW_STATUS}>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-mono text-xs text-zinc-400">{KUSDT_TILE.id}</span>
            <span className="whitespace-nowrap rounded-full border border-amber-700/70 bg-amber-950/50 px-2 py-0.5 text-xs font-semibold text-amber-200">{KUSDT_TILE.status}</span>
          </div>
          <p className="mt-1">{KUSDT_TILE.title}</p>
          <p className="mt-0.5 text-xs text-zinc-500">{KUSDT_TILE.sub}</p>
        </li>
      </ul>


      <h2 id="kusdt-testnet" className="mt-12 scroll-mt-24 text-xl font-semibold text-zinc-50">Direct kUSDT on Kaspa Testnet 10</h2>
      <div className="mt-3 space-y-3 text-sm text-zinc-400" data-kusdt-docs={KUSDT_TILE.enabled ? "experimental" : "coming_soon"}>
        {KUSDT_TILE.enabled ? (
          <>
            <p>
              <span className="rounded-full border border-amber-700/70 bg-amber-950/50 px-2 py-0.5 text-xs font-semibold text-amber-200">Testnet 10 experimental</span>{" "}
              On Kaspa Testnet 10, the <code className="font-mono text-zinc-300">kusdt:kaspa</code> rail settles directly in kUSDT on Kaspa L1 through a KCC-20 covenant. Amounts use 6 decimals, and there is
              no cross chain swap. Create a checkout with <code className="font-mono text-zinc-300">settlement_asset: &quot;KUSDT&quot;</code>,{" "}
              <code className="font-mono text-zinc-300">settlement_chain: &quot;kaspa&quot;</code> and your own <code className="font-mono text-zinc-300">kaspatest:</code> address, or embed auto.js with{" "}
              <code className="font-mono text-zinc-300">data-settlement=&quot;kusdt:kaspa&quot;</code>.
            </p>
            <p>
              The checkout shows the merchant <code className="font-mono text-zinc-300">kaspatest:</code> address, the exact 6 decimal kUSDT amount and the pinned Testnet 10 covenant id{" "}
              <code className="break-all font-mono text-zinc-300">{KUSDT_TN10_COVENANT_ID}</code>, each with a copy button. There is no QR code for kUSDT payments, because no kUSDT payment URI exists, and a
              plain KAS QR code is never shown for a kUSDT order.
            </p>
            <p>
              When kUSDT Wallet is installed, the checkout offers <span className="text-zinc-200">Pay with kUSDT Wallet</span>. It asks the wallet for{" "}
              <code className="font-mono text-zinc-300">kusdt_send</code> with the merchant address and the amount in base units, then submits the returned transaction ID to{" "}
              <code className="font-mono text-zinc-300">POST /v1/pay/sessions/{"{session_id}"}/confirm</code>. Wallets without kUSDT send support can send the exact amount themselves, and the buyer pastes
              the Testnet 10 transaction ID into the confirmation form.
            </p>
            <p>This rail is experimental and available on Testnet 10 only. Mainnet checkouts do not offer kUSDT.</p>
          </>
        ) : (
          <p>
            Direct kUSDT settlement on Kaspa L1 through a KCC-20 covenant is experimental on Kaspa Testnet 10 only. On Mainnet the <code className="font-mono text-zinc-300">kusdt:kaspa</code> rail cannot be
            selected or submitted, and stays gated until an independent audit and liquidity.
          </p>
        )}
      </div>

      <h2 id="supported-wallets" className="mt-12 text-xl font-semibold text-zinc-50">
        Supported wallets
      </h2>
      <p className="mt-2 text-sm text-zinc-400">
        KasGate Pay works across browser wallets, web wallets, mobile wallets, hardware wallets, and headless autonomous
        agents. Every browser adapter verifies the connected Kaspa network before signing or broadcasting, and every
        local QR code is rendered directly in the browser with zero external QR services.
      </p>
      <div className="mt-4 grid gap-3 sm:grid-cols-2">
        <div className="min-w-0 rounded-xl border border-zinc-800 bg-zinc-950/60 p-4">
          <h3 className="text-sm font-semibold text-zinc-100">Browser and web wallets</h3>
          <p className="mt-1 text-xs leading-relaxed text-zinc-400">
            Connect directly with <strong className="text-zinc-200">KasWare</strong>,{" "}
            <strong className="text-zinc-200">Kastle</strong>, or <strong className="text-zinc-200">KaspaCom</strong>{" "}
            through the unified wallet selector. KasGate checks that the wallet matches the active network before any
            signature or transfer prompt.
          </p>
        </div>
        <div className="min-w-0 rounded-xl border border-zinc-800 bg-zinc-950/60 p-4">
          <h3 className="text-sm font-semibold text-zinc-100">Mobile and hardware wallets via universal QR</h3>
          <p className="mt-1 text-xs leading-relaxed text-zinc-400">
            Hosted checkouts open with a fiat first sheet showing the USD total, merchant name, countdown timer, and
            exact KAS amount underneath, with technical sompi and quote details tucked inside{" "}
            <strong className="text-zinc-200">Payment details</strong>. Direct KAS payments and 0% on chain fee orders
            provide an amount carrying <strong className="text-zinc-200">Open in Kaspa wallet</strong> button, a local{" "}
            <code className="font-mono text-zinc-300">kaspa:</code> QR code, and a plain address QR fallback for{" "}
            <strong className="text-zinc-200">Kaspium</strong>, <strong className="text-zinc-200">Tangem</strong>,{" "}
            <strong className="text-zinc-200">Ledger</strong> (KasVault),{" "}
            <strong className="text-zinc-200">OneKey</strong>, and <strong className="text-zinc-200">Kaspa NG</strong>.
            When a protocol fee applies on an atomic two output stablecoin settlement, single output QR codes stay
            disabled and both outputs appear up front with a transaction ID fallback. When card purchase is enabled, an
            optional <strong className="text-zinc-200">Don&apos;t have KAS yet?</strong> guide opens a non custodial
            fiat on ramp partner in a new tab while keeping the active invoice tab open.
          </p>
        </div>
      </div>
      <p className="mt-3 text-xs text-zinc-400">
        Autonomous agents built on AI can sign payments headlessly through the Python and JavaScript SDKs or the{" "}
        <Link href="/docs/mcp" className="text-kas-400 hover:underline">
          KasGate MCP server
        </Link>
        .
      </p>

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">How the money moves (non custodial)</h2>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          <span className="text-zinc-200">Buyer pays KAS on L1.</span> Each checkout is an immutable server side quote that expires after 15 minutes. For Direct KAS, the buyer sends KAS straight to your own {IS_TESTNET ? "kaspatest:" : "kaspa:"} address, with the small KasGate protocol fee on orders from 26.67 KAS. For stablecoin rails (USDC on Base, USDT on Base, USDT on BNB, and USDT on Solana), the buyer sends KAS straight to the instant swap partner&apos;s one time {IS_TESTNET ? "kaspatest:" : "kaspa:"} deposit address for that locked quote. KasGate never receives the deposit.
        </li>
        <li>
          <span className="text-zinc-200">KasGate verifies on L1.</span> KasGate checks that the transaction was accepted on {IS_TESTNET ? "Kaspa Testnet 10" : "Kaspa mainnet"}, that it pays the deposit address shown for that checkout, and that it covers the quoted sompi. Each txid can settle only one checkout.
        </li>
        <li>
          <span className="text-zinc-200">Payout.</span> For Direct KAS the buyer&apos;s transaction is the payout. For stablecoin rails the instant swap partner delivers the locked USDC or USDT straight to your destination address on your chosen chain{IS_TESTNET ? " (on this testnet sandbox that payout is simulated and nothing is sent on any stablecoin chain)" : ""}. KasGate never takes a deposit or holds merchant or buyer funds.
        </li>
        <li>
          <span className="text-zinc-200">Receipt issued.</span> The gateway signs a kasgate-receipt-v1 that commits to the quote (amount, rail, addresses), the payout record and the L1 txid.
        </li>
      </ul>
      <p className="mt-3 text-sm text-zinc-500">KasGate Pay never asks for a private key, Direct KAS settles straight to your own address, and stablecoin payouts arrive straight from the instant swap partner.{IS_TESTNET ? " On this testnet sandbox, no real assets are moved." : ""}</p>

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">window.KasGatePay API</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        The script exposes <code className="font-mono text-zinc-300">window.KasGatePay = {"{ openCheckout(opts), scan(), version }"}</code> and dispatches a{" "}
        <code className="font-mono text-zinc-300">kasgate-pay:receipt</code> event on <code className="font-mono text-zinc-300">window</code> with{" "}
        <code className="font-mono text-zinc-300">{"detail: { session_id, receipt }"}</code> when the gateway issues a receipt. The browser does not verify the signature: pass{" "}
        <code className="font-mono text-zinc-300">session_id</code> to your server and verify there. If the backend is unreachable, checkout shows &quot;Checkout unavailable, try again&quot;
        with a Retry button{IS_TESTNET ? (<>; only with <code className="font-mono text-zinc-300">data-demo=&quot;true&quot;</code> does it run a local simulation, whose unsigned receipt arrives on a
        separate <code className="font-mono text-zinc-300">kasgate-pay:demo-receipt</code> event.</>) : "."}
      </p>
      <CodeBlock code={networkSample(API_SAMPLE)} title="javascript" />

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">Verify a kasgate-receipt-v1</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        A settled session carries its payout and a gateway signed <code className="font-mono text-zinc-300">kasgate-receipt-v1</code>. The receipt is also served at{" "}
        <code className="font-mono text-zinc-300">GET /v1/receipts/{"{txid}"}</code>.
      </p>
      <CodeBlock code={networkSample(SESSION_SAMPLE)} title="json" />
      <ol className="mt-4 list-decimal space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          Check <code className="font-mono text-zinc-300">scheme</code> is <code className="font-mono text-zinc-300">kasgate-receipt-v1</code> and the session&apos;s{" "}
          <code className="font-mono text-zinc-300">network</code> is <code className="font-mono text-zinc-300">{IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}</code>.
        </li>
        <li>
          Check <code className="font-mono text-zinc-300">key_id</code> is one of the gateway&apos;s published <code className="font-mono text-zinc-300">receipt_signing_pubkeys</code> (from{" "}
          <code className="font-mono text-zinc-300">/.well-known/x402</code>).
        </li>
        <li>
          Remove <code className="font-mono text-zinc-300">gateway_signature</code>, serialise the rest as RFC 8785 JCS, take the BIP-340 tagged hash with tag{" "}
          <code className="font-mono text-zinc-300">KasGate-Receipt-v1</code>, and verify the Schnorr signature against <code className="font-mono text-zinc-300">key_id</code>.
        </li>
        <li>
          Recompute <code className="font-mono text-zinc-300">request_sha256</code> (SHA-256 of the JCS quote) and <code className="font-mono text-zinc-300">response_sha256</code> (SHA-256 of the
          JCS payout), and match <code className="font-mono text-zinc-300">endpoint_slug</code> (<code className="font-mono text-zinc-300">pay/&lt;merchant_id&gt;</code>{IS_TESTNET ? (<>, or{" "}
          <code className="font-mono text-zinc-300">pay-sandbox/&lt;merchant_id&gt;</code> for simulations</>) : null}) and <code className="font-mono text-zinc-300">txid</code>.
        </li>
        <li>
          Match <code className="font-mono text-zinc-300">amount_usd</code>, the rail and <code className="font-mono text-zinc-300">settlement_address</code> against your order before fulfilling it.
        </li>
      </ol>
      <div className="mt-4">
        <CodeBlock code={networkSample(VERIFY_SAMPLE)} title="javascript" />
      </div>
      {IS_TESTNET ? (
      <p className="mt-3 text-sm text-zinc-500">
        Sandbox simulations (<code className="font-mono text-zinc-400">data-demo=&quot;true&quot;</code>, $0.50 to $250.00) settle with{" "}
        <code className="font-mono text-zinc-400">settlement_kind: &quot;sandbox_simulated&quot;</code> and a <code className="font-mono text-zinc-400">pay-sandbox/</code> receipt. If the payment
        backend is unreachable and <code className="font-mono text-zinc-400">data-demo=&quot;true&quot;</code> is set, auto.js shows a local demo whose receipt (on the{" "}
        <code className="font-mono text-zinc-400">kasgate-pay:demo-receipt</code> event, never <code className="font-mono text-zinc-400">kasgate-pay:receipt</code>) carries <code className="font-mono text-zinc-400">&quot;demo&quot;: true</code>,{" "}
        <code className="font-mono text-zinc-400">&quot;key_id&quot;: &quot;demo-unsigned&quot;</code> and a null signature. Never fulfil an order from a sandbox or unsigned receipt.
      </p>
      ) : null}
    </div>
  );
}

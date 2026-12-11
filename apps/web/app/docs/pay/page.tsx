import type { Metadata } from "next";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { buildEmbedSnippet, getRail, KASGATE_PAY_SCRIPT_URL, PAY_STEPS, SETTLEMENT_RAILS } from "@/lib/kasgate-pay";

export const metadata: Metadata = {
  title: "KasGate Pay: 60-second merchant guide",
  description:
    "Add KasGate Pay to any page with one script tag on Kaspa testnet-10: settlement rails, price attributes, the window.KasGatePay API and kasgate-receipt-v1 verification.",
};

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

const API_SAMPLE = `// Open a checkout yourself (for carts, custom buttons, SPAs)
window.KasGatePay.openCheckout({
  amount: "29.00",            // USD, max two decimals
  item: "T-shirt",
  merchant: "My Store",       // optional, defaults to data-merchant
  merchantId: "my-store",     // optional, defaults to data-merchant-id or a slug of the name
  settlement: "usdt:trc20",   // optional, defaults to data-settlement
  address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY",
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
  "network": "kaspa:testnet-10",
  "merchant_id": "My-Store",
  "amount_usd": "29.00",
  "quoted_sompi": 29000000000,
  "kas_usd_rate": "0.10000000",
  "settlement_asset": "USDT",
  "settlement_chain": "trc20",
  "settlement_address": "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY",
  "deposit_address": "kaspatest:...",
  "settlement_kind": "l1",
  "txid": "<64 lowercase hex: Kaspa testnet-10 payment txid>",
  "payout": {
    "router": "tn10-sandbox-bridge",
    "mode": "swap_bridge_1to1_usd",
    "payout_asset": "USDT",
    "payout_chain": "trc20",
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

export default function KasGatePayDocsPage() {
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
        <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet-10</span>
      </div>
      <p className="mt-4 text-zinc-400">
        KasGate Pay turns any web page into a KAS checkout with one script tag. Buyers pay in KAS on Kaspa L1; you choose how you are paid. Everything here runs on Kaspa testnet-10: test KAS has no
        value and no real funds move. Try it first in the{" "}
        <Link href="/pay" className="text-kas-400 hover:text-kas-300">
          live sandbox
        </Link>
        .
      </p>

      <h2 className="mt-10 text-xl font-semibold text-zinc-50">Step 1: add the script</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        Paste this before <code className="font-mono text-zinc-300">{"</body>"}</code>. The script is served from{" "}
        <code className="break-all font-mono text-zinc-300">{KASGATE_PAY_SCRIPT_URL}</code>, has no dependencies, and renders its UI in an isolated Shadow DOM so your CSS and its CSS never clash.
      </p>
      <CodeBlock code={SNIPPET} title="html" />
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
          <code className="font-mono text-zinc-300">data-mode=&quot;testnet&quot;</code>: required; KasGate Pay runs on testnet-10 only.
        </li>
        <li>
          Optional: <code className="font-mono text-zinc-300">data-merchant-id</code> (your stable id; defaults to a slug of the name),{" "}
          <code className="font-mono text-zinc-300">data-demo=&quot;true&quot;</code> (sandbox sessions with the Simulate TN10 Payment button, plus a clearly labelled local simulation if the backend is unreachable; never use it on a live store), and{" "}
          <code className="font-mono text-zinc-300">data-api-base</code> (defaults to the script&apos;s origin).
        </li>
      </ul>

      <h2 className="mt-10 text-xl font-semibold text-zinc-50">Step 2: mark your prices</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        auto.js looks for <code className="font-mono text-zinc-300">[data-kasgate-price]</code>, <code className="font-mono text-zinc-300">[itemprop=&quot;price&quot;]</code>,{" "}
        and <code className="font-mono text-zinc-300">.kasgate-price</code> only (generic hooks like <code className="font-mono text-zinc-300">.price</code> are not scanned). Prices are read
        in USD; negative, zero, NaN, malformed or over-$10,000 values are ignored. Visible price text must be a single standalone USD amount such as{" "}
        <code className="font-mono text-zinc-300">$1,299.00</code>: other currencies, ranges and prefixes like &quot;From $&quot; get no button. If an element has a price attribute and
        visible price text, the two must match to the cent. The price is re-read when the buyer taps the button, so a changed or broken price never opens a stale checkout. Name the item with{" "}
        <code className="font-mono text-zinc-300">data-kasgate-item</code> or schema.org <code className="font-mono text-zinc-300">itemprop=&quot;name&quot;</code>. Add{" "}
        <code className="font-mono text-zinc-300">data-kasgate-ignore</code> to skip an element.
      </p>
      <CodeBlock code={PRICE_MARKUP} title="html" />

      <h2 className="mt-10 text-xl font-semibold text-zinc-50">Step 3: get paid</h2>
      <p className="mt-2 text-sm text-zinc-400">
        A <span className="text-zinc-200">Pay with KasGate Pay</span> button appears next to each price. The checkout sheet shows the USD price, a live testnet KAS quote, your settlement rail, and a TN10 deposit address. Progress is shown live:
      </p>
      <ol className="mt-3 grid gap-2 sm:grid-cols-2">
        {PAY_STEPS.map((s, i) => (
          <li key={s.key} className="card flex items-center gap-3 p-3 text-sm text-zinc-300">
            <span className="flex h-6 w-6 flex-none items-center justify-center rounded-full border border-kas-700 font-mono text-xs text-kas-300">{i + 1}</span>
            {s.label}
          </li>
        ))}
      </ol>

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">Settlement rails</h2>
      <p className="mt-2 text-sm text-zinc-400">Stablecoin rails pay out 1:1 in USD value. Direct KAS is opt-in and skips the payout leg.</p>
      <div className="mt-4 overflow-x-auto rounded-lg border border-zinc-800">
        <table className="w-full min-w-[34rem] text-left text-sm">
          <thead className="bg-zinc-900/70 text-xs uppercase tracking-wide text-zinc-500">
            <tr>
              <th className="px-3 py-2 font-medium">data-settlement</th>
              <th className="px-3 py-2 font-medium">Payout</th>
              <th className="px-3 py-2 font-medium">Address format</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-zinc-800">
            {SETTLEMENT_RAILS.map((r) => (
              <tr key={r.id}>
                <td className="px-3 py-2 font-mono text-xs text-zinc-200">{r.id}</td>
                <td className="px-3 py-2 text-zinc-300">
                  {r.badge}
                  {r.direct ? <span className="ml-2 text-xs text-zinc-500">(opt-in)</span> : null}
                </td>
                <td className="px-3 py-2 text-zinc-400">{r.formatHint}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">How the money moves (non-custodial)</h2>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          <span className="text-zinc-200">Buyer pays KAS on L1.</span> Each checkout is an immutable server-side quote that expires after 15 minutes. For Direct KAS the deposit address is your own kaspatest: address; for stablecoin rails it is the KasGate testnet-10 settlement address.
        </li>
        <li>
          <span className="text-zinc-200">Sequencer verifies on L1.</span> KasGate checks that the transaction was accepted on testnet-10, pays the deposit address, and covers the quoted sompi. Each txid can settle only one checkout.
        </li>
        <li>
          <span className="text-zinc-200">Facilitator routes the payout.</span> For Direct KAS the buyer&apos;s transaction is the payout. For stablecoin rails the facilitator records a 1:1 USD swap/bridge payout to your address on the chosen chain; on this testnet sandbox that record is simulated and nothing is sent on any stablecoin chain.
        </li>
        <li>
          <span className="text-zinc-200">Receipt issued.</span> The gateway signs a kasgate-receipt-v1 that commits to the quote (amount, rail, addresses), the payout record and the L1 txid.
        </li>
      </ul>
      <p className="mt-3 text-sm text-zinc-500">KasGate Pay never asks for a private key, and Direct KAS settles straight to your own address. On this testnet sandbox, no real assets are moved.</p>

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">window.KasGatePay API</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        The script exposes <code className="font-mono text-zinc-300">window.KasGatePay = {"{ openCheckout(opts), scan(), version }"}</code> and dispatches a{" "}
        <code className="font-mono text-zinc-300">kasgate-pay:receipt</code> event on <code className="font-mono text-zinc-300">window</code> with{" "}
        <code className="font-mono text-zinc-300">{"detail: { session_id, receipt }"}</code> when the gateway issues a receipt. The browser does not verify the signature: pass{" "}
        <code className="font-mono text-zinc-300">session_id</code> to your server and verify there. If the backend is unreachable, checkout shows &quot;Checkout unavailable, try again&quot;
        with a Retry button; only with <code className="font-mono text-zinc-300">data-demo=&quot;true&quot;</code> does it run a local simulation, whose unsigned receipt arrives on a
        separate <code className="font-mono text-zinc-300">kasgate-pay:demo-receipt</code> event.
      </p>
      <CodeBlock code={API_SAMPLE} title="javascript" />

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">Verify a kasgate-receipt-v1</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        A settled session carries its payout and a gateway-signed <code className="font-mono text-zinc-300">kasgate-receipt-v1</code>. The receipt is also served at{" "}
        <code className="font-mono text-zinc-300">GET /v1/receipts/{"{txid}"}</code>.
      </p>
      <CodeBlock code={SESSION_SAMPLE} title="json" />
      <ol className="mt-4 list-decimal space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          Check <code className="font-mono text-zinc-300">scheme</code> is <code className="font-mono text-zinc-300">kasgate-receipt-v1</code> and the session&apos;s{" "}
          <code className="font-mono text-zinc-300">network</code> is <code className="font-mono text-zinc-300">kaspa:testnet-10</code>.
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
          JCS payout), and match <code className="font-mono text-zinc-300">endpoint_slug</code> (<code className="font-mono text-zinc-300">pay/&lt;merchant_id&gt;</code>, or{" "}
          <code className="font-mono text-zinc-300">pay-sandbox/&lt;merchant_id&gt;</code> for simulations) and <code className="font-mono text-zinc-300">txid</code>.
        </li>
        <li>
          Match <code className="font-mono text-zinc-300">amount_usd</code>, the rail and <code className="font-mono text-zinc-300">settlement_address</code> against your order before fulfilling it.
        </li>
      </ol>
      <div className="mt-4">
        <CodeBlock code={VERIFY_SAMPLE} title="javascript" />
      </div>
      <p className="mt-3 text-sm text-zinc-500">
        Sandbox simulations (<code className="font-mono text-zinc-400">data-demo=&quot;true&quot;</code>, $0.50 to $250.00) settle with{" "}
        <code className="font-mono text-zinc-400">settlement_kind: &quot;sandbox_simulated&quot;</code> and a <code className="font-mono text-zinc-400">pay-sandbox/</code> receipt. If the payment
        backend is unreachable and <code className="font-mono text-zinc-400">data-demo=&quot;true&quot;</code> is set, auto.js shows a local demo whose receipt (on the{" "}
        <code className="font-mono text-zinc-400">kasgate-pay:demo-receipt</code> event, never <code className="font-mono text-zinc-400">kasgate-pay:receipt</code>) carries <code className="font-mono text-zinc-400">&quot;demo&quot;: true</code>,{" "}
        <code className="font-mono text-zinc-400">&quot;key_id&quot;: &quot;demo-unsigned&quot;</code> and a null signature. Never fulfil an order from a sandbox or unsigned receipt.
      </p>
    </div>
  );
}

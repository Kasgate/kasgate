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
  settlement: "usdt:trc20",   // optional, defaults to data-settlement
  address: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY",
});

// Re-scan after your page renders new prices (buttons are never duplicated)
window.KasGatePay.scan();

// React to completed checkouts
window.addEventListener("kasgate-pay:receipt", (event) => {
  const receipt = event.detail; // kasgate-receipt-v1 object
  fetch("/orders/confirm", { method: "POST", body: JSON.stringify(receipt) });
});

window.KasGatePay.version; // "1.0.0"`;

const RECEIPT_SAMPLE = `{
  "amount_sompi": "36250000000",
  "amount_usd": "29.00",
  "deposit_address": "kaspatest:qrv94d92faaz29umkt9j2hzjp4qxf2qwyafh6lxsm8kljgnws8tex9jc06xzk",
  "gateway_signature": "<128 lowercase hex: BIP-340 signature>",
  "item": "T-shirt",
  "kas_usd_rate": "0.08",
  "key_id": "<64 lowercase hex: gateway receipt public key>",
  "merchant": "My Store",
  "network": "kaspa:testnet-10",
  "payment_kind": "pay",
  "payout_status": "routed",
  "scheme": "kasgate-receipt-v1",
  "session_id": "ps_8f3a9c2b1d4e",
  "settled_at": "2026-12-11T10:00:00.000Z",
  "settlement": "usdt:trc20",
  "settlement_address": "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY",
  "txid": "<64 lowercase hex: Kaspa testnet-10 payment transaction id>"
}`;

const VERIFY_SAMPLE = `import { schnorr } from "@noble/curves/secp256k1.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { concatBytes, hexToBytes, utf8ToBytes } from "@noble/hashes/utils.js";

// RFC 8785 (JCS) for the flat JSON a receipt contains: sorted keys, no whitespace.
const jcs = (v) =>
  v === null || typeof v !== "object"
    ? JSON.stringify(v)
    : "{" + Object.keys(v).sort().map((k) => JSON.stringify(k) + ":" + jcs(v[k])).join(",") + "}";

function taggedHash(tag, msg) {
  const t = sha256(utf8ToBytes(tag));
  return sha256(concatBytes(t, t, msg));
}

export function verifyPayReceipt(receipt, publishedKeys /* receipt_signing_pubkeys */) {
  if (receipt.scheme !== "kasgate-receipt-v1" || receipt.network !== "kaspa:testnet-10") return false;
  if (!publishedKeys.some((k) => k.key_id === receipt.key_id)) return false;
  const { gateway_signature, ...fields } = receipt;
  const digest = taggedHash("KasGate-Receipt-v1", utf8ToBytes(jcs(fields)));
  return schnorr.verify(hexToBytes(gateway_signature), digest, hexToBytes(receipt.key_id));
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
      </ul>

      <h2 className="mt-10 text-xl font-semibold text-zinc-50">Step 2: mark your prices</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        auto.js looks for <code className="font-mono text-zinc-300">[data-kasgate-price]</code>, <code className="font-mono text-zinc-300">[itemprop=&quot;price&quot;]</code>,{" "}
        <code className="font-mono text-zinc-300">.kasgate-price</code>, then the common <code className="font-mono text-zinc-300">[data-price]</code> and{" "}
        <code className="font-mono text-zinc-300">.price</code> hooks. Prices are read in USD; negative, zero, NaN, malformed or over-$100,000 values are ignored. Name the item with{" "}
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
          <li key={s.status} className="card flex items-center gap-3 p-3 text-sm text-zinc-300">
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
          <span className="text-zinc-200">Buyer pays KAS on L1.</span> Each checkout gets its own testnet-10 deposit address and a quote that expires.
        </li>
        <li>
          <span className="text-zinc-200">Sequencer verifies on L1.</span> KasGate watches the Kaspa DAG for the payment transaction and checks the amount against the quote.
        </li>
        <li>
          <span className="text-zinc-200">Facilitator routes the payout.</span> For stablecoin rails, the USD value is routed 1:1 to your address on the chosen chain; for Direct KAS, the KAS goes straight to your
          kaspatest: address.
        </li>
        <li>
          <span className="text-zinc-200">Receipt issued.</span> The gateway signs a kasgate-receipt-v1 that binds the session, amount, rail, payout address and L1 txid.
        </li>
      </ul>
      <p className="mt-3 text-sm text-zinc-500">KasGate never takes custody of merchant funds and never asks for a private key. On this testnet sandbox, no real assets are moved.</p>

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">window.KasGatePay API</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">
        The script exposes <code className="font-mono text-zinc-300">window.KasGatePay = {"{ openCheckout(opts), scan(), version }"}</code> and dispatches a{" "}
        <code className="font-mono text-zinc-300">kasgate-pay:receipt</code> event on <code className="font-mono text-zinc-300">window</code> when a receipt is issued.
      </p>
      <CodeBlock code={API_SAMPLE} title="javascript" />

      <h2 className="mt-12 text-xl font-semibold text-zinc-50">Verify a kasgate-receipt-v1</h2>
      <p className="mb-3 mt-2 text-sm text-zinc-400">A KasGate Pay receipt looks like this (keys sorted):</p>
      <CodeBlock code={RECEIPT_SAMPLE} title="json" />
      <ol className="mt-4 list-decimal space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          Check <code className="font-mono text-zinc-300">scheme</code> is <code className="font-mono text-zinc-300">kasgate-receipt-v1</code> and{" "}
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
          Match <code className="font-mono text-zinc-300">amount_usd</code>, <code className="font-mono text-zinc-300">settlement</code> and{" "}
          <code className="font-mono text-zinc-300">settlement_address</code> against your order before fulfilling it.
        </li>
      </ol>
      <div className="mt-4">
        <CodeBlock code={VERIFY_SAMPLE} title="javascript" />
      </div>
      <p className="mt-3 text-sm text-zinc-500">
        Sandbox demo receipts (shown when the payment backend is not reachable) carry <code className="font-mono text-zinc-400">&quot;demo&quot;: true</code>,{" "}
        <code className="font-mono text-zinc-400">&quot;key_id&quot;: &quot;demo-unsigned&quot;</code> and a null signature. Never fulfil an order from an unsigned receipt.
      </p>
    </div>
  );
}

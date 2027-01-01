import type { Metadata } from "next";
import Link from "next/link";
import { IS_TESTNET } from "@/lib/config";
import { pageMetadata } from "@/lib/seo";

const base = pageMetadata({
  title: "Pay any invoice with KAS",
  description: "How buyers pay a store's USDC or USDT invoice with KAS: rails, quote expiry, fees, refunds and the optional store website sharing.",
  path: "/docs/pay-any-invoice",
});

export const metadata: Metadata = IS_TESTNET ? base : { ...base, robots: { index: false, follow: false } };

export default function PayAnyInvoiceDocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Pay any invoice with KAS</h1>
        {IS_TESTNET ? <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Simulated</span> : null}
      </div>
      <p className="mt-4 text-zinc-400">
        Pay any invoice with KAS lets a buyer settle a store&apos;s USDC or USDT invoice by sending KAS. Our swap partner will send the
        exact amount directly to the store. KasGate never holds your funds.
      </p>
      {!IS_TESTNET ? (
        <p className="mt-3 text-zinc-400">On Mainnet this page is not available yet. It shows a short notice and no form until it is enabled.</p>
      ) : (
        <p className="mt-3 text-zinc-400">
          On Testnet 10 every payment is simulated. This is a test payment. No real money will be sent to the store.
        </p>
      )}
      <p className="mt-3 text-sm">
        <Link href="/pay-any-invoice" className="text-kas-400 hover:underline">Open the Pay any invoice page</Link>
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Supported rails</h2>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>USDC on Base</li>
        <li>USDT on Base</li>
        <li>USDT on BNB Smart Chain</li>
        <li>USDT on Solana</li>
      </ul>
      <p className="mt-3 text-sm text-zinc-400">The page offers only the rails the payment service lists. Invoices that need a memo, a destination tag or a contract call are not supported.</p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Payment limits</h2>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>The invoice amount must be greater than $0.</li>
        <li>The maximum invoice amount is $250 per payment.</li>
        <li>Simulated payments on Testnet 10 require a deposit of at least 5 KAS. For live payments, the minimum and maximum KAS deposit depend on the swap quote.</li>
        <li>USDC and USDT are counted as one USD per token. If an amount is outside these limits, the error response states the active limits.</li>
        <li>The payment form reads the current limits from the public configuration at <code>GET /v1/invoice-swaps/config</code>.</li>
      </ul>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">How to pay</h2>
      <ol className="mt-3 list-decimal space-y-2 pl-5 text-sm text-zinc-400">
        <li>Enter the store address, the amount, the chain and asset, when the invoice expires, and your KAS refund address. You can also paste an invoice link.</li>
        <li>Review the quote: the full store address, the exact amount the store receives, the KAS amount and the Swap spread.</li>
        <li>Confirm, then send the exact KAS amount to the payment address shown, by QR code or by copying the address.</li>
        <li>Follow the status on the same page. When the store is paid, the store payment transaction is shown for you to share with the store.</li>
      </ol>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Quote expiry</h2>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>Each quote shows a countdown. A quote lasts at most 15 minutes.</li>
        <li>Sending KAS closes 60 seconds before the quote expires. After that, get a new quote.</li>
        <li>The invoice needs at least four minutes left when you ask for a quote and when you send KAS.</li>
        <li>Delivery usually takes about three minutes. Send KAS before the timer ends.</li>
      </ul>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Fees</h2>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>The quoted amount includes our swap partner&apos;s conversion and network costs.</li>
        <li>The Swap spread is shown as an included cost, as described on the <Link href="/legal/fees" className="text-kas-400 hover:underline">fee disclosure</Link>. KasGate keeps no part of it.</li>
        <li>KasGate adds no fee to this payment.</li>
        <li>Your wallet pays the Kaspa network fee separately, at cost.</li>
      </ul>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Refunds</h2>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>If the swap cannot be completed, our swap partner may return your KAS. A refund fee may apply.</li>
        <li>Refunds go only to the KAS refund address you entered. Use a wallet you control, not an exchange deposit address.</li>
        <li>A refund counts as complete only after the KAS refund transaction is verified. The amount returned is shown on the page.</li>
        <li>Send exactly the quoted amount. Do not send another payment if yours is taking longer than usual.</li>
        <li>Check the store address carefully. Once the store receives the payment, it cannot be reversed.</li>
      </ul>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Sharing the store website</h2>
      <p className="mt-3 text-sm text-zinc-400">
        You can tick a box to share the store&apos;s website with KasGate so we can invite the store to join. The box is unticked by
        default. Only the public domain is shared, and only after the store receives the payment.
      </p>

      <p className="mt-10 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs" className="text-kas-400 hover:underline">Back to Docs</Link>
      </p>
    </div>
  );
}

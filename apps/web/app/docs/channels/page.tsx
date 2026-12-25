import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import { networkSample } from "@/lib/network-copy";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { CopyButton } from "@/components/copy-button";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: IS_TESTNET ? "Payment channels (Testnet)" : "Payment channels (Testnet 10)",
  description: IS_TESTNET
    ? "Payment channels are available on Kaspa testnet-10 only. Pay for many calls with a single on-chain deposit."
    : "Payment channels are live on Kaspa Testnet 10. Mainnet payment channels remain gated. Pay for many calls with a single on chain deposit.", path: "/docs/channels" });

const CLOSE_COMMAND = "KASGATE_MERCHANT_KEY_FILE=/path/to/merchant.key KASGATE_API_KEY=kg_... kasgate-channel close --channel-id <id> --network testnet-10";

export default function ChannelsDocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Payment channels</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet 10</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        {IS_TESTNET ? "Payment channels are available on Kaspa testnet-10 only. Payments use free testnet KAS, not real money." : "Payment channels are live on Kaspa Testnet 10, and Mainnet payment channels remain gated."} A payment channel lets a buyer pay for many calls with a single
        on-chain deposit. Each call is then paid off-chain with a signed voucher, so calls are fast and cost no network fee per call.
      </p>

      {!IS_TESTNET ? (
        <div className="mt-6 rounded-xl border border-amber-800/60 bg-amber-950/20 p-4" data-channels-mainnet-note="">
          <p className="text-sm text-zinc-300">
            Try payment channels on the Testnet 10 gateway. Read the channel parameters for an endpoint that has channels enabled:
          </p>
          <div className="mt-3">
            <CodeBlock code='curl -s "https://gw-testnet.kasgate.app/v1/channels/params?slug=kaspa-network"' title="shell" />
          </div>
        </div>
      ) : null}

      <h2 className="mt-10 text-xl font-medium text-zinc-100">How it works</h2>
      <ol className="mt-3 list-decimal space-y-3 pl-5 text-sm text-zinc-400">
        <li>The buyer locks KAS (at least 5 KAS) in a channel on the Kaspa network. Neither KasGate nor the seller holds those funds.</li>
        <li>
          For every call, the buyer&apos;s SDK signs a voucher for the new running total. Vouchers go one at a time: each one adds exactly one call&apos;s price to the previous
          total, and the next call waits until the previous voucher is accepted.
        </li>
        <li>
          The seller closes the channel when they choose, using the KasGate SDK on their own machine with their own key. Closing pays the seller the latest voucher total, minus a
          close fee of 1.0% (minimum 0.2 KAS), and returns the rest to the buyer. Channels opened earlier stay at 1.5%. KasGate never broadcasts a close for the seller.
        </li>
        <li>
          If the seller doesn&apos;t close in time, the buyer can take the whole deposit back after the timeout, about 1 day after the channel opened. Vouchers stop being accepted
          about 1 hour before that, so the seller has time to close.
        </li>
      </ol>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">For sellers</h2>
      <ul className="mt-3 list-disc space-y-3 pl-5 text-sm text-zinc-400">
        <li>Channels are off by default. Turn them on for each endpoint where you want them. Only endpoints with a fixed KAS price can use channels.</li>
        <li>
          You can close a channel once at least 0.41 KAS (the minimum channel close) has been paid through it. Below that, a close can&apos;t pay out, and if the buyer refunds after the timeout, those payments
          are lost.
        </li>
        <li>Close before the close-by time shown in your dashboard. After the timeout, the buyer can refund the full deposit.</li>
        <li>Close command (your key stays on your machine and is read from a local file):</li>
      </ul>
      <div className="mt-3 space-y-2">
        <CodeBlock code={networkSample(CLOSE_COMMAND)} title="shell" />
        <CopyButton value={CLOSE_COMMAND} label="Copy command" />
      </div>

      <h3 className="mt-6 text-sm font-medium text-zinc-200">What a close pays out</h3>
      <p className="mt-2 text-sm text-zinc-400">
        A close usually has 3 outputs: your payout, the KasGate close fee, and the buyer&apos;s change. If the buyer&apos;s change would be less than 0.22 KAS (the 0.2 KAS
        minimum output plus the 0.02 KAS maximum network fee), the close has 2 outputs instead and the leftover goes to the miner as network fee. In the rare case that this
        sends more than 0.02 KAS to the miner, the close command flags it with <code className="font-mono text-zinc-300">dust_to_miner</code> in its output.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">For buyers</h2>
      <ul className="mt-3 list-disc space-y-3 pl-5 text-sm text-zinc-400">
        <li>
          Your SDK keeps a small reserve in the channel that calls can&apos;t spend: the close fee plus about 0.22 KAS. That covers the minimum seller payout and the network fee for
          closing. Part of it may not come back to you.
        </li>
        <li>If a seller never closes, you get your deposit back after the timeout (about 1 day).</li>
      </ul>

      <p className="mt-10 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        Channels are priced and paid in KAS only. Metered endpoints are prepaid only and can&apos;t use channels; see{" "}
        <Link href="/docs/metered-pricing" className="text-kas-400 hover:underline">
          metered pricing
        </Link>
        . Related:{" "}
        <Link href="/docs/reputation" className="text-kas-400 hover:underline">
          seller reputation
        </Link>
        ,{" "}
        <Link href="/docs" className="text-kas-400 hover:underline">
          all docs
        </Link>
        .
      </p>
    </div>
  );
}

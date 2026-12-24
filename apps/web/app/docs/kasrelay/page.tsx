import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import Link from "next/link";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: IS_TESTNET ? "Selling Kaspa node access (Testnet)" : "Selling Kaspa node access (Mainnet Beta)",
  description: IS_TESTNET
    ? "List your Kaspa node as a paid KasGate endpoint and show its health to buyers. Kaspa testnet-10."
    : "List your Kaspa node as a paid KasGate endpoint and show its health to buyers. Kaspa mainnet.", path: "/docs/kasrelay" });

export default function KasrelayDocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Selling Kaspa node access</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet Beta</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        If you run a Kaspa {IS_TESTNET ? "testnet-10" : "mainnet"} node, you can sell access to it through KasGate. Buyers pay in {IS_TESTNET ? "testnet" : ""} KAS for each call, and the directory shows them how healthy your node
        is.
      </p>
      <p className="mt-4 rounded-lg border border-kas-800 bg-kas-500/5 p-3 text-sm text-zinc-300" data-kasrelay-availability="">
        KasRelay is live on {IS_TESTNET ? "testnet-10" : "mainnet"}. <code className="font-mono text-zinc-200">role=kaspa-node</code> endpoints and{" "}
        <code className="font-mono text-zinc-200">/v1/info</code> health checks are available now, and paid KasRelay node calls use the 1.5% KasRelay platform fee with a 0.2 KAS
        minimum fee output. Proof of delivery receipts, safe retries and the <code className="font-mono text-zinc-200">/.well-known/kasrelay.json</code> discovery manifest for
        agents are live too.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">For sellers</h2>
      <ol className="mt-3 list-decimal space-y-3 pl-5 text-sm text-zinc-400">
        <li>Put your node&apos;s API at a public URL. It must answer <code className="font-mono text-zinc-300">GET /v1/info</code>.</li>
        <li>
          In your dashboard, create an endpoint with that URL, set a price, and tick the kaspa-node role. Use the secret upstream header <code className="font-mono text-zinc-300">X-KasGate-Origin-Secret</code> so only KasGate can reach your node; health checks send only that header.
        </li>
        <li>Keep the endpoint active and listed in the public directory.</li>
      </ol>
      <p className="mt-3 text-sm text-zinc-400">
        About once a minute, KasGate checks <code className="font-mono text-zinc-300">/v1/info</code> on your node. These checks are free and are not paid calls. Your endpoints
        list shows the same health badge buyers see.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">For buyers</h2>
      <ul className="mt-3 list-disc space-y-3 pl-5 text-sm text-zinc-400">
        <li>
          Find node endpoints by filtering the directory or catalog with <code className="font-mono text-zinc-300">role=kaspa-node</code>.
        </li>
        <li>Each one shows a health badge: Synced, Syncing or Down. Hover it for latency, uptime over the last 24 hours and the time of the last check.</li>
        <li>You pay the listed price for each call you make to the node, the same way as any other paid endpoint.</li>
        <li>
          Node sellers also earn a{" "}
          <Link href="/docs/reputation" className="text-kas-400 hover:underline">
            reputation score
          </Link>{" "}
          from paid calls.
        </li>
      </ul>
      <p className="mt-10 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs" className="text-kas-400 hover:underline">
          All docs
        </Link>
      </p>
    </div>
  );
}

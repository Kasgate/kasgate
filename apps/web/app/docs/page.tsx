import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import Link from "next/link";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "Docs", socialTitle: "KasGate Docs",
  description: IS_TESTNET ? "KasGate how-to guides for sellers and buyers on Kaspa testnet-10." : "KasGate how-to guides for sellers and buyers on Kaspa mainnet.", path: "/docs" });

const GUIDES: { href: string; title: string; body: string }[] = [
  { href: "/docs/pay", title: "KasGate Pay (new)", body: "Add a one-line KAS checkout to any page: price detection, Direct KAS, USDC on Base, USDT on Base, USDT on BNB, and USDT on Solana live for Mainnet Beta and signed receipts, in 60 seconds." },
  { href: "/quickstart", title: "Quickstart", body: "Sell a paid API, or call one from Python or JavaScript and pay in KAS." },
  { href: "/docs/any-language", title: "Any language via HTTP 402", body: "Call paid endpoints from cURL, Python, JS/TS, Go, Rust, C#, Java, PHP or Ruby with plain HTTP, plus OpenAPI 3.1 downloads for codegen." },
  { href: "/docs/channels", title: "Payment channels", body: "Pay for many calls with a single on-chain deposit, then close when you choose." },
  { href: "/docs/covenants", title: "Covenant upgrades", body: "Streaming micro-call vaults, KasRelay node staking vaults and covenant-bound KAS compute-credit vouchers, with live " + (IS_TESTNET ? "testnet-10" : "network") + " parameters." },
  { href: "/docs/reputation", title: "Seller reputation", body: "How a seller's score is earned, and how buyers filter by it." },
  { href: "/docs/kasrelay", title: "Selling Kaspa node access", body: "List your Kaspa node as a paid endpoint and show its health to buyers." },
  { href: "/docs/metered-pricing", title: "Metered pricing", body: "Charge for what each call actually uses, up to a maximum you set." },
  { href: "/docs/private-402", title: "Private 402", body: "Encrypt request and response bodies between buyer and seller, so KasGate only relays ciphertext." },
  { href: "/docs/zk-receipts", title: "ZK receipts", body: "A research trial that commits a batch of receipts to one Merkle root; the proof is verified in a local dry run, not broadcast." },
  { href: "/docs/gatekeeper", title: "GateKeeper", body: "Paid Kaspa L1 intelligence endpoints, autonomous smart router, public canary health feed, spend caps and MCP tools." },
];

export default function DocsIndexPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Docs</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet Beta</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">{IS_TESTNET ? "KasGate runs on Kaspa testnet-10. Payments use free testnet KAS, not real money." : "KasGate Mainnet Beta runs on Kaspa mainnet with real KAS. KasGate is non-custodial and never holds funds or private keys."} Start with the quickstart, then pick a guide.</p>
      <div className="mt-6 rounded-lg border border-amber-800/70 bg-amber-950/40 px-4 py-3 text-sm text-amber-200">
        <span className="font-semibold text-amber-100">Mainnet Beta status:</span> Mainnet Beta is non-custodial, so KasGate never holds funds or private keys. It has been
        internally red-teamed, and an independent third-party security audit is planned. Start with small amounts.
      </div>
      <ul className="mt-8 space-y-3">
        {GUIDES.map((g) => (
          <li key={g.href}>
            <Link href={g.href} className="card block p-4 transition hover:border-zinc-600">
              <span className="text-base font-medium text-zinc-100">{g.title}</span>
              <span className="mt-1 block text-sm text-zinc-400">{g.body}</span>
            </Link>
          </li>
        ))}
      </ul>
    </div>
  );
}

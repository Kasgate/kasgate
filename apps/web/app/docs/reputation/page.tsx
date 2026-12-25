import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import { networkSample } from "@/lib/network-copy";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: IS_TESTNET ? "Seller reputation (Testnet)" : "Seller reputation (Mainnet Beta)",
  description: IS_TESTNET
    ? "How a KasGate seller's reputation score is earned, and how buyers filter endpoints by it. Kaspa testnet-10."
    : "How a KasGate seller's reputation score is earned, and how buyers filter endpoints by it. Kaspa mainnet.", path: "/docs/reputation" });

const GATEWAY = IS_TESTNET ? "https://gw-testnet.kasgate.app" : "https://gw.kasgate.app";
const PY_SNIPPET = `found = await client.discover("${GATEWAY}", query="weather", min_score=60)`;
const JS_SNIPPET = `const found = await discover("${GATEWAY}", { query: "weather", minScore: 60 });`;

export default function ReputationDocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Seller reputation</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet Beta</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        Sellers earn a reputation score from 0 to 100, based on real paid calls on {IS_TESTNET ? "Kaspa testnet-10" : "Kaspa mainnet"}. It helps buyers pick reliable endpoints.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">How a score is earned</h2>
      <ul className="mt-3 list-disc space-y-3 pl-5 text-sm text-zinc-400">
        <li>Only settled paid calls count: on-chain payments and prepaid calls. Free trial calls and unpaid requests don&apos;t.</li>
        <li>The score looks at the last 30 days and is updated about every 15 minutes.</li>
        <li>A call fails if your API returns a 5xx error. Any other response counts as a success.</li>
        <li>A score shows only once you have at least 5 distinct payers (each with at least 3 paid calls) and 20 counted calls in the window. Until then, buyers see a New chip.</li>
        <li>Payments from your own addresses don&apos;t count, and each payer counts for a limited number of calls per day.</li>
        <li>Success rate matters most. Payer variety and time on KasGate also help.</li>
      </ul>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">The score chip</h2>
      <p className="mt-3 text-sm text-zinc-400">
        The directory shows a chip with the score, or New for sellers without one. Hover it to see the success rate, paid calls and distinct payers in the last 30 days, and
        tenure.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Filtering by score</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Set a minimum score (0-100) to see only sellers at or above it. Sellers without a score yet are left out while a minimum is set.
      </p>
      <div className="mt-3 space-y-3">
        <CodeBlock code={networkSample(PY_SNIPPET)} title="python" />
        <CodeBlock code={networkSample(JS_SNIPPET)} title="javascript" />
      </div>
      <p className="mt-3 text-sm text-zinc-400">
        In the MCP server, pass <code className="font-mono text-zinc-300">min_score</code> to <code className="font-mono text-zinc-300">search_catalog</code>. In the directory,
        add <code className="font-mono text-zinc-300">?min_score=60</code> to the URL.
      </p>
      <p className="mt-10 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs" className="text-kas-400 hover:underline">
          All docs
        </Link>
      </p>
    </div>
  );
}

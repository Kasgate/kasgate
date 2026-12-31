import type { Metadata } from "next";
import Link from "next/link";
import { SellerListingWizard } from "@/components/seller-listing-wizard";
import { IS_TESTNET } from "@/lib/config";
import { pageMetadata } from "@/lib/seo";
import { readSessionToken } from "@/lib/server/session";

export const metadata: Metadata = pageMetadata({
  title: "List your API",
  description: "No code seller listing: turn a public HTTPS API into a paid pay per call link in 3 steps and publish it to the KasGate directory.",
  path: "/sell",
});

export const dynamic = "force-dynamic";

export default async function SellPage() {
  const signedIn = (await readSessionToken()) !== null;
  return (
    <div className="mx-auto max-w-3xl px-4 py-10 sm:py-12">
      <div className="mb-6 flex flex-wrap items-center gap-3">
        <h1 className="text-2xl font-semibold text-zinc-100 sm:text-3xl">List your API, no code needed</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet</span>
        )}
      </div>
      <p className="mb-8 max-w-2xl text-sm text-zinc-400">
        A 3 step wizard for API and data owners. Paste your public API URL, set a price per call in KAS or USD, and get a live paid link that agents built on AI and
        developers can pay per call. Sign in with a 6 digit email code, a passkey, or your Kaspa wallet. Building an agent instead?{" "}
        <Link href="/docs/mcp" className="text-kas-400 hover:underline">
          See the MCP server guide
        </Link>
        .
      </p>
      <SellerListingWizard initialSignedIn={signedIn} />
    </div>
  );
}

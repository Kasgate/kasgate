import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import { Suspense } from "react";
import Link from "next/link";
import { DirectoryExplorer } from "@/components/directory-explorer";
import { publicDirectoryEntries } from "@/lib/seller-agent-listing";
import { TrustGuarantees } from "@/components/trust-guarantees";
import { gatewayRequest } from "@/lib/server/gateway";
import { formatKas } from "@/lib/sompi";
import { PREPAID_CREDIT_FEE_LINE } from "@/lib/prepaid-fee-copy";
import type { DirectoryManifest } from "@/lib/types";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "API Directory",
  description: "Search HTTP 402 pay per call APIs on Kaspa priced in KAS, with prices, networks and payment details for developers and agents. Machine readable feed at /directory/manifest.json.", path: "/directory", alternates: { types: { "application/json": "/directory/manifest.json" } } });

export const dynamic = "force-dynamic";

export default async function DirectoryPage() {
  const result = await gatewayRequest<DirectoryManifest>("/v1/directory", { revalidate: 30 });

  return (
    <div className="mx-auto max-w-6xl px-4 py-4 sm:py-10">
      <div className="mb-3 flex flex-col gap-3 sm:mb-8 sm:flex-row sm:flex-wrap sm:items-end sm:justify-between">
        <div>
          <h1 className="text-2xl font-semibold text-zinc-100">Public agent API directory</h1>
          <p className="mt-1 hidden max-w-2xl text-sm text-zinc-400 sm:block">
            Every endpoint here answers HTTP 402 with exact payment terms. Agents can pay per call in KAS with no accounts or API keys. A{" "}
            <Link href="/docs/private-402" className="text-kas-400 hover:underline">
              Private 402
            </Link>{" "}
            badge marks {IS_TESTNET ? "testnet " : ""}endpoints whose request and response bodies are encrypted between buyer and seller.
          </p>
        </div>
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <Link href="/sell" className="btn-primary whitespace-nowrap" data-directory-list-api="">
            List your API
          </Link>
          <a href="/directory/manifest.json" className="btn-secondary font-mono text-xs">
            /directory/manifest.json
          </a>
        </div>
      </div>

      

      {result.ok ? (
        <>
          <p className="mb-2 font-mono text-xs text-zinc-500">
            network {result.data.network} · scheme {result.data.scheme} · platform fee {result.data.platform_fee_bps / 100}% · output floor {formatKas(result.data.min_output_sompi)} KAS
          </p>
          <p className="mb-4 text-sm text-zinc-400" data-prepaid-credit-fees="">
            {PREPAID_CREDIT_FEE_LINE}
          </p>
          <Suspense fallback={null}>
            <DirectoryExplorer entries={publicDirectoryEntries(result.data.endpoints)} />
          </Suspense>
        </>
      ) : (
        <div className="card border-red-900/60 p-8 text-center text-sm text-red-300" role="alert">
          The directory is temporarily unavailable ({result.message}). Please retry in a moment.
        </div>
      )}
      {!result.ok ? (
        <p className="mt-4 text-sm text-zinc-400" data-prepaid-credit-fees="">
          {PREPAID_CREDIT_FEE_LINE}
        </p>
      ) : null}

      <TrustGuarantees className="mt-8" />

      <p className="mt-8 text-sm text-zinc-400" data-directory-mcp-link="">
        Want an agent built on AI to pay for these APIs?{" "}
        <Link href="/docs/mcp" className="text-kas-400 hover:underline">
          Set up the MCP server and agent wallet
        </Link>
        . Own an API?{" "}
        <Link href="/sell" className="text-kas-400 hover:underline">
          List your API
        </Link>{" "}
        in 3 steps with no code.
      </p>
    </div>
  );
}

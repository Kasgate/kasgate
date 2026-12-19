import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import { Suspense } from "react";
import Link from "next/link";
import { DirectoryExplorer } from "@/components/directory-explorer";
import { gatewayRequest } from "@/lib/server/gateway";
import { formatKas } from "@/lib/sompi";
import type { DirectoryManifest } from "@/lib/types";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "API Directory",
  description: "Search pay-per-call APIs priced in KAS. Machine-readable feed at /directory/manifest.json.", path: "/directory", alternates: { types: { "application/json": "/directory/manifest.json" } } });

export const dynamic = "force-dynamic";

export default async function DirectoryPage() {
  const result = await gatewayRequest<DirectoryManifest>("/v1/directory", { revalidate: 30 });

  return (
    <div className="mx-auto max-w-6xl px-4 py-10">
      <div className="mb-8 flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold text-zinc-100">Public AI-agent API directory</h1>
          <p className="mt-1 max-w-2xl text-sm text-zinc-400">
            Every endpoint here answers HTTP 402 with exact payment terms. Agents can pay per call in KAS with no accounts or API keys. A{" "}
            <Link href="/docs/private-402" className="text-kas-400 hover:underline">
              Private 402
            </Link>{" "}
            badge marks {IS_TESTNET ? "testnet " : ""}endpoints whose request and response bodies are encrypted between buyer and seller.
          </p>
        </div>
        <a href="/directory/manifest.json" className="btn-secondary font-mono text-xs">
          /directory/manifest.json
        </a>
      </div>

      {result.ok ? (
        <>
          <p className="mb-4 font-mono text-xs text-zinc-500">
            network {result.data.network} · scheme {result.data.scheme} · platform fee {result.data.platform_fee_bps / 100}% · output floor {formatKas(result.data.min_output_sompi)} KAS
          </p>
          <Suspense fallback={null}>
            <DirectoryExplorer entries={result.data.endpoints} />
          </Suspense>
        </>
      ) : (
        <div className="card border-red-900/60 p-8 text-center text-sm text-red-300" role="alert">
          The directory is temporarily unavailable ({result.message}). Please retry in a moment.
        </div>
      )}
    </div>
  );
}

import { Activity, ArrowRight, Bot, Compass, Cpu, Radio, ShieldCheck, Terminal } from "lucide-react";
import type { Metadata } from "next";
import { networkSample } from "@/lib/network-copy";
import Link from "next/link";
import { BlockDagBackground } from "@/components/blockdag-background";
import { KasGateHexagonLogo } from "@/components/kasgate-hexagon-logo";
import { CodeBlock } from "@/components/code-block";
import { GateKeeperHealthPanel } from "@/components/gatekeeper-health-panel";
import { GATEWAY_PUBLIC_URL, IS_TESTNET } from "@/lib/config";
import { JsonLd } from "@/components/json-ld";
import { pageMetadata, softwareApplicationJsonLd } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: IS_TESTNET ? "GateKeeper (Testnet)" : "GateKeeper (Mainnet)",
  description: IS_TESTNET
    ? "GateKeeper on Kaspa testnet-10: HTTP 402 Payment Required pay per call APIs, paid Kaspa L1 data, smart routing, and a 24/7 public canary."
    : "GateKeeper on Kaspa mainnet: HTTP 402 Payment Required pay per call APIs, paid Kaspa L1 data, smart routing, and a 24/7 public canary.", path: "/gatekeeper" });

const PILLARS = [
  {
    icon: Cpu,
    title: "Paid L1 Intelligence API",
    body: `Query live Kaspa ${IS_TESTNET ? "testnet-10" : "mainnet"} network status, fee estimates, address balances, and transaction summaries behind standard HTTP 402 pay per call endpoints.`,
  },
  {
    icon: Compass,
    title: "Autonomous Smart Router",
    body: `Selects the healthiest, cheapest ${IS_TESTNET ? "testnet-10" : "mainnet"} paid endpoint or KasRelay node within your per call cap, paying by channel voucher, prepaid debit, or onchain.`,
  },
  {
    icon: Radio,
    title: "24/7 Public Canary",
    body: `Continuously probes KasGate ${IS_TESTNET ? "testnet-10" : "mainnet"} endpoints on a fixed schedule under a strict daily ${IS_TESTNET ? "testnet " : ""}KAS spend cap and publishes real time results.`,
  },
] as const;

const ENDPOINTS = [
  {
    method: "GET",
    path: "/p/gatekeeper/l1/network",
    title: "Network status",
    body: `Live Kaspa ${IS_TESTNET ? "testnet-10" : "mainnet"} virtual DAA score, blue score, block and header counts, difficulty, mempool size, and sync state.`,
  },
  {
    method: "GET",
    path: "/p/gatekeeper/l1/fees",
    title: "Fee estimates",
    body: `Current ${IS_TESTNET ? "testnet-10" : "mainnet"} priority, normal, and low fee rate estimates plus estimated standard transaction fee in sompi.`,
  },
  {
    method: "GET",
    path: "/p/gatekeeper/l1/address/{address}",
    title: "Address summary",
    body: `Balance in sompi and UTXO count for any checksummed ${IS_TESTNET ? "kaspatest:" : "kaspa:"} address.`,
  },
  {
    method: "GET",
    path: "/p/gatekeeper/l1/tx/{tx_id}",
    title: "Transaction summary",
    body: `Acceptance status, block time, input/output counts, and total output sompi for a 64 char ${IS_TESTNET ? "testnet-10" : "mainnet"} transaction ID.`,
  },
  {
    method: "POST",
    path: "/p/gatekeeper/route",
    title: "Autonomous smart router",
    body: `Routes a request (method, path, optional body, purpose, max_spend_sompi) across healthy ${IS_TESTNET ? "testnet-10" : "mainnet"} providers and returns a verified RouteResult.`,
  },
] as const;

const MCP_TOOLS = [
  {
    name: "gatekeeper_network_status",
    body: `Returns Kaspa ${IS_TESTNET ? "testnet-10" : "mainnet"} DAA score, blue score, mempool size, and sync state.`,
  },
  {
    name: "gatekeeper_fee_estimate",
    body: `Fetches current ${IS_TESTNET ? "testnet-10" : "mainnet"} priority, normal, and low fee rate estimates.`,
  },
  {
    name: "gatekeeper_address_summary",
    body: `Reads balance in sompi and UTXO count for a checksummed ${IS_TESTNET ? "kaspatest:" : "kaspa:"} address.`,
  },
  {
    name: "gatekeeper_tx_summary",
    body: `Inspects acceptance status, block time, and input/output totals for a ${IS_TESTNET ? "testnet-10" : "mainnet"} transaction ID.`,
  },
  {
    name: "gatekeeper_health",
    body: "Reads GateKeeper service health, router candidates, and spend guard state.",
  },
  {
    name: "gatekeeper_route",
    body: "Routes a request (method, path, body, max_spend_sompi) via channel_voucher, prepaid, or on_chain payment.",
  },
] as const;

export default function GateKeeperPage() {
  const baseUrl = GATEWAY_PUBLIC_URL;

  const curlL1Snippet = `# 1. Inspect payment terms (HTTP 402) for a live ${IS_TESTNET ? "testnet-10" : "mainnet"} L1 call
curl -i "${baseUrl}/p/gatekeeper/l1/network"

# 2. Other L1 intelligence routes
curl -i "${baseUrl}/p/gatekeeper/l1/fees"
curl -i "${baseUrl}/p/gatekeeper/l1/address/${IS_TESTNET ? "kaspatest" : "kaspa"}:qq..."
curl -i "${baseUrl}/p/gatekeeper/l1/tx/<64-char-tx-id>"`;

  const curlRouteSnippet = `# Route a paid request through GateKeeper's smart router (RouteRequest)
curl -sS -X POST "${baseUrl}/p/gatekeeper/route" \\
  -H "Content-Type: application/json" \\
  -d '{
    "method": "GET",
    "path": "/v1/network/status",
    "purpose": "l1_network_check",
    "max_spend_sompi": 100000000
  }'`;

  const sdkSnippet = `from kasgate_client import KasGateClient

async with KasGateClient(PRIVATE_KEY_HEX) as client:
    # Paid L1 network status call (handles the 402 payment automatically)
    net = await client.get("${baseUrl}/p/gatekeeper/l1/network")
    print(net.json())

    # Paid smart router call (RouteRequest)
    routed = await client.post(
        "${baseUrl}/p/gatekeeper/route",
        json={
            "method": "GET",
            "path": "/v1/fees/estimate",
            "purpose": "fee_check",
            "max_spend_sompi": 100_000_000,
        },
    )
    print(routed.json())`;

  const mcpSnippet = `{
  "mcpServers": {
    "kasgate-gatekeeper": {
      "command": "kasgate-mcp",
      "env": {
        "KASGATE_NETWORK": "${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}",
        "KASGATE_GATEWAY_URL": "${baseUrl}",
        "GATEKEEPER_BASE_URL": "http://localhost:8100",
        "KASGATE_BUYER_PRIVATE_KEY_FILE": "/path/to/${IS_TESTNET ? "testnet-" : ""}buyer.key",
        "KASGATE_SESSION_BUDGET_KAS": "10"
      }
    }
  }
}`;

  return (
    <div className="blockdag-page">
      <BlockDagBackground />
      <div className="mx-auto max-w-6xl px-4 py-10 sm:py-14">
      <JsonLd data={softwareApplicationJsonLd("gatekeeper")} />
      <section className="blockdag-hero-copy max-w-3xl">
        <div className="flex flex-wrap items-center gap-2">
          {IS_TESTNET ? (
            <span className="badge border-amber-700 bg-amber-950/60 font-mono text-amber-200">
              testnet-10 only
            </span>
          ) : (
            <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">
              Mainnet
            </span>
          )}
          <span className="badge border-kas-800 bg-kas-500/10 font-mono text-kas-300">
            native KasGate agent
          </span>
        </div>
        <div className="mt-4 flex items-center gap-3 sm:gap-4" data-product-brand="">
          <KasGateHexagonLogo className="h-10 w-auto flex-none sm:h-14" />
          <h1 className="min-w-0 text-3xl font-bold tracking-tight text-zinc-50 sm:text-5xl">
            Gate<span className="text-kas-400">Keeper</span>
          </h1>
        </div>
        <p className="mt-4 text-base text-zinc-400 sm:text-lg">
          GateKeeper is KasGate&apos;s native {IS_TESTNET ? "testnet-10 " : ""}agent. It exposes a paid Kaspa L1 intelligence API, runs an autonomous smart router across
          healthy endpoints, and operates a 24/7 public canary{IS_TESTNET ? " funded with free testnet KAS" : ""}.
        </p>
        <div className="mt-6 flex flex-wrap gap-3">
          <Link href="/docs/gatekeeper" className="btn-primary px-5 py-2.5">
            Read GateKeeper docs
            <ArrowRight className="h-4 w-4" aria-hidden />
          </Link>
          <Link href="/sell" className="btn-primary px-5 py-2.5">
            Sell your API
          </Link>
          <a href="#live-health" className="btn-secondary px-5 py-2.5">
            <Activity className="h-4 w-4" aria-hidden />
            Live health feed
          </a>
          <Link href="/directory" className="btn-secondary px-5 py-2.5">
            Browse directory
          </Link>
        </div>
      </section>

      <div className="mt-10 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-kas-800/60 bg-kas-950/30 p-4 text-sm text-zinc-300" data-gatekeeper-no-answer-no-charge="">
        <div className="flex items-start gap-2.5">
          <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-kas-400" aria-hidden />
          <p>
            <span className="font-semibold text-kas-300">No answer, no charge.</span> If a paid call gets no answer from the upstream API, prepaid debits are refunded to your prepaid balance, and direct on chain payments get free retries on the same payment, then a prepaid credit when eligible.
          </p>
        </div>
        <Link href="/docs/gatekeeper#no-answer-no-charge" className="shrink-0 font-medium text-kas-400 hover:underline">
          How it works
        </Link>
      </div>

      <section className="mt-10 grid gap-4 sm:grid-cols-3" aria-label="GateKeeper capabilities">
        {PILLARS.map((pillar) => (
          <div key={pillar.title} className="card p-5">
            <pillar.icon className="h-5 w-5 text-kas-400" aria-hidden />
            <h2 className="mt-3 font-medium text-zinc-100">{pillar.title}</h2>
            <p className="mt-1.5 text-sm text-zinc-400">{pillar.body}</p>
          </div>
        ))}
      </section>

      <div id="live-health" className="mt-10 scroll-mt-20">
        <GateKeeperHealthPanel />
      </div>

      <section className="mt-12" aria-labelledby="endpoints-heading">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div>
            <div className="flex items-center gap-2 font-mono text-xs uppercase tracking-wide text-kas-400">
              <Terminal className="h-4 w-4" aria-hidden />
              HTTP 402 API
            </div>
            <h2 id="endpoints-heading" className="mt-1 text-2xl font-semibold text-zinc-100">
              Paid L1 Intelligence &amp; Smart Router
            </h2>
            <p className="mt-1 text-sm text-zinc-400">
              Every route answers HTTP 402 with exact {IS_TESTNET ? "testnet-10" : "mainnet"} KAS payment terms.{IS_TESTNET ? " Payments use free testnet KAS, not real money." : ""}
            </p>
          </div>
          <Link href="/docs/gatekeeper" className="text-sm text-kas-400 hover:underline">
            Full API guide →
          </Link>
        </div>

        <div className="mt-5 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {ENDPOINTS.map((ep) => (
            <div key={ep.path} className="card flex flex-col p-4">
              <div className="flex items-center gap-2">
                <span
                  className={`badge font-mono ${
                    ep.method === "POST"
                      ? "border-violet-800 bg-violet-950/50 text-violet-300"
                      : "border-kas-800 bg-kas-500/10 text-kas-300"
                  }`}
                >
                  {ep.method}
                </span>
                <span className="text-sm font-medium text-zinc-100">{ep.title}</span>
              </div>
              <code className="mt-2.5 break-all rounded bg-zinc-950 px-2 py-1 font-mono text-xs text-zinc-300">
                {ep.path}
              </code>
              <p className="mt-2 text-sm text-zinc-400">{ep.body}</p>
            </div>
          ))}
        </div>

        <div className="mt-6 space-y-4">
          <CodeBlock title="curl · L1 intelligence endpoints" code={networkSample(curlL1Snippet)} />
          <CodeBlock title="curl · autonomous smart router" code={networkSample(curlRouteSnippet)} />
          <CodeBlock title="python · kasgate_client" code={networkSample(sdkSnippet)} />
        </div>
      </section>

      <section className="mt-12" aria-labelledby="mcp-heading">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div>
            <div className="flex items-center gap-2 font-mono text-xs uppercase tracking-wide text-kas-400">
              <Bot className="h-4 w-4" aria-hidden />
              Model Context Protocol
            </div>
            <h2 id="mcp-heading" className="mt-1 text-2xl font-semibold text-zinc-100">
              GateKeeper MCP Tools
            </h2>
            <p className="mt-1 text-sm text-zinc-400">
              Connect any MCP compatible client to call GateKeeper&apos;s L1 intelligence, health feed, and smart router directly.
            </p>
          </div>
          <span className="badge border-zinc-700 bg-zinc-900 font-mono text-zinc-300">6 tools{IS_TESTNET ? " · testnet-10" : " · mainnet"}</span>
        </div>

        <div className="mt-5 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {MCP_TOOLS.map((tool) => (
            <div key={tool.name} className="card p-4">
              <code className="break-all font-mono text-sm font-medium text-kas-300">{tool.name}</code>
              <p className="mt-2 text-sm text-zinc-400">{tool.body}</p>
            </div>
          ))}
        </div>

        <div className="mt-6">
          <CodeBlock title={IS_TESTNET ? "mcp client config (testnet-10)" : "mcp client config (mainnet)"} code={networkSample(mcpSnippet)} />
        </div>

        <div className="mt-6 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-zinc-800 bg-zinc-950/60 p-4 text-sm text-zinc-400">
          <div className="flex items-start gap-2.5">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-kas-400" aria-hidden />
            <p>
              {IS_TESTNET ? "Testnet-10 only. Canary probes and paid calls enforce daily spend caps and use free testnet KAS." : "Canary probes and paid calls enforce daily spend caps."}
            </p>
          </div>
          <Link href="/docs/gatekeeper" className="shrink-0 font-medium text-kas-400 hover:underline">
            Spend caps &amp; setup guide →
          </Link>
        </div>
      </section>
      </div>
    </div>
  );
}

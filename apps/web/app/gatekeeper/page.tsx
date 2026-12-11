import { Activity, ArrowRight, Bot, Compass, Cpu, Radio, ShieldCheck, Terminal } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { GateKeeperHealthPanel } from "@/components/gatekeeper-health-panel";
import { GATEWAY_PUBLIC_URL } from "@/lib/config";

export const metadata: Metadata = {
  title: "GateKeeper (Testnet)",
  description:
    "GateKeeper is KasGate's native testnet-10 AI agent: paid Kaspa L1 intelligence API, autonomous smart router, and 24/7 public canary.",
};

const PILLARS = [
  {
    icon: Cpu,
    title: "Paid L1 Intelligence API",
    body: "Query live Kaspa testnet-10 network status, fee estimates, address summaries, and transaction details behind standard HTTP 402 pay-per-call endpoints.",
  },
  {
    icon: Compass,
    title: "Autonomous Smart Router",
    body: "Route paid requests across healthy testnet-10 endpoints using live latency, availability, and price constraints with automatic fallback.",
  },
  {
    icon: Radio,
    title: "24/7 Public Canary",
    body: "Continuously probes KasGate testnet-10 endpoints on a fixed schedule under a strict daily testnet KAS spend cap and publishes real-time results.",
  },
] as const;

const ENDPOINTS = [
  {
    method: "GET",
    path: "/v1/gatekeeper/l1/network",
    title: "Network status",
    body: "Live Kaspa testnet-10 DAA score, block rate, sync state, and network readiness.",
  },
  {
    method: "GET",
    path: "/v1/gatekeeper/l1/fees",
    title: "Fee estimates",
    body: "Current testnet-10 fee-rate estimates for standard and priority confirmation.",
  },
  {
    method: "GET",
    path: "/v1/gatekeeper/l1/address/{address}",
    title: "Address summary",
    body: "Balance, UTXO summary, and recent activity for any kaspatest: address.",
  },
  {
    method: "GET",
    path: "/v1/gatekeeper/l1/tx/{tx_id}",
    title: "Transaction summary",
    body: "Confirmation status, inputs, outputs, and settlement details for a testnet-10 transaction.",
  },
  {
    method: "POST",
    path: "/v1/gatekeeper/route",
    title: "Autonomous smart router",
    body: "Selects a healthy upstream endpoint matching your target capability, max price, and latency budget.",
  },
] as const;

const MCP_TOOLS = [
  {
    name: "gatekeeper_network_status",
    body: "Returns Kaspa testnet-10 network status, DAA score, and sync state.",
  },
  {
    name: "gatekeeper_fee_estimate",
    body: "Fetches current testnet-10 fee-rate estimates before building a transaction.",
  },
  {
    name: "gatekeeper_address_summary",
    body: "Reads balance and UTXO summary for a kaspatest: address.",
  },
  {
    name: "gatekeeper_tx_summary",
    body: "Inspects confirmation status and outputs for a testnet-10 transaction ID.",
  },
  {
    name: "gatekeeper_health",
    body: "Reads the public canary health feed, 24h uptime, and daily spend cap status.",
  },
  {
    name: "gatekeeper_route",
    body: "Routes a paid request through the smart router within your price and latency bounds.",
  },
] as const;

export default function GateKeeperPage() {
  const baseUrl = GATEWAY_PUBLIC_URL;

  const curlL1Snippet = `# 1. Inspect payment terms (HTTP 402) for a live testnet-10 L1 call
curl -i "${baseUrl}/v1/gatekeeper/l1/network"

# 2. Other L1 intelligence routes
curl -i "${baseUrl}/v1/gatekeeper/l1/fees"
curl -i "${baseUrl}/v1/gatekeeper/l1/address/kaspatest:qq..."
curl -i "${baseUrl}/v1/gatekeeper/l1/tx/<64-char-tx-id>"`;

  const curlRouteSnippet = `# Route a paid request through GateKeeper's smart router
curl -sS -X POST "${baseUrl}/v1/gatekeeper/route" \\
  -H "Content-Type: application/json" \\
  -d '{
    "capability": "l1.network",
    "max_price_sompi": 100000000,
    "max_latency_ms": 1500
  }'`;

  const sdkSnippet = `from kasgate_client import KasGateClient

async with KasGateClient(PRIVATE_KEY_HEX) as client:
    # Paid L1 network status call (handles the 402 payment automatically)
    net = await client.get("${baseUrl}/v1/gatekeeper/l1/network")
    print(net.json())

    # Paid smart-router call
    routed = await client.post(
        "${baseUrl}/v1/gatekeeper/route",
        json={"capability": "l1.fees", "max_price_sompi": 100_000_000},
    )
    print(routed.json())`;

  const mcpSnippet = `{
  "mcpServers": {
    "kasgate-gatekeeper": {
      "command": "kasgate-mcp",
      "args": ["--network", "kaspa:testnet-10"],
      "env": {
        "KASGATE_GATEWAY_URL": "${baseUrl}",
        "KASGATE_BUYER_KEY_FILE": "/path/to/testnet-buyer.key"
      }
    }
  }
}`;

  return (
    <div className="mx-auto max-w-6xl px-4 py-10 sm:py-14">
      <section className="max-w-3xl">
        <div className="flex flex-wrap items-center gap-2">
          <span className="badge border-amber-700 bg-amber-950/60 font-mono text-amber-200">
            testnet-10 only
          </span>
          <span className="badge border-kas-800 bg-kas-500/10 font-mono text-kas-300">
            native KasGate agent
          </span>
        </div>
        <h1 className="mt-4 text-3xl font-bold tracking-tight text-zinc-50 sm:text-5xl">
          Gate<span className="text-kas-400">Keeper</span>
        </h1>
        <p className="mt-4 text-base text-zinc-400 sm:text-lg">
          GateKeeper is KasGate&apos;s native testnet-10 AI agent. It exposes a paid Kaspa L1 intelligence API, runs an autonomous smart router across
          healthy endpoints, and operates a 24/7 public canary funded with free testnet KAS.
        </p>
        <div className="mt-6 flex flex-wrap gap-3">
          <Link href="/docs/gatekeeper" className="btn-primary px-5 py-2.5">
            Read GateKeeper docs
            <ArrowRight className="h-4 w-4" aria-hidden />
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
            <div className="flex items-center gap-2 text-xs font-mono uppercase tracking-wide text-kas-400">
              <Terminal className="h-4 w-4" aria-hidden />
              HTTP 402 API
            </div>
            <h2 id="endpoints-heading" className="mt-1 text-2xl font-semibold text-zinc-100">
              Paid L1 Intelligence &amp; Smart Router
            </h2>
            <p className="mt-1 text-sm text-zinc-400">
              Every route answers HTTP 402 with exact testnet-10 KAS payment terms. Payments use free testnet KAS, not real money.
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
          <CodeBlock title="curl · L1 intelligence endpoints" code={curlL1Snippet} />
          <CodeBlock title="curl · autonomous smart router" code={curlRouteSnippet} />
          <CodeBlock title="python · kasgate_client" code={sdkSnippet} />
        </div>
      </section>

      <section className="mt-12" aria-labelledby="mcp-heading">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <div>
            <div className="flex items-center gap-2 text-xs font-mono uppercase tracking-wide text-kas-400">
              <Bot className="h-4 w-4" aria-hidden />
              Model Context Protocol
            </div>
            <h2 id="mcp-heading" className="mt-1 text-2xl font-semibold text-zinc-100">
              GateKeeper MCP Tools
            </h2>
            <p className="mt-1 text-sm text-zinc-400">
              Connect any MCP-compatible client to call GateKeeper&apos;s L1 intelligence, health feed, and smart router directly.
            </p>
          </div>
          <span className="badge border-zinc-700 bg-zinc-900 font-mono text-zinc-300">6 tools · testnet-10</span>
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
          <CodeBlock title="mcp client config (testnet-10)" code={mcpSnippet} />
        </div>

        <div className="mt-6 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-zinc-800 bg-zinc-950/60 p-4 text-sm text-zinc-400">
          <div className="flex items-start gap-2.5">
            <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-kas-400" aria-hidden />
            <p>
              Testnet-10 only. Canary probes and paid calls enforce daily spend caps and use free testnet KAS.
            </p>
          </div>
          <Link href="/docs/gatekeeper" className="shrink-0 font-medium text-kas-400 hover:underline">
            Spend caps &amp; setup guide →
          </Link>
        </div>
      </section>
    </div>
  );
}

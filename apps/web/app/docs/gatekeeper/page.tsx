import type { Metadata } from "next";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { GATEWAY_PUBLIC_URL } from "@/lib/config";

export const metadata: Metadata = {
  title: "GateKeeper (Testnet)",
  description:
    "Developer guide for GateKeeper on Kaspa testnet-10: paid L1 intelligence API, smart router, public health feed, spend caps, and MCP setup.",
};

const HEALTH_SAMPLE = `{
  "status": "healthy",
  "network": "kaspa:testnet-10",
  "updated_at": "2026-12-11T08:00:00Z",
  "canary_interval_seconds": 60,
  "uptime_24h_pct": 99.85,
  "spend_today_sompi": 240000000,
  "daily_cap_sompi": 1000000000,
  "last_24h_runs": 1440,
  "checks": [
    {
      "target": "/v1/gatekeeper/l1/network",
      "kind": "l1",
      "ok": true,
      "latency_ms": 142,
      "status_code": 200,
      "payment_mode": "on-chain",
      "amount_sompi": 60000000,
      "checked_at": "2026-12-11T07:59:30Z",
      "error": null
    }
  ]
}`;

export default function GateKeeperDocsPage() {
  const baseUrl = GATEWAY_PUBLIC_URL;

  const curlL1 = `# Challenge a paid L1 endpoint (returns HTTP 402 with exact KAS terms)
curl -i "${baseUrl}/v1/gatekeeper/l1/network"
curl -i "${baseUrl}/v1/gatekeeper/l1/fees"
curl -i "${baseUrl}/v1/gatekeeper/l1/address/kaspatest:qq..."
curl -i "${baseUrl}/v1/gatekeeper/l1/tx/<64-char-tx-id>"`;

  const pyL1 = `from kasgate_client import KasGateClient

async with KasGateClient(PRIVATE_KEY_HEX) as client:
    network = await client.get("${baseUrl}/v1/gatekeeper/l1/network")
    fees = await client.get("${baseUrl}/v1/gatekeeper/l1/fees")
    addr = await client.get("${baseUrl}/v1/gatekeeper/l1/address/kaspatest:qq...")
    tx = await client.get("${baseUrl}/v1/gatekeeper/l1/tx/<64-char-tx-id>")
    print(network.json(), fees.json())`;

  const jsL1 = `import { KasGateClient } from "kasgate-client";

const client = new KasGateClient(key, { network: "kaspa:testnet-10" });
const response = await client.get("${baseUrl}/v1/gatekeeper/l1/network");
console.log(response.status, await response.json());`;

  const routeSnippet = `curl -sS -X POST "${baseUrl}/v1/gatekeeper/route" \\
  -H "Content-Type: application/json" \\
  -d '{
    "capability": "l1.fees",
    "max_price_sompi": 100000000,
    "max_latency_ms": 1500
  }'`;

  const healthCurl = `curl -sS "https://your-site.example/api/gatekeeper/health"`;

  const mcpConfig = `{
  "mcpServers": {
    "kasgate-gatekeeper": {
      "command": "kasgate-mcp",
      "args": ["--network", "kaspa:testnet-10"],
      "env": {
        "KASGATE_GATEWAY_URL": "${baseUrl}",
        "KASGATE_BUYER_KEY_FILE": "/path/to/testnet-buyer.key",
        "KASGATE_DAILY_CAP_SOMPI": "1000000000"
      }
    }
  }
}`;

  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">GateKeeper</h1>
        <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
      </div>
      <p className="mt-4 text-zinc-400">
        GateKeeper is KasGate&apos;s native Kaspa testnet-10 AI agent. It combines a paid L1 intelligence API, an autonomous smart router, and a 24/7
        public canary with live health reporting. Payments use free testnet KAS, not real money.
      </p>
      <p className="mt-3 text-sm text-zinc-400">
        See live canary status and interactive showcase cards on the{" "}
        <Link href="/gatekeeper" className="text-kas-400 hover:underline">
          GateKeeper page
        </Link>
        .
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Paid L1 intelligence calls</h2>
      <p className="mt-3 text-sm text-zinc-400">
        GateKeeper exposes four read-only Kaspa testnet-10 endpoints behind standard HTTP 402 pay-per-call terms:
      </p>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          <code className="break-all font-mono text-zinc-300">GET /v1/gatekeeper/l1/network</code> — live DAA score, block rate, and sync state.
        </li>
        <li>
          <code className="break-all font-mono text-zinc-300">GET /v1/gatekeeper/l1/fees</code> — current testnet-10 fee-rate estimates.
        </li>
        <li>
          <code className="break-all font-mono text-zinc-300">GET /v1/gatekeeper/l1/address/&#123;address&#125;</code> — balance and UTXO summary for a{" "}
          <code className="font-mono text-zinc-300">kaspatest:</code> address.
        </li>
        <li>
          <code className="break-all font-mono text-zinc-300">GET /v1/gatekeeper/l1/tx/&#123;tx_id&#125;</code> — confirmation status, inputs, and
          outputs for a testnet-10 transaction.
        </li>
      </ul>
      <div className="mt-4 space-y-3">
        <CodeBlock title="curl · inspect 402 terms" code={curlL1} />
        <CodeBlock title="python · kasgate_client" code={pyL1} />
        <CodeBlock title="javascript · kasgate-client" code={jsL1} />
      </div>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Smart router</h2>
      <p className="mt-3 text-sm text-zinc-400">
        <code className="break-all font-mono text-zinc-300">POST /v1/gatekeeper/route</code> selects a healthy testnet-10 endpoint for the requested
        capability while respecting your <code className="font-mono text-zinc-300">max_price_sompi</code> and{" "}
        <code className="font-mono text-zinc-300">max_latency_ms</code> bounds. When a primary upstream is degraded or slow, the router falls back to
        the next eligible endpoint automatically.
      </p>
      <div className="mt-4">
        <CodeBlock title="curl · smart router" code={routeSnippet} />
      </div>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Public health feed</h2>
      <p className="mt-3 text-sm text-zinc-400">
        The public canary probes testnet-10 endpoints continuously and publishes a JSON snapshot at{" "}
        <code className="break-all font-mono text-zinc-300">GET /api/gatekeeper/health</code>. When the upstream feed is unavailable, the route
        returns a clean <code className="font-mono text-zinc-300">status: &quot;offline&quot;</code> payload so dashboards and monitors degrade
        gracefully.
      </p>
      <div className="mt-4 space-y-3">
        <CodeBlock title="curl · public health feed" code={healthCurl} />
        <CodeBlock title="json · PublicHealthFeed contract" code={HEALTH_SAMPLE} />
      </div>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Spend caps</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Canary probes and MCP calls operate under a hard daily spend cap denominated in sompi (1 KAS = 100,000,000 sompi). The health feed reports
        both <code className="font-mono text-zinc-300">spend_today_sompi</code> and{" "}
        <code className="font-mono text-zinc-300">daily_cap_sompi</code>. Once daily spend reaches the cap, paid probes pause until the next UTC day
        so testnet balances cannot be drained by runaway loops or upstream retries.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">MCP setup</h2>
      <p className="mt-3 text-sm text-zinc-400">
        GateKeeper exposes six Model Context Protocol tools on <code className="font-mono text-zinc-300">kaspa:testnet-10</code>:
      </p>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          <code className="font-mono text-zinc-300">gatekeeper_network_status</code> — testnet-10 DAA score and sync state.
        </li>
        <li>
          <code className="font-mono text-zinc-300">gatekeeper_fee_estimate</code> — current testnet-10 fee-rate estimates.
        </li>
        <li>
          <code className="font-mono text-zinc-300">gatekeeper_address_summary</code> — balance and UTXO summary for a{" "}
          <code className="font-mono text-zinc-300">kaspatest:</code> address.
        </li>
        <li>
          <code className="font-mono text-zinc-300">gatekeeper_tx_summary</code> — confirmation status and outputs for a transaction ID.
        </li>
        <li>
          <code className="font-mono text-zinc-300">gatekeeper_health</code> — public canary status, 24h uptime, and daily spend cap.
        </li>
        <li>
          <code className="font-mono text-zinc-300">gatekeeper_route</code> — route a paid call with price and latency limits.
        </li>
      </ul>
      <div className="mt-4">
        <CodeBlock title="mcp client config (testnet-10)" code={mcpConfig} />
      </div>

      <p className="mt-10 flex flex-wrap gap-4 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/gatekeeper" className="text-kas-400 hover:underline">
          GateKeeper showcase
        </Link>
        <Link href="/docs" className="text-kas-400 hover:underline">
          All docs
        </Link>
      </p>
    </div>
  );
}

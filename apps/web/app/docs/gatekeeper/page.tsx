import { IS_TESTNET } from "@/lib/config";
import { PREPAID_CREDIT_FEE_LINE } from "@/lib/prepaid-fee-copy";
import { gatekeeperPaymentLine } from "@/lib/docs-markdown";
import type { Metadata } from "next";
import { networkSample } from "@/lib/network-copy";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { GuidedStoreSetupDocsNote } from "@/components/guided-store-setup-docs-note";
import { GATEWAY_PUBLIC_URL } from "@/lib/config";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "GateKeeper Developer Guide",
  description: IS_TESTNET
    ? "Developer guide for GateKeeper on Kaspa testnet-10: paid L1 intelligence API, smart router, public health feed, spend caps, and MCP setup."
    : "Developer guide for GateKeeper on Kaspa mainnet: paid L1 intelligence API, smart router, public health feed, spend caps, and MCP setup.", path: "/docs/gatekeeper" });

const HEALTH_SAMPLE = `{
  "status": "healthy",
  "network": "${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}",
  "updated_at": "2026-12-11T08:00:00Z",
  "canary_interval_seconds": 60,
  "uptime_24h_pct": 99.85,
  "spend_today_sompi": 240000000,
  "daily_cap_sompi": 1000000000,
  "last_24h_runs": 1440,
  "checks": [
    {
      "target": "/p/gatekeeper/l1/network",
      "kind": "l1",
      "ok": true,
      "latency_ms": 142,
      "status_code": 200,
      "payment_mode": "on_chain",
      "amount_sompi": 60000000,
      "checked_at": "2026-12-11T07:59:30Z",
      "error": null
    }
  ]
}`;

export default function GateKeeperDocsPage() {
  const baseUrl = GATEWAY_PUBLIC_URL;

  const curlL1 = `# Challenge a paid L1 endpoint (returns HTTP 402 with exact KAS terms)
curl -i "${baseUrl}/p/gatekeeper/l1/network"
curl -i "${baseUrl}/p/gatekeeper/l1/fees"
curl -i "${baseUrl}/p/gatekeeper/l1/address/${IS_TESTNET ? "kaspatest:" : "kaspa:"}qq..."
curl -i "${baseUrl}/p/gatekeeper/l1/tx/<64-char-tx-id>"`;

  const pyL1 = `from kasgate_client import KasGateClient

async with KasGateClient(PRIVATE_KEY_HEX) as client:
    network = await client.get("${baseUrl}/p/gatekeeper/l1/network")
    fees = await client.get("${baseUrl}/p/gatekeeper/l1/fees")
    addr = await client.get("${baseUrl}/p/gatekeeper/l1/address/${IS_TESTNET ? "kaspatest:" : "kaspa:"}qq...")
    tx = await client.get("${baseUrl}/p/gatekeeper/l1/tx/<64-char-tx-id>")
    print(network.json(), fees.json())`;

  const jsL1 = `import { KasGateClient } from "kasgate-client";

const client = new KasGateClient(key, { network: "${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}" });
const response = await client.get("${baseUrl}/p/gatekeeper/l1/network");
console.log(response.status, await response.json());`;

  const routeSnippet = `curl -sS -X POST "${baseUrl}/p/gatekeeper/route" \\
  -H "Content-Type: application/json" \\
  -d '{
    "method": "GET",
    "path": "/v1/fees/estimate",
    "purpose": "fee_check",
    "max_spend_sompi": 100000000
  }'`;

  const healthCurl = `# Relative to the web app origin:
curl -sS "http://localhost:3000/api/gatekeeper/health"`;

  const mcpConfig = `{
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
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">GateKeeper</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        GateKeeper is KasGate&apos;s native Kaspa {IS_TESTNET ? "testnet-10" : "mainnet"} AI agent. It combines a paid L1 intelligence API, an autonomous smart router, and a 24/7
        public canary with live health reporting.{IS_TESTNET ? " Payments use free testnet KAS, not real money." : ""}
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
        GateKeeper exposes four read-only Kaspa {IS_TESTNET ? "testnet-10" : "mainnet"} endpoints behind standard HTTP 402 pay-per-call terms:
      </p>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          <code className="break-all font-mono text-zinc-300">GET /p/gatekeeper/l1/network</code> — live virtual DAA score, blue score, block and
          header counts, difficulty, mempool size, and sync state.
        </li>
        <li>
          <code className="break-all font-mono text-zinc-300">GET /p/gatekeeper/l1/fees</code> — current priority, normal, and low fee-rate
          estimates plus estimated standard transaction fee in sompi.
        </li>
        <li>
          <code className="break-all font-mono text-zinc-300">GET /p/gatekeeper/l1/address/&#123;address&#125;</code> — balance in sompi and UTXO
          count for a checksummed <code className="font-mono text-zinc-300">{IS_TESTNET ? "kaspatest:" : "kaspa:"}</code> address.
        </li>
        <li>
          <code className="break-all font-mono text-zinc-300">GET /p/gatekeeper/l1/tx/&#123;tx_id&#125;</code> — acceptance status, block time,
          input/output counts, and total output sompi for a 64-char {IS_TESTNET ? "testnet-10" : "mainnet"} transaction ID.
        </li>
      </ul>
      <div className="mt-4 space-y-3">
        <CodeBlock title="curl · inspect 402 terms" code={networkSample(curlL1)} />
        <CodeBlock title="python · kasgate_client" code={networkSample(pyL1)} />
        <CodeBlock title="javascript · kasgate-client" code={networkSample(jsL1)} />
      </div>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Machine Payments Protocol</h2>
      <p className="mt-3 text-sm text-zinc-400">
        GateKeeper also accepts the Machine Payments Protocol with <code className="font-mono text-zinc-300">method=&quot;kaspa&quot;</code>. The same
        HTTP 402 response adds <code className="font-mono text-zinc-300">WWW-Authenticate: Payment</code> challenges next to the existing{" "}
        <code className="font-mono text-zinc-300">x402</code> and <code className="font-mono text-zinc-300">k402</code> challenges. Clients retry with{" "}
        <code className="font-mono text-zinc-300">Authorization: Payment</code> and receive a{" "}
        <code className="font-mono text-zinc-300">Payment-Receipt</code> on success. See the{" "}
        <Link href="/docs/mpp" className="text-kas-400 hover:underline">
          Machine Payments Protocol guide
        </Link>
        .
      </p>

      <section id="no-answer-no-charge" aria-labelledby="no-answer-no-charge-heading" className="mt-10 min-w-0 scroll-mt-24" data-docs-no-answer-no-charge="">
        <h2 id="no-answer-no-charge-heading" className="text-xl font-medium text-zinc-100">
          No answer, no charge
        </h2>
        <p className="mt-3 text-sm text-zinc-400">
          If a paid call does not get an answer from the upstream API, you should not be left paying for nothing. What happens next depends on how the call was paid.
        </p>

        <h3 className="mt-6 text-base font-medium text-zinc-200">Prepaid sessions</h3>
        <p className="mt-2 text-sm text-zinc-400">
          This covers prepaid sessions, including Machine Payments Protocol calls with{" "}
          <code className="font-mono text-zinc-300">intent=&quot;session&quot;</code>. If the upstream API returns HTTP{" "}
          <code className="font-mono text-zinc-300">5xx</code>, times out, or fails to respond (<code className="font-mono text-zinc-300">502</code> or a
          connection error), the gateway automatically refunds the full call debit back to your prepaid balance. The prepaid receipt in the{" "}
          <code className="font-mono text-zinc-300">X-KasGate-Prepaid-Receipt</code> header then shows{" "}
          <code className="font-mono text-zinc-300">status: &quot;refunded&quot;</code>. Even if a worker stops mid request before recording the upstream
          status, a background sweeper restores the held debit automatically (default 15 minute window). Nothing touches the chain.
        </p>

        <h3 className="mt-6 text-base font-medium text-zinc-200">Direct on chain per call payments</h3>
        <p className="mt-2 text-sm text-zinc-400">
          This covers direct on chain per call payments with <code className="font-mono text-zinc-300">kaspa-exact-v2</code> and Machine Payments
          Protocol calls with <code className="font-mono text-zinc-300">intent=&quot;charge&quot;</code>. Kaspa Layer 1 payments settle straight to the seller
          before the upstream API is called, and KasGate never holds custody, so an on chain transaction cannot be reversed. Instead, when the
          upstream returns HTTP <code className="font-mono text-zinc-300">5xx</code> or fails to respond:
        </p>
        <ol className="mt-3 list-decimal space-y-2 pl-5 text-sm text-zinc-400">
          <li>
            <span className="text-zinc-200">Free retries on the same payment.</span> Resend the same transaction ID for up to 3 total attempts within
            10 minutes without paying again. This applies to every direct on chain payment, including{" "}
            <code className="font-mono text-zinc-300">k402</code> payments and Machine Payments Protocol{" "}
            <code className="font-mono text-zinc-300">intent=&quot;charge&quot;</code> payments submitted as{" "}
            <code className="font-mono text-zinc-300">txid</code> only.
          </li>
          <li>
            <span className="text-zinc-200">Automatic prepaid credit.</span> If the call still fails after the retries are used up, the seller share of
            that payment is automatically credited to your prepaid balance with that seller, and the failing response carries the{" "}
            <code className="font-mono text-zinc-300">X-KasGate-Credit</code> header. If the 10 minute retry window closes first, the background sweep
            applies the credit automatically after the window plus a short grace period. Credits apply only to{" "}
            <code className="font-mono text-zinc-300">x402</code> (<code className="font-mono text-zinc-300">kaspa-exact-v2</code>) payments and signed{" "}
            <code className="font-mono text-zinc-300">rawTx</code> Machine Payments Protocol{" "}
            <code className="font-mono text-zinc-300">intent=&quot;charge&quot;</code> payments with a proven P2PK Schnorr payer key, and only when the seller
            has failed delivery credits enabled (on by default; sellers can opt out, and can also opt out of timeout credits specifically).{" "}
            <code className="font-mono text-zinc-300">k402</code> payments and Machine Payments Protocol{" "}
            <code className="font-mono text-zinc-300">intent=&quot;charge&quot;</code> payments submitted as{" "}
            <code className="font-mono text-zinc-300">txid</code> only do not get automatic prepaid credit, because they do not prove a P2PK Schnorr payer
            key. The small protocol treasury fee is not reversed.
          </li>
        </ol>

        <h3 className="mt-6 text-base font-medium text-zinc-200">What counts as an answer</h3>
        <p className="mt-2 text-sm text-zinc-400">
          Upstream <code className="font-mono text-zinc-300">4xx</code> responses, such as <code className="font-mono text-zinc-300">400</code> or{" "}
          <code className="font-mono text-zinc-300">404</code> from the API itself, count as a delivered answer and are not refunded. Oversized upstream
          bodies that the proxy refuses because of its size limit are not credited on direct Layer 1 payments. Prepaid calls do refund them.
        </p>
      </section>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Smart router</h2>
      <p className="mt-3 text-sm text-zinc-400">
        <code className="break-all font-mono text-zinc-300">POST /p/gatekeeper/route</code> accepts a{" "}
        <code className="font-mono text-zinc-300">RouteRequest</code> (<code className="font-mono text-zinc-300">method</code>,{" "}
        <code className="font-mono text-zinc-300">path</code>, optional <code className="font-mono text-zinc-300">body</code> for non-GET calls,{" "}
        <code className="font-mono text-zinc-300">purpose</code>, and optional <code className="font-mono text-zinc-300">max_spend_sompi</code>,
        which can only lower the per-call cap). The router ranks healthy {IS_TESTNET ? "testnet-10" : "mainnet"} providers by cheapest usable payment mode (
        <code className="font-mono text-zinc-300">channel_voucher</code>, <code className="font-mono text-zinc-300">prepaid</code>, then{" "}
        <code className="font-mono text-zinc-300">on_chain</code>) and latency, and returns a verified{" "}
        <code className="font-mono text-zinc-300">RouteResult</code> (<code className="font-mono text-zinc-300">provider_url</code>,{" "}
        <code className="font-mono text-zinc-300">payment_mode</code>, <code className="font-mono text-zinc-300">amount_sompi</code>,{" "}
        <code className="font-mono text-zinc-300">latency_ms</code>, <code className="font-mono text-zinc-300">response_sha256</code>, and{" "}
        <code className="font-mono text-zinc-300">data</code>).
      </p>
      <div className="mt-4">
        <CodeBlock title="curl · smart router" code={networkSample(routeSnippet)} />
      </div>

      <section id="fees" aria-labelledby="fees-heading" className="mt-10 min-w-0 scroll-mt-24" data-docs-gatekeeper-fees="">
        <h2 id="fees-heading" className="text-xl font-medium text-zinc-100">
          Fees
        </h2>
        <p className="mt-3 text-sm text-zinc-400">
          The platform fee for a paid call is <span className="text-zinc-200">max(ceil(1% of the price), 0.2 KAS)</span>, rounded up to a whole sompi. The 0.2 KAS minimum
          exists because it is the practical minimum size of a separate fee output on L1. With <code className="font-mono text-zinc-300">kaspa-exact-v1</code> the fee is
          included in <code className="font-mono text-zinc-300">amount</code> and paid in one transaction: output 0 to the owner, output 1 to the treasury. With k402{" "}
          <code className="font-mono text-zinc-300">kaspa-utxo</code>, the price is <code className="font-mono text-zinc-300">amount_sompi</code> plus{" "}
          <code className="font-mono text-zinc-300">facilitator_fee</code>. The <code className="font-mono text-zinc-300">exact</code> scheme carries no platform fee. A 0.6 KAS
          call sends 0.4 KAS to the owner and 0.2 KAS as the fee. Kaspa network fees are passed on at cost. These are the Mainnet rules, and Testnet matches them when
          requests send <code className="font-mono text-zinc-300">X-KasGate-Fee-Version: 2</code>. See the{" "}
          <Link href="/legal/fees#gatekeeper" className="text-kas-400 hover:underline">
            Fee Disclosure
          </Link>
          .
        </p>
        <p className="mt-3 text-sm text-zinc-400">{gatekeeperPaymentLine(IS_TESTNET)}</p>
        <p className="mt-3 text-sm text-zinc-400" data-prepaid-credit-fees="">
          {PREPAID_CREDIT_FEE_LINE}
        </p>
      </section>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Public health feed</h2>
      <p className="mt-3 text-sm text-zinc-400">
        The public canary probes {IS_TESTNET ? "testnet-10" : "mainnet"} endpoints continuously and publishes a JSON snapshot at{" "}
        <code className="break-all font-mono text-zinc-300">GET /api/gatekeeper/health</code>. When the upstream feed is unavailable, the route
        returns a clean <code className="font-mono text-zinc-300">status: &quot;offline&quot;</code> payload so dashboards and monitors degrade
        gracefully.
      </p>
      <div className="mt-4 space-y-3">
        <CodeBlock title="curl · public health feed" code={networkSample(healthCurl)} />
        <CodeBlock title="json · PublicHealthFeed contract" code={networkSample(HEALTH_SAMPLE)} />
      </div>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Spend caps</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Canary probes and router calls operate under hard spend caps denominated in sompi (1 KAS = 100,000,000 sompi), configured on the GateKeeper
        service with <code className="font-mono text-zinc-300">GATEKEEPER_MAX_DAILY_SOMPI</code> (and per-call caps). The health feed reports both{" "}
        <code className="font-mono text-zinc-300">spend_today_sompi</code> and{" "}
        <code className="font-mono text-zinc-300">daily_cap_sompi</code>. Once daily spend reaches the cap, paid probes pause until the next UTC day.
        On the MCP server side, local buyer spending is bounded separately by{" "}
        <code className="font-mono text-zinc-300">KASGATE_SESSION_BUDGET_KAS</code>.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">MCP setup</h2>
      <p className="mt-3 text-sm text-zinc-400">
        GateKeeper exposes six Model Context Protocol tools on <code className="font-mono text-zinc-300">{IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}</code> through{" "}
        <code className="font-mono text-zinc-300">kasgate-mcp</code> (configured via environment variables; no CLI flags):
      </p>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          <code className="font-mono text-zinc-300">gatekeeper_network_status</code> — {IS_TESTNET ? "testnet-10" : "mainnet"} DAA score, blue score, mempool size, and sync
          state.
        </li>
        <li>
          <code className="font-mono text-zinc-300">gatekeeper_fee_estimate</code> — current {IS_TESTNET ? "testnet-10" : "mainnet"} priority, normal, and low fee-rate
          estimates.
        </li>
        <li>
          <code className="font-mono text-zinc-300">gatekeeper_address_summary</code> — balance in sompi and UTXO count for a checksummed{" "}
          <code className="font-mono text-zinc-300">{IS_TESTNET ? "kaspatest:" : "kaspa:"}</code> address.
        </li>
        <li>
          <code className="font-mono text-zinc-300">gatekeeper_tx_summary</code> — acceptance status, block time, and input/output totals for a
          transaction ID.
        </li>
        <li>
          <code className="font-mono text-zinc-300">gatekeeper_health</code> — GateKeeper service health, router candidates, and spend guard state.
        </li>
        <li>
          <code className="font-mono text-zinc-300">gatekeeper_route</code> — route a request (<code className="font-mono text-zinc-300">method</code>,{" "}
          <code className="font-mono text-zinc-300">path</code>, <code className="font-mono text-zinc-300">body</code>,{" "}
          <code className="font-mono text-zinc-300">max_spend_sompi</code>) and return a verified <code className="font-mono text-zinc-300">RouteResult</code>.
        </li>
      </ul>
      <div className="mt-4">
        <CodeBlock title={IS_TESTNET ? "mcp client config (testnet-10)" : "mcp client config (mainnet)"} code={networkSample(mcpConfig)} />
      </div>

      <GuidedStoreSetupDocsNote platform="gatekeeper" className="mt-10" />

      <p className="mt-10 flex flex-wrap gap-4 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs/mpp" className="text-kas-400 hover:underline">
          Machine Payments Protocol
        </Link>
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

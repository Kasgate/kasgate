import type { Metadata } from "next";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { McpOneLineSetup } from "@/components/mcp-one-line-setup";
import { TrustGuarantees } from "@/components/trust-guarantees";
import { GATEWAY_PUBLIC_URL, IS_TESTNET } from "@/lib/config";
import { MAINNET_GATEWAY_URL, TESTNET_GATEWAY_URL, pageMetadata } from "@/lib/seo";
import { MCP_CLAUDE_CODE_INSTALL, MCP_GENERIC_INSTALL } from "@/lib/agent-budgets";

export const metadata: Metadata = pageMetadata({
  title: "Scoped Agent Budgets and MCP Onboarding",
  description:
    "Scoped agent budget keys with per call, daily, and total spend caps, endpoint allowlists, expiry, and instant revoke, plus one line MCP onboarding for Claude Code, Cursor, and any MCP client.",
  path: "/docs/agent-budgets",
});

const ENDPOINTS = [
  {
    method: "GET",
    path: "/api/agent-budgets/keys",
    summary: "List your budget keys with caps, spend so far, allowlist, expiry, and status. The plaintext key is never returned again.",
  },
  {
    method: "POST",
    path: "/api/agent-budgets/keys",
    summary: "Create a budget key. Returns the one time plaintext kgb_ key plus the key record.",
  },
  {
    method: "POST",
    path: "/api/agent-budgets/keys/{key_id}/revoke",
    summary: "Revoke a budget key instantly. Revoked keys can no longer pay for calls.",
  },
] as const;

const GATEWAY = GATEWAY_PUBLIC_URL.startsWith("http://localhost")
  ? IS_TESTNET
    ? TESTNET_GATEWAY_URL
    : MAINNET_GATEWAY_URL
  : GATEWAY_PUBLIC_URL;

const CREATE_EXAMPLE = [
  "curl -sS -X POST " + GATEWAY + "/api/agent-budgets/keys \\",
  '  -H "Authorization: Bearer kg_your_merchant_api_key" \\',
  '  -H "Content-Type: application/json" \\',
  '  -d \'{"label":"Research agent","max_per_call_sompi":50000000,"daily_limit_sompi":500000000,"total_limit_sompi":5000000000,"allowed_endpoint_slugs":["kaspa-utxos"]}\'',
].join("\n");

const LIST_EXAMPLE = [
  "curl -sS " + GATEWAY + "/api/agent-budgets/keys \\",
  '  -H "Authorization: Bearer kg_your_merchant_api_key"',
].join("\n");

const REVOKE_EXAMPLE = [
  "curl -sS -X POST " + GATEWAY + "/api/agent-budgets/keys/{key_id}/revoke \\",
  '  -H "Authorization: Bearer kg_your_merchant_api_key"',
].join("\n");

const ENV_EXAMPLE = [
  "export KASGATE_AGENT_BUDGET_KEY=kgb_your_key_here",
  "export KASGATE_MAX_PER_CALL_KAS=0.5",
  "export KASGATE_DAILY_LIMIT_KAS=5",
].join("\n");

export default function AgentBudgetsDocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <p className="text-xs text-zinc-500">
        <Link href="/docs" className="hover:text-zinc-300">
          Docs
        </Link>{" "}
        / Agent Budgets
      </p>

      <div className="mt-3 flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Agent Budgets and One Line MCP Onboarding</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet 10</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet</span>
        )}
      </div>

      <p className="mt-4 text-zinc-400">
        Scoped agent budget keys give autonomous agents and MCP clients a capped spending budget. Create and revoke them from the{" "}
        <Link href="/dashboard?tab=agent-budgets" className="text-kas-400 hover:underline">
          dashboard Agent Budgets tab
        </Link>
        , and connect an MCP client with one line.
      </p>

      <section id="mcp-setup" className="mt-10 space-y-4">
        <h2 className="text-xl font-semibold text-zinc-100">One line MCP onboarding</h2>
        <McpOneLineSetup showDocsLink={false} />
        <CodeBlock title="Claude Code" code={MCP_CLAUDE_CODE_INSTALL} />
        <CodeBlock title="Cursor or any MCP client" code={MCP_GENERIC_INSTALL} />
        <p className="text-sm text-zinc-400">
          On first run the local wallet is set up automatically in <code className="font-mono text-zinc-200">~/.kasgate/</code> with strict{" "}
          <code className="font-mono text-zinc-200">0600</code> permissions, and your private key never leaves your machine. See the{" "}
          <Link href="/docs/mcp" className="text-kas-400 hover:underline">
            MCP server and agent wallet guide
          </Link>{" "}
          for client configuration.
        </p>
      </section>

      <section id="budget-keys" className="mt-10 space-y-4">
        <h2 className="text-xl font-semibold text-zinc-100">Scoped agent budget keys</h2>
        <p className="text-sm text-zinc-400">
          A budget key starts with <code className="font-mono text-zinc-200">kgb_</code> and is shown only once, right after it is created. Store it safely. Later listings show only the key prefix.
        </p>
        <ul className="list-disc space-y-2 pl-5 text-sm text-zinc-400">
          <li>
            <span className="font-medium text-zinc-200">Per call cap:</span> the most a single paid call can spend.
          </li>
          <li>
            <span className="font-medium text-zinc-200">Daily limit:</span> the most the key can spend in one day.
          </li>
          <li>
            <span className="font-medium text-zinc-200">Total limit:</span> the most the key can spend over its lifetime.
          </li>
          <li>
            <span className="font-medium text-zinc-200">Endpoint allowlist:</span> optionally restrict the key to specific directory endpoint slugs. Leave it empty to allow all endpoints.
          </li>
          <li>
            <span className="font-medium text-zinc-200">Expiry:</span> optionally set a date and time after which the key stops working.
          </li>
          <li>
            <span className="font-medium text-zinc-200">Instant revoke:</span> revoke a key in one click from the dashboard.
          </li>
        </ul>
        <p className="text-sm text-zinc-400">
          A scoped agent key draws from the merchant owner&apos;s prepaid balance with that endpoint&apos;s seller.
        </p>
        <p className="text-sm text-zinc-400">
          Caps must satisfy per call cap at most daily limit, and daily limit at most total limit. The dashboard accepts amounts in KAS and converts them exactly to sompi, where 1 KAS equals 100,000,000 sompi.
        </p>
      </section>

      <section id="api" className="mt-10 space-y-4">
        <h2 className="text-xl font-semibold text-zinc-100">API endpoints</h2>
        <p className="text-sm text-zinc-400">
          These routes are served by the {IS_TESTNET ? "Testnet 10" : "Mainnet"} gateway at{" "}
          <code className="break-all font-mono text-zinc-200">{GATEWAY}</code>. Authenticate with your merchant API key as a bearer token in the{" "}
          <code className="font-mono text-zinc-200">Authorization</code> header. The dashboard calls the same routes through your signed in session.
        </p>
        <div className="space-y-3">
          {ENDPOINTS.map((e) => (
            <div key={e.method + e.path} className="card min-w-0 p-4">
              <p className="flex min-w-0 flex-wrap items-center gap-2 font-mono text-xs">
                <span className="badge border-kas-800 bg-kas-900/30 text-kas-300">{e.method}</span>
                <code className="break-all text-zinc-200">{e.path}</code>
              </p>
              <p className="mt-2 text-sm text-zinc-400">{e.summary}</p>
            </div>
          ))}
        </div>
        <p className="text-sm text-zinc-400">
          The create body takes <code className="font-mono text-zinc-200">label</code>, <code className="font-mono text-zinc-200">max_per_call_sompi</code>,{" "}
          <code className="font-mono text-zinc-200">daily_limit_sompi</code>, <code className="font-mono text-zinc-200">total_limit_sompi</code>, and optionally{" "}
          <code className="font-mono text-zinc-200">allowed_endpoint_slugs</code> and <code className="font-mono text-zinc-200">expires_at</code> as an ISO 8601 timestamp.
        </p>
        <CodeBlock title="create a budget key" code={CREATE_EXAMPLE} />
        <CodeBlock title="list budget keys" code={LIST_EXAMPLE} />
        <CodeBlock title="revoke a budget key" code={REVOKE_EXAMPLE} />
      </section>

      <section id="environment" className="mt-10 space-y-4">
        <h2 className="text-xl font-semibold text-zinc-100">Environment variables</h2>
        <ul className="list-disc space-y-2 pl-5 text-sm text-zinc-400">
          <li>
            <code className="font-mono text-zinc-200">KASGATE_AGENT_BUDGET_KEY</code>: the scoped budget key your agent uses.
          </li>
          <li>
            <code className="font-mono text-zinc-200">KASGATE_MAX_PER_CALL_KAS</code>: a local per call cap in KAS, enforced on your machine.
          </li>
          <li>
            <code className="font-mono text-zinc-200">KASGATE_DAILY_LIMIT_KAS</code>: a local daily cap in KAS, enforced on your machine.
          </li>
        </ul>
        <CodeBlock title="shell" code={ENV_EXAMPLE} />
        <p className="text-sm text-zinc-400">Local caps apply in addition to the caps stored with the key, so the stricter limit wins.</p>
      </section>

      <section id="guarantees" className="mt-10 space-y-4">
        <h2 className="text-xl font-semibold text-zinc-100">Buyer guarantees</h2>
        <TrustGuarantees />
      </section>

      <div className="mt-10 flex flex-wrap items-center justify-between gap-3 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs" className="text-kas-400 hover:underline">
          Back to docs
        </Link>
        <div className="flex flex-wrap gap-4">
          <Link href="/docs/agent-keys" className="text-kas-400 hover:underline">
            Agent sub keys
          </Link>
          <Link href="/dashboard?tab=agent-budgets" className="text-kas-400 hover:underline">
            Open Agent Budgets dashboard
          </Link>
        </div>
      </div>
    </div>
  );
}

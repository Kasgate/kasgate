import type { Metadata } from "next";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { IS_TESTNET } from "@/lib/config";
import {
  AGENT_KEY_LIST_COMMAND,
  AGENT_KEY_REVOKE_COMMAND,
  AGENT_KEY_SERVE_COMMAND,
  LEDGER_EXPORT_COMMANDS,
  agentKeyCreateCommand,
  agentKeyMcpConfig,
} from "@/lib/agent-keys-docs";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({
  title: "Agent sub keys and earn and spend hooks (roadmap)",
  description:
    "Planned scoped agent sub keys for the KasGate MCP server: per call and 24 hour spend limits, expiry, seller allowlists, instant revocation, provenance, and receipt bound earn hooks.",
  path: "/docs/agent-keys",
});

const WHY: { title: string; code: string | null; body: string }[] = [
  {
    title: "Separate from your treasury wallet",
    code: null,
    body: "Each agent gets its own limited key instead of the owner treasury key. An agent never needs the main wallet key to pay for calls.",
  },
  {
    title: "Per call ceiling",
    code: "--max-per-payment",
    body: "The most KAS an agent key may pay for a single call. A quote above the ceiling is refused before anything is signed.",
  },
  {
    title: "Rolling 24 hour daily cap",
    code: "--daily-cap",
    body: "The most KAS an agent key may spend in any rolling 24 hour window, tracked per agent.",
  },
  {
    title: "Expiry",
    code: "--expires-in",
    body: "A lifetime such as 7d. After it passes, the agent key stops signing payments automatically.",
  },
  {
    title: "Optional seller allowlist",
    code: "--allowed-slugs",
    body: "Directory slugs the agent key may pay. Calls to any other seller are refused.",
  },
  {
    title: "Instant revocation",
    code: "kasgate-mcp agent-key revoke <id>",
    body: "Revoke one agent key at any time without rotating the treasury key. A revoked key is refused right away.",
  },
  {
    title: "The agent cannot widen its own access",
    code: null,
    body: "Limits are set only by the owner. An agent cannot raise its own caps, extend its expiry, or view the owner treasury private key.",
  },
  {
    title: "Fails closed",
    code: null,
    body: "An expired, revoked, out of scope, or over budget agent key never signs a payment.",
  },
];

export default function AgentKeysDocsPage() {
  const network = IS_TESTNET ? "testnet" : "mainnet";
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Agent sub keys and earn and spend hooks</h1>
        <span className="badge border-zinc-700 bg-zinc-900/60 font-mono text-zinc-300">Roadmap</span>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        A plain English guide to scoped agent sub keys: limited, revocable spending keys that let an owner give each AI agent a budget without
        sharing the treasury wallet. The second half covers receipt bound earn hooks, so agents that sell services are paid only after verified delivery.
      </p>
      <div className="mt-5 rounded-lg border border-amber-800/60 bg-amber-950/20 px-4 py-3 text-sm text-zinc-300" data-agent-keys-status="">
        <span className="font-semibold text-amber-300">Roadmap preview:</span> scoped agent sub keys and earn hooks are planned for after Mainnet
        Beta. They are not available yet on {IS_TESTNET ? "Kaspa testnet-10" : "Kaspa mainnet"}, and the commands on this page describe the planned
        interface. For spending limits that work today, see the{" "}
        <Link href="/docs/mcp" className="text-kas-400 hover:underline">
          MCP server and agent wallet guide
        </Link>
        .
      </div>

      <h2 id="why" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">
        Why agent sub keys
      </h2>
      <p className="mt-3 text-sm text-zinc-400">
        An agent key is separate from the owner treasury wallet and is bounded by a per call ceiling, a rolling 24 hour daily cap, an expiry, and an
        optional seller allowlist. The owner can revoke it instantly without rotating the treasury key.
      </p>
      <ul className="mt-4 grid gap-3 sm:grid-cols-2">
        {WHY.map((item) => (
          <li key={item.title} className="card min-w-0 p-4">
            <p className="text-sm font-semibold text-zinc-100">{item.title}</p>
            {item.code ? <code className="mt-1 block break-all font-mono text-xs text-kas-300">{item.code}</code> : null}
            <p className="mt-2 text-sm text-zinc-400">{item.body}</p>
          </li>
        ))}
      </ul>

      <h2 id="quickstart" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">
        Planned CLI quickstart
      </h2>
      <p className="mt-3 text-sm text-zinc-400">
        Create a scoped agent key for one research bot, list and revoke keys, then start the MCP server with that key.{" "}
        {IS_TESTNET
          ? "This site runs on Kaspa testnet-10, so the commands below use the testnet network."
          : "This site runs on Kaspa mainnet, so the commands below use the mainnet network."}
      </p>
      <div className="mt-4 min-w-0 space-y-4">
        <CodeBlock title="1. create a scoped agent key" code={agentKeyCreateCommand(network)} />
        <CodeBlock title="2. list agent keys" code={AGENT_KEY_LIST_COMMAND} />
        <CodeBlock title="3. revoke an agent key" code={AGENT_KEY_REVOKE_COMMAND} />
        <CodeBlock title="4. start the MCP server with an agent key" code={AGENT_KEY_SERVE_COMMAND} />
      </div>
      <dl className="mt-5 grid gap-3 text-sm sm:grid-cols-[minmax(0,14rem)_1fr]">
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">--label</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">A name for the agent key, so you can tell your agents apart.</dd>
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">--max-per-payment</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">Per call ceiling in KAS.</dd>
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">--daily-cap</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">Rolling 24 hour daily cap in KAS.</dd>
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">--expires-in</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">Lifetime of the agent key, for example 7d for 7 days.</dd>
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">--allowed-slugs</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">Optional comma separated list of directory slugs the agent key may pay.</dd>
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">--network</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">
          <code className="font-mono text-zinc-300">testnet-10</code> or <code className="font-mono text-zinc-300">mainnet</code>.
        </dd>
      </dl>

      <h3 className="mt-8 text-lg font-medium text-zinc-100">MCP config with an agent key</h3>
      <p className="mt-3 text-sm text-zinc-400">
        Add the config to Claude Desktop, Cursor, or a ChatGPT MCP client.{" "}
        <code className="font-mono text-zinc-300">KASGATE_AGENT_KEY_ID</code> selects the agent key, and{" "}
        <code className="font-mono text-zinc-300">KASGATE_NETWORK</code> is{" "}
        <code className="font-mono text-zinc-300">{IS_TESTNET ? "testnet-10" : "mainnet"}</code> on this site.
      </p>
      <div className="mt-4 min-w-0">
        <CodeBlock title="MCP client config" code={agentKeyMcpConfig(network)} />
      </div>

      <h2 id="provenance" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">
        Provenance with <code className="font-mono">X-KasGate-Agent-Sig</code>
      </h2>
      <p className="mt-3 text-sm text-zinc-400">
        The owner signs a delegation attestation that ties an agent key to the owner. Each request made with that agent key can then carry a per
        request BIP 340 provenance signature in the <code className="font-mono text-zinc-300">X-KasGate-Agent-Sig</code> header. Sellers and auditors
        can verify which agent key authorized a call and which owner delegated it, and tampered or mismatched signatures are rejected.
      </p>

      <h2 id="earn-hooks" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">
        Receipt bound earn hooks and accounting export
      </h2>
      <p className="mt-3 text-sm text-zinc-400">
        Agents both spend and earn. With earn hooks, an agent or worker that sells a service is marked as paid only after a matching signed{" "}
        <code className="font-mono text-zinc-300">kasgate-receipt-v1</code> receipt whose{" "}
        <code className="font-mono text-zinc-300">response_sha256</code> matches the delivered response. Payment is tied to verified delivery, and
        mismatched hashes, replayed receipts, or wrong destinations are refused. Earnings settle directly to the owner KAS address or a KasGate Pay
        destination chosen by the owner. KasGate holds no funds.
      </p>
      <p className="mt-3 text-sm text-zinc-400">
        The earn and spend ledger gives a per agent view of spending and earnings, and can be exported for accounting as CSV or JSON:
      </p>
      <div className="mt-4 min-w-0">
        <CodeBlock title="export the ledger" code={LEDGER_EXPORT_COMMANDS} />
      </div>

      <p className="mt-10 flex flex-wrap gap-4 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs/mcp" className="text-kas-400 hover:underline">
          MCP server and agent wallet
        </Link>
        <Link href="/directory" className="text-kas-400 hover:underline">
          API directory
        </Link>
        <Link href="/sell" className="text-kas-400 hover:underline">
          List your API
        </Link>
        <Link href="/docs" className="text-kas-400 hover:underline">
          All docs
        </Link>
      </p>
    </div>
  );
}

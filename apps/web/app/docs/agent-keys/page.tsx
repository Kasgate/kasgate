import type { Metadata } from "next";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { IS_TESTNET } from "@/lib/config";
import {
  AGENT_KEY_CREATE_COMMAND,
  AGENT_KEY_LIST_COMMAND,
  AGENT_KEY_REVOKE_COMMAND,
  AGENT_KEY_SERVE_COMMAND,
  EARN_COMMANDS,
  LEDGER_EXPORT_COMMANDS,
  agentKeyMcpConfig,
  ownerWalletInitCommand,
} from "@/lib/agent-keys-docs";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({
  title: "Agent sub keys and earn and spend hooks",
  description:
    "Scoped, revocable agent sub keys in the KasGate MCP server: per call and 24 hour spend limits, expiry, seller allowlists, BIP 340 provenance, and receipt bound earn hooks with a ledger export.",
  path: "/docs/agent-keys",
});

const WHY: { title: string; code: string | null; body: string }[] = [
  {
    title: "Separate from your treasury wallet",
    code: null,
    body: "Each agent gets its own sub key, signed by your owner treasury wallet. When the MCP server runs with an agent sub key, it loads only that sub key and never reads the treasury wallet file.",
  },
  {
    title: "Per call ceiling",
    code: "--max-per-payment",
    body: "The most KAS an agent sub key may pay for a single call. A quote above the ceiling is refused before anything is signed.",
  },
  {
    title: "Rolling 24 hour daily cap",
    code: "--daily-cap",
    body: "The most KAS an agent sub key may spend in any rolling 24 hour window, tracked per agent.",
  },
  {
    title: "Expiry",
    code: "--expires-in",
    body: "A lifetime such as 7d. After it passes, the agent sub key stops signing payments.",
  },
  {
    title: "Optional seller allowlist and tags",
    code: "--allowed-slugs, --tags",
    body: "Directory slugs the agent sub key may pay, and optional Kaspa node tags. Calls outside the scope are refused.",
  },
  {
    title: "Instant revocation",
    code: "kasgate-mcp agent-key revoke <agent-key-id>",
    body: "Revoke one agent sub key at any time without rotating the treasury key. Revocations take effect immediately across running processes, before signing.",
  },
  {
    title: "The agent cannot widen its own access",
    code: null,
    body: "Limits are signed by the owner. An agent cannot raise its own caps, create or revoke keys, or view the owner treasury private key. Environment variables can only narrow the signed limits, never widen them.",
  },
  {
    title: "Fails closed",
    code: null,
    body: "A revoked, expired, out of scope, or over budget agent sub key never signs a payment.",
  },
];

export default function AgentKeysDocsPage() {
  const network = IS_TESTNET ? "testnet" : "mainnet";
  const networkId = IS_TESTNET ? "testnet-10" : "mainnet";
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Agent sub keys and earn and spend hooks</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        The KasGate MCP server (<code className="font-mono text-zinc-300">@kasgate/mcp-server</code>) includes scoped, revocable agent sub keys:
        limited spending keys that let an owner give each agent built on AI a budget without sharing the treasury wallet. It also includes receipt bound earn
        hooks, so agents that sell services are paid only after verified delivery, and a unified earn and spend ledger you can export for accounting.
      </p>

      <h2 id="why" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">
        Why agent sub keys
      </h2>
      <p className="mt-3 text-sm text-zinc-400">
        An agent sub key is separate from the owner treasury wallet and is bounded by a per call ceiling, a rolling 24 hour daily cap, an expiry, and
        an optional seller allowlist. The owner can revoke it instantly without rotating the treasury key.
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
        CLI quickstart
      </h2>
      <p className="mt-3 text-sm text-zinc-400">
        First make sure the owner wallet exists on the right network. Then create a scoped agent sub key for one research bot, list and revoke keys,
        and start the MCP server with that sub key.{" "}
        {IS_TESTNET
          ? "This site runs on Kaspa testnet-10, so set up the owner wallet on testnet-10."
          : "This site runs on Kaspa mainnet, so set up the owner wallet on mainnet."}{" "}
        <code className="font-mono text-zinc-300">agent-key create</code> has no network flag: the new sub key inherits the network of the owner
        wallet.
      </p>
      <div className="mt-4 min-w-0 space-y-4">
        <CodeBlock title="0. set up the owner wallet" code={ownerWalletInitCommand(network)} />
        <CodeBlock title="1. create a scoped agent sub key" code={AGENT_KEY_CREATE_COMMAND} />
        <CodeBlock title="2. list agent sub keys" code={AGENT_KEY_LIST_COMMAND} />
        <CodeBlock title="3. revoke an agent sub key" code={AGENT_KEY_REVOKE_COMMAND} />
        <CodeBlock title="4. start the MCP server with an agent sub key" code={AGENT_KEY_SERVE_COMMAND} />
      </div>
      <dl className="mt-5 grid gap-3 text-sm sm:grid-cols-[minmax(0,14rem)_1fr]">
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">--label</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">A name for the agent sub key, so you can tell your agents apart.</dd>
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
        <dd className="min-w-0 text-zinc-400">Lifetime of the agent sub key, for example 7d for 7 days.</dd>
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">--allowed-slugs</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">Optional comma separated list of directory slugs the agent sub key may pay.</dd>
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">--tags</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">Optional comma separated list of Kaspa node tags.</dd>
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">--network</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">
          Used by <code className="font-mono text-zinc-300">init</code>: <code className="font-mono text-zinc-300">testnet-10</code> or{" "}
          <code className="font-mono text-zinc-300">mainnet</code>.
        </dd>
      </dl>

      <h3 className="mt-8 text-lg font-medium text-zinc-100">MCP config with an agent sub key</h3>
      <p className="mt-3 text-sm text-zinc-400">
        Add the config to Claude Desktop, Cursor, or a ChatGPT MCP client. The server runs with the sub key named by{" "}
        <code className="font-mono text-zinc-300">KASGATE_AGENT_KEY_ID</code>, or by{" "}
        <code className="font-mono text-zinc-300">KASGATE_AGENT_KEY_PATH</code> if you point it at a sub key file instead.{" "}
        <code className="font-mono text-zinc-300">KASGATE_NETWORK</code> is{" "}
        <code className="font-mono text-zinc-300">{networkId}</code> on this site.
      </p>
      <div className="mt-4 min-w-0">
        <CodeBlock title="MCP client config" code={agentKeyMcpConfig(network)} />
      </div>

      <h2 id="provenance" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">
        Provenance with <code className="font-mono">X-KasGate-Agent-Sig</code>
      </h2>
      <p className="mt-3 text-sm text-zinc-400">
        When the MCP server runs with an agent sub key, every paid call carries two headers.{" "}
        <code className="font-mono text-zinc-300">X-KasGate-Agent-Attestation</code> is the owner delegation attestation: a BIP 340 signature by the
        owner that ties the agent sub key to the owner, its network, and its limits.{" "}
        <code className="font-mono text-zinc-300">X-KasGate-Agent-Sig</code> is a per request BIP 340 signature by the agent sub key over the request
        method, path, timestamp, and agent public key. Sellers and auditors can verify which agent sub key authorized a call and which owner delegated
        it. Tampered, expired, revoked, or mismatched signatures are rejected.
      </p>

      <h2 id="earn-hooks" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">
        Receipt bound earn hooks and accounting export
      </h2>
      <p className="mt-3 text-sm text-zinc-400">
        Agents both spend and earn. With <code className="font-mono text-zinc-300">earn record</code>, a gateway signed{" "}
        <code className="font-mono text-zinc-300">kasgate-receipt-v1</code> delivery receipt is verified against the gateway public key and checked
        against the exact <code className="font-mono text-zinc-300">response_sha256</code> of the delivered response and the expected KAS or KasGate
        Pay payout destination. Replayed receipts are refused. Only verified earnings are recorded. Earnings settle directly to the owner KAS address
        or a KasGate Pay destination chosen by the owner. KasGate holds no funds.
      </p>
      <div className="mt-4 min-w-0">
        <CodeBlock title="record and list verified earnings" code={EARN_COMMANDS} />
      </div>
      <p className="mt-4 text-sm text-zinc-400">
        The unified earn and spend ledger gives a per agent view of spending and earnings. Export it for accounting as CSV or JSON, optionally
        filtered to one agent sub key. The read only <code className="font-mono text-zinc-300">agent_ledger_summary</code> MCP tool returns verified
        earnings, spend totals, net KAS balance, and per agent totals, and never changes policy or exposes private keys.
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

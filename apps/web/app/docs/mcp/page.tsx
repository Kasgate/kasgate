import type { Metadata } from "next";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { McpConfigTabs } from "@/components/mcp-config-tabs";
import { IS_TESTNET } from "@/lib/config";
import { AGENT_FRAMEWORK_EXAMPLE_URL, AI_CATALOG_PATH, MCP_SERVER_CARD_PATH } from "@/lib/ai-discovery";
import { pageMetadata, siteUrl } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({
  title: "MCP server and agent wallet",
  description: "Connect Claude Desktop, Cursor, or ChatGPT to KasGate paid APIs with one command, and keep agent spending safe with the KasGate Agent Wallet caps.",
  path: "/docs/mcp",
});

const SAFETY: { title: string; env: string | null; body: string }[] = [
  {
    title: "Per payment cap",
    env: "KASGATE_MAX_PER_PAYMENT_KAS",
    body: "The most KAS the agent wallet will pay for a single call. A payment above this cap is refused before anything is signed.",
  },
  {
    title: "24 hour daily spend cap",
    env: "KASGATE_DAILY_CAP_KAS",
    body: "The most KAS the agent wallet will spend in any rolling 24 hour window. The spend record is saved on your computer, so restarting the MCP server or the AI app does not reset it.",
  },
  {
    title: "Approved seller allowlist",
    env: "KASGATE_ALLOWED_SLUGS",
    body: "A comma separated list of directory slugs the agent may pay. Calls to any other seller are refused.",
  },
  {
    title: "The agent cannot change its own limits",
    env: null,
    body: "Caps and the allowlist come only from your local configuration. The agent cannot raise them, and it cannot view or export the wallet private key.",
  },
];

export default function McpDocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">MCP server and agent wallet</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        Give an agent built on AI a small, capped Kaspa wallet so it can pay for APIs in the{" "}
        <Link href="/directory" className="text-kas-400 hover:underline">
          public directory
        </Link>{" "}
        per call. The KasGate MCP server runs locally on your computer and talks to Claude Desktop, Cursor, or ChatGPT over the Model Context Protocol.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">One command setup</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Run the setup command once to create the local agent wallet and save your spending limits. Then start the server. Needs Node.js 20 or newer.
      </p>
      <div className="mt-4 space-y-4">
        <CodeBlock title="1. create the agent wallet" code={IS_TESTNET ? "npx @kasgate/mcp-server init --network testnet-10" : "npx @kasgate/mcp-server init --network mainnet"} />
        <CodeBlock title="2. start the MCP server" code="npx @kasgate/mcp-server" />
      </div>
      <p className="mt-3 text-sm text-zinc-400">
        {IS_TESTNET
          ? "This site runs on Kaspa testnet-10, so start with free testnet KAS. The config below defaults to testnet."
          : "This site runs on Kaspa mainnet. Start with a small balance and low caps. The config below defaults to mainnet."}
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Copy paste config for your AI app</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Pick your app and network, then copy the config. Replace the example slug in{" "}
        <code className="font-mono text-zinc-300">KASGATE_ALLOWED_SLUGS</code> with the directory slugs you approve.
      </p>
      <div className="mt-4 min-w-0">
        <McpConfigTabs defaultNetwork={IS_TESTNET ? "testnet" : "mainnet"} />
      </div>
      <dl className="mt-5 grid gap-3 text-sm sm:grid-cols-[minmax(0,16rem)_1fr]">
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">KASGATE_NETWORK</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">
          <code className="font-mono text-zinc-300">testnet-10</code> or <code className="font-mono text-zinc-300">mainnet</code>.
        </dd>
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">KASGATE_MAX_PER_PAYMENT_KAS</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">Most KAS allowed for one payment.</dd>
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">KASGATE_DAILY_CAP_KAS</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">Most KAS allowed in a rolling 24 hour window.</dd>
        <dt className="min-w-0">
          <code className="break-all font-mono text-zinc-300">KASGATE_ALLOWED_SLUGS</code>
        </dt>
        <dd className="min-w-0 text-zinc-400">Directory slugs the agent is allowed to pay.</dd>
      </dl>

      <h2 id="agent-wallet-safety" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">
        KasGate Agent Wallet safety
      </h2>
      <p className="mt-3 text-sm text-zinc-400">The agent wallet is built so an agent built on AI can spend only within limits you set yourself.</p>
      <ul className="mt-4 grid gap-3 sm:grid-cols-2">
        {SAFETY.map((item) => (
          <li key={item.title} className="card min-w-0 p-4">
            <p className="text-sm font-semibold text-zinc-100">{item.title}</p>
            {item.env ? <code className="mt-1 block break-all font-mono text-xs text-kas-300">{item.env}</code> : null}
            <p className="mt-2 text-sm text-zinc-400">{item.body}</p>
          </li>
        ))}
      </ul>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Sell to agents built on AI</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Own an API or dataset?{" "}
        <Link href="/sell" className="text-kas-400 hover:underline">
          List your API
        </Link>{" "}
        in 3 steps with no code, and agents using this MCP server can discover and pay for it.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Scoped agent sub keys</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Give each agent built on AI its own sub key, separate from your treasury wallet, with its own limits, expiry, and instant revocation. Read the{" "}
        <Link href="/docs/agent-keys" className="text-kas-400 hover:underline">
          agent sub keys guide
        </Link>
        .
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Agent discovery</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Agents built on AI and MCP clients can discover this server from machine readable files on{" "}
        {IS_TESTNET ? "Kaspa Testnet 10" : "Kaspa Mainnet"}.
      </p>
      <ul className="mt-3 space-y-2 text-sm text-zinc-400">
        <li className="min-w-0">
          AI Catalog:{" "}
          <a href={AI_CATALOG_PATH} className="break-all font-mono text-kas-400 hover:underline">
            {siteUrl() + AI_CATALOG_PATH}
          </a>
        </li>
        <li className="min-w-0">
          MCP server card:{" "}
          <a href={MCP_SERVER_CARD_PATH} className="break-all font-mono text-kas-400 hover:underline">
            {siteUrl() + MCP_SERVER_CARD_PATH}
          </a>
        </li>
        <li className="min-w-0">
          OpenAI Agents SDK and Vercel AI SDK stdio MCP example:{" "}
          <a
            href={AGENT_FRAMEWORK_EXAMPLE_URL}
            target="_blank"
            rel="noopener noreferrer"
            className="break-all font-mono text-kas-400 hover:underline"
          >
            {AGENT_FRAMEWORK_EXAMPLE_URL}
          </a>
        </li>
      </ul>

      <p className="mt-10 flex flex-wrap gap-4 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs/agent-keys" className="text-kas-400 hover:underline">
          Agent sub keys
        </Link>
        <Link href="/directory" className="text-kas-400 hover:underline">
          API directory
        </Link>
        <Link href="/sell" className="text-kas-400 hover:underline">
          List your API
        </Link>
        <Link href="/docs/gatekeeper" className="text-kas-400 hover:underline">
          GateKeeper guide
        </Link>
        <Link href="/docs/mpp" className="text-kas-400 hover:underline">
          Machine Payments Protocol
        </Link>
        <Link href="/docs" className="text-kas-400 hover:underline">
          All docs
        </Link>
      </p>
    </div>
  );
}

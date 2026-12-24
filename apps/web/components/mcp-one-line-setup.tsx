import { Terminal } from "lucide-react";
import Link from "next/link";
import { MCP_CLAUDE_CODE_INSTALL, MCP_GENERIC_INSTALL } from "@/lib/agent-budgets";
import { CopyButton } from "./copy-button";

function Snippet({ title, code, id }: { title: string; code: string; id: string }) {
  return (
    <div className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950/80" data-mcp-snippet={id}>
      <div className="flex min-w-0 items-center justify-between gap-2 border-b border-zinc-800 px-3 py-1.5">
        <span className="min-w-0 truncate text-xs font-medium text-zinc-400">{title}</span>
        <CopyButton value={code} className="!py-1" />
      </div>
      <pre className="max-w-full overflow-x-auto px-3 py-3 text-left font-mono text-[13px] leading-relaxed text-kas-200">
        <code>{code}</code>
      </pre>
    </div>
  );
}

/** One line MCP onboarding block for the homepage and docs. */
export function McpOneLineSetup({ className = "", showDocsLink = true }: { className?: string; showDocsLink?: boolean }) {
  return (
    <div
      className={"card min-w-0 border-[#72b9a8]/35 bg-[linear-gradient(135deg,rgba(114,185,168,0.07),transparent_55%)] p-5 text-left sm:p-6 " + className}
      data-mcp-one-line=""
    >
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <Terminal className="h-4 w-4 text-kas-300" aria-hidden />
        <h3 className="text-base font-semibold text-zinc-50">Connect an MCP client in one line</h3>
      </div>
      <p className="mt-2 text-sm text-zinc-400">
        Add the KasGate MCP server to Claude Code, Cursor, or any MCP client with a single command, then pay for directory APIs per call in KAS.
      </p>
      <div className="mt-4 grid min-w-0 gap-3 md:grid-cols-2">
        <Snippet title="Claude Code" code={MCP_CLAUDE_CODE_INSTALL} id="claude-code" />
        <Snippet title="Cursor or any MCP client" code={MCP_GENERIC_INSTALL} id="generic" />
      </div>
      <p className="mt-3 text-xs leading-relaxed text-zinc-500" data-mcp-wallet-note="">
        On first run the local wallet is set up automatically in <code className="font-mono text-zinc-300">~/.kasgate/</code> with strict{" "}
        <code className="font-mono text-zinc-300">0600</code> permissions, and your private key never leaves your machine.
      </p>
      {showDocsLink ? (
        <p className="mt-2 text-xs text-zinc-500">
          Need spend caps?{" "}
          <Link href="/docs/agent-budgets" className="text-kas-300 hover:underline">
            Read the agent budgets guide
          </Link>
          .
        </p>
      ) : null}
    </div>
  );
}

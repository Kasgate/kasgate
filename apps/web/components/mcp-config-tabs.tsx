"use client";

import { useState } from "react";
import { MCP_CLIENTS, mcpClientConfig, type McpClient, type McpNetwork } from "@/lib/mcp-docs";
import { CopyButton } from "./copy-button";

export function McpConfigTabs({ defaultNetwork }: { defaultNetwork: McpNetwork }) {
  const [client, setClient] = useState<McpClient>("claude");
  const [network, setNetwork] = useState<McpNetwork>(defaultNetwork);
  const active = MCP_CLIENTS.find((c) => c.id === client) ?? MCP_CLIENTS[0]!;
  const config = mcpClientConfig(client, network);

  return (
    <div className="min-w-0 overflow-hidden rounded-lg border border-zinc-800 bg-zinc-950" data-mcp-config="">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-zinc-800 bg-zinc-900/70 px-3 py-2">
        <div className="flex flex-wrap gap-1" role="tablist" aria-label="MCP client">
          {MCP_CLIENTS.map((c) => (
            <button
              key={c.id}
              type="button"
              role="tab"
              aria-selected={client === c.id}
              onClick={() => setClient(c.id)}
              className={`rounded-md px-3 py-1.5 text-xs font-medium ${client === c.id ? "bg-kas-500/20 text-kas-200" : "text-zinc-400 hover:text-zinc-200"}`}
            >
              {c.label}
            </button>
          ))}
        </div>
        <div className="inline-flex rounded-lg border border-zinc-800 bg-zinc-950 p-0.5" role="radiogroup" aria-label="Kaspa network">
          {(["testnet", "mainnet"] as const).map((n) => (
            <button
              key={n}
              type="button"
              role="radio"
              aria-checked={network === n}
              onClick={() => setNetwork(n)}
              className={`rounded-md px-2.5 py-1 text-xs ${network === n ? "bg-kas-500/20 text-kas-200" : "text-zinc-400 hover:text-zinc-200"}`}
            >
              {n === "testnet" ? "Testnet" : "Mainnet"}
            </button>
          ))}
        </div>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
        <p className="min-w-0 text-xs text-zinc-500">
          <code className="font-mono text-zinc-400">{active.file}</code>: {active.where}
        </p>
        <CopyButton value={config} label="Copy config" className="!py-1" />
      </div>
      <pre className="overflow-x-auto border-t border-zinc-800 p-4 font-mono text-[13px] leading-relaxed text-zinc-300" data-mcp-config-body="">
        <code>{config}</code>
      </pre>
    </div>
  );
}

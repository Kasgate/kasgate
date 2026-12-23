"use client";

import { Bot, ExternalLink, Terminal } from "lucide-react";
import { IS_TESTNET } from "@/lib/config";
import { CopyButton } from "./copy-button";

export interface AiAgentsDiscoveryProps {
  siteUrl: string;
  gatewayUrl: string;
  className?: string;
}

/**
 * Reusable "For AI Agents" discovery block shared by / and /docs.
 * Surfaces machine-readable discovery endpoints (/llms.txt, /openapi.json) and a live HTTP 402 curl probe
 * with one-click copy buttons.
 */
export function AiAgentsDiscovery({ siteUrl, gatewayUrl, className = "" }: AiAgentsDiscoveryProps) {
  const cleanSite = siteUrl.replace(/\/+$/, "");
  const cleanGateway = gatewayUrl.replace(/\/+$/, "");

  const llmsUrl = cleanSite + "/llms.txt";
  const openApiUrl = cleanSite + "/openapi.json";
  // Testnet serves the public demo endpoint; the GateKeeper L1 network endpoint is live on mainnet only.
  const live402Path = IS_TESTNET ? "/p/demo-httpbin" : "/p/gatekeeper/l1/network";
  const curl402 = 'curl -i "' + cleanGateway + live402Path + '"';

  const items = [
    {
      id: "llms",
      label: "llms.txt",
      hint: "Plain-text site map, routes, and fee rules for LLM crawlers",
      value: llmsUrl,
      href: "/llms.txt",
      copyLabel: "Copy URL",
    },
    {
      id: "openapi",
      label: "OpenAPI 3.1",
      hint: "Machine-readable schema for client codegen and tool calls",
      value: openApiUrl,
      href: "/openapi.json",
      copyLabel: "Copy URL",
    },
    {
      id: "curl-402",
      label: "Live HTTP 402 endpoint",
      hint: "Inspect live PAYMENT-REQUIRED terms without paying",
      value: curl402,
      href: null,
      copyLabel: "Copy curl",
    },
  ] as const;

  return (
    <section
      aria-labelledby="ai-agents-discovery-heading"
      data-ai-agents-discovery=""
      className={"card min-w-0 p-5 sm:p-6 " + className}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <Bot className="h-5 w-5 flex-none text-kas-400" aria-hidden />
            <h2 id="ai-agents-discovery-heading" className="text-lg font-semibold text-zinc-50">
              For AI Agents
            </h2>
          </div>
          <p className="mt-1 text-sm text-zinc-400">
            Crawlable specs and a live HTTP 402 challenge endpoint so autonomous agents can discover, quote, and pay in one loop.
          </p>
        </div>
        <span className="badge border-kas-800 bg-kas-900/30 font-mono text-xs text-kas-300">
          <Terminal className="mr-1 h-3 w-3" aria-hidden />
          HTTP 402 ready
        </span>
      </div>

      <div className="mt-4 grid gap-3">
        {items.map((item) => (
          <div
            key={item.id}
            data-agent-resource={item.id}
            className="flex min-w-0 flex-col gap-2.5 rounded-lg border border-zinc-800 bg-zinc-950/70 p-3.5 sm:flex-row sm:items-center sm:justify-between"
          >
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs font-semibold uppercase tracking-wide text-zinc-200">{item.label}</span>
                <span className="text-xs text-zinc-500">{item.hint}</span>
              </div>
              <pre className="mt-1.5 max-w-full overflow-x-auto font-mono text-xs text-kas-300">
                <code>{item.value}</code>
              </pre>
            </div>
            <div className="flex flex-none items-center gap-2">
              {item.href ? (
                <a
                  href={item.href}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="btn-secondary min-h-[36px] px-2.5 py-1.5 text-xs"
                >
                  <ExternalLink className="h-3.5 w-3.5" aria-hidden />
                  Open
                </a>
              ) : null}
              <CopyButton value={item.value} label={item.copyLabel} className="min-h-[36px]" />
            </div>
          </div>
        ))}
      </div>
    </section>
  );
}

"use client";

import { networkSample } from "@/lib/network-copy";

import Link from "next/link";
import { useId, useRef, useState, type KeyboardEvent } from "react";
import { CodeBlock } from "./code-block";
import { ANY_LANGUAGE_SNIPPETS, DEFAULT_LANGUAGE_SNIPPET, type LanguageTier } from "@/lib/any-language-snippets";

const TIERS: { tier: LanguageTier; label: string }[] = [
  { tier: 1, label: "Tier 1" },
  { tier: 2, label: "Tier 2" },
];

/** "Works in any language via HTTP 402": tabbed, copyable walkthroughs grouped into Tier 1 and Tier 2. */
export function AnyLanguageTabs({ showLinks = true }: { showLinks?: boolean }) {
  const [active, setActive] = useState(DEFAULT_LANGUAGE_SNIPPET.id);
  const baseId = useId();
  const tabRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const current = ANY_LANGUAGE_SNIPPETS.find((s) => s.id === active) ?? DEFAULT_LANGUAGE_SNIPPET;

  function onKeyDown(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const last = ANY_LANGUAGE_SNIPPETS.length - 1;
    let next: number | null = null;
    if (event.key === "ArrowRight" || event.key === "ArrowDown") next = index === last ? 0 : index + 1;
    else if (event.key === "ArrowLeft" || event.key === "ArrowUp") next = index === 0 ? last : index - 1;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = last;
    if (next === null) return;
    event.preventDefault();
    const id = ANY_LANGUAGE_SNIPPETS[next]?.id;
    if (!id) return;
    setActive(id);
    tabRefs.current[id]?.focus();
  }

  return (
    <div className="min-w-0 space-y-4">
      <div className="space-y-3">
        {TIERS.map(({ tier, label }) => (
          <div key={tier} className="flex min-w-0 flex-col gap-2 sm:flex-row sm:items-center">
            <span id={baseId + "-tier-" + tier} className="w-16 shrink-0 font-mono text-xs uppercase tracking-wide text-zinc-500">
              {label}
            </span>
            <div role="tablist" aria-labelledby={baseId + "-tier-" + tier} aria-orientation="horizontal" className="flex min-w-0 flex-wrap gap-2">
              {ANY_LANGUAGE_SNIPPETS.map((snippet, index) =>
                snippet.tier !== tier ? null : (
                  <button
                    key={snippet.id}
                    ref={(el) => {
                      tabRefs.current[snippet.id] = el;
                    }}
                    type="button"
                    role="tab"
                    id={baseId + "-tab-" + snippet.id}
                    aria-selected={snippet.id === active}
                    aria-controls={baseId + "-panel"}
                    tabIndex={snippet.id === active ? 0 : -1}
                    data-lang={snippet.id}
                    onClick={() => setActive(snippet.id)}
                    onKeyDown={(event) => onKeyDown(event, index)}
                    className={
                      "rounded-full border px-3 py-1 font-mono text-xs transition focus:outline-none focus-visible:ring-2 focus-visible:ring-kas-500 " +
                      (snippet.id === active
                        ? "border-kas-600 bg-kas-900/50 text-kas-200"
                        : "border-zinc-700 bg-zinc-900 text-zinc-400 hover:border-zinc-500 hover:text-zinc-200")
                    }
                  >
                    {snippet.label}
                  </button>
                ),
              )}
            </div>
          </div>
        ))}
      </div>
      <div role="tabpanel" id={baseId + "-panel"} aria-labelledby={baseId + "-tab-" + current.id} className="min-w-0" data-active-lang={current.id}>
        <CodeBlock title={current.title} code={networkSample(current.code)} />
      </div>
      <p className="text-xs text-zinc-500">
        Any HTTP client can speak the 402 flow. <code className="font-mono text-zinc-400">KASGATE_PREPAID</code> is a signed prepaid debit for this one call: minting it takes{" "}
        <code className="font-mono text-zinc-400">POST /v1/prepaid/challenge</code> plus a Kaspa Schnorr signature, either through the Python or JavaScript SDK helper or your
        own Schnorr signer. See{" "}
        <Link href="/docs/any-language#three-ways-to-pay" className="text-kas-300 underline decoration-kas-700 underline-offset-2 hover:text-kas-200">
          three ways to pay
        </Link>{" "}
        and the{" "}
        <Link href="/quickstart#buyers" className="text-kas-300 underline decoration-kas-700 underline-offset-2 hover:text-kas-200">
          SDK helpers
        </Link>
        .
      </p>
      {showLinks ? (
        <p className="flex flex-wrap gap-x-4 gap-y-1 text-sm">
          <Link href="/docs/any-language" className="text-kas-300 underline decoration-kas-700 underline-offset-2 hover:text-kas-200">
            Full guide: any language via HTTP 402
          </Link>
          <a href="/openapi.yaml" className="text-kas-300 underline decoration-kas-700 underline-offset-2 hover:text-kas-200">
            OpenAPI 3.1 (openapi.yaml)
          </a>
        </p>
      ) : null}
    </div>
  );
}

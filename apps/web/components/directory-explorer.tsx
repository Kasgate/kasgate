"use client";

import { Search } from "lucide-react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useEffect, useMemo, useState } from "react";
import { IS_TESTNET } from "@/lib/config";
import { listedPrice, shortAddress } from "@/lib/format";
import { fetchLiveKasUsd, formatUsdEquivalentFromSompi } from "@/lib/kas-usd-price";
import { categoryLabel, categoryMatches, listDirectoryCategories, normalizeCategorySlug } from "@/lib/directory-categories";
import { resolveDirectoryExampleUrl } from "@/lib/directory-example";
import { ROLE_LABELS, parseRole } from "@/lib/node-health";
import { MIN_SCORE_OPTIONS, meetsMinScore, parseMinScore, readReputation } from "@/lib/reputation";
import { AGENT_ROLES, type DirectoryEntry } from "@/lib/types";
import { CopyButton } from "./copy-button";
import { DemoChip } from "./demo-chip";
import { DirectoryPlaygroundTrial } from "./directory-playground-trial";
import { DirectoryTrustBadges } from "./directory-trust-badges";
import { NodeHealthBadge } from "./node-health-badge";
import { ReputationChip } from "./reputation-chip";

function normalizeCategorySlugSafe(raw: unknown): string {
  return normalizeCategorySlug(raw) ?? "";
}

export function DirectoryExplorer({ entries }: { entries: DirectoryEntry[] }) {
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const [query, setQuery] = useState("");
  const [category, setCategory] = useState("all");
  const minScore = parseMinScore(searchParams.get("min_score"));
  const role = parseRole(searchParams.get("role"));
  // Live KAS/USD rate, fetched once; null (loading or unavailable) simply hides the USD equivalents.
  const [liveKasUsd, setLiveKasUsd] = useState<number | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    fetchLiveKasUsd(controller.signal).then((rate) => {
      if (!controller.signal.aborted) setLiveKasUsd(rate);
    });
    return () => controller.abort();
  }, []);

  const hasScoredEntries = useMemo(
    () => entries.some((e) => { const view = readReputation(e.reputation); return view !== null && view.score !== null; }),
    [entries],
  );

  const scoreOptions = useMemo(() => {
    const set = new Set<number>(MIN_SCORE_OPTIONS);
    if (minScore !== null) set.add(minScore);
    return [...set].sort((a, b) => a - b);
  }, [minScore]);

  function setParam(name: "min_score" | "role", value: string | null) {
    const params = new URLSearchParams(searchParams.toString());
    if (value === null) params.delete(name);
    else params.set(name, value);
    const qs = params.toString();
    router.replace(qs ? `${pathname}?${qs}` : pathname, { scroll: false });
  }

  function changeMinScore(value: string) {
    const next = parseMinScore(value);
    setParam("min_score", next === null ? null : String(next));
  }

  const roles = useMemo(() => {
    const present = new Set<string>();
    for (const e of entries) for (const r of e.agent_roles ?? []) present.add(r);
    if (role !== null) present.add(role);
    return AGENT_ROLES.filter((r) => present.has(r));
  }, [entries, role]);

  const categories = useMemo(() => listDirectoryCategories(entries.map((e) => e.category)), [entries]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return entries.filter((e) => {
      if (e.visibility === "private") return false;
      if (!categoryMatches(e.category, category)) return false;
      if (hasScoredEntries && !meetsMinScore(e.reputation, minScore)) return false;
      if (role !== null && !(e.agent_roles ?? []).includes(role)) return false;
      if (!q) return true;
      return [e.name, e.slug, e.description ?? "", e.category ?? "", categoryLabel(e.category), e.merchant_display_name].some((field) => field.toLowerCase().includes(q));
    });
  }, [entries, query, category, hasScoredEntries, minScore, role]);

  return (
    <div>
      <div className="mb-3 flex flex-col gap-3 sm:mb-5 sm:flex-row">
        <div className="relative flex-1">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-zinc-500" aria-hidden />
          <input className="input min-h-[44px] pl-9" value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search APIs, merchants, categories..." aria-label="Search the directory" />
        </div>
        {roles.length > 0 ? (
          <select className="input min-h-[44px] sm:w-48" value={role ?? ""} onChange={(e) => setParam("role", parseRole(e.target.value))} aria-label="Filter by role">
            <option value="">All roles</option>
            {roles.map((r) => (
              <option key={r} value={r}>
                {ROLE_LABELS[r] ?? r}
              </option>
            ))}
          </select>
        ) : null}
        {hasScoredEntries ? (
          <select className="input min-h-[44px] sm:w-44" value={minScore === null ? "" : String(minScore)} onChange={(e) => changeMinScore(e.target.value)} aria-label="Minimum reputation score">
            <option value="">Any reputation</option>
            {scoreOptions.map((n) => (
              <option key={n} value={String(n)}>
                Score {n}+
              </option>
            ))}
          </select>
        ) : null}
      </div>
      {categories.length > 0 ? (
        <div className="mb-3 flex flex-wrap gap-1.5 sm:mb-5 sm:gap-2" role="group" aria-label="Filter by category" data-directory-category-pills="">
          {[{ slug: "all", label: "All" }, ...categories].map((c) => {
            const active = category === c.slug;
            return (
              <button
                key={c.slug}
                type="button"
                aria-pressed={active}
                data-directory-category-pill={c.slug}
                onClick={() => setCategory(c.slug)}
                className={`min-h-[36px] rounded-full border px-3 py-1 text-xs font-medium transition ${active ? "border-kas-500 bg-kas-500/15 text-kas-200" : "border-zinc-700 bg-zinc-900 text-zinc-300 hover:border-zinc-500"}`}
              >
                {c.label}
              </button>
            );
          })}
        </div>
      ) : null}
      <p className="mb-2 font-mono text-xs text-zinc-500 sm:mb-3">
        {filtered.length} of {entries.length} endpoints
      </p>
      {filtered.length === 0 ? (
        <div className="card p-10 text-center text-sm text-zinc-500">No endpoints match your search.</div>
      ) : (
        <ul className="grid gap-3 md:grid-cols-2">
          {filtered.map((e) => {
            const profileOnly = e.listing_type === "agent" && e.chargeable === false;
            const exampleUrl = profileOnly ? "" : resolveDirectoryExampleUrl(e, IS_TESTNET);
            const price = listedPrice(e);
            const usdEquivalent =
              liveKasUsd !== null && !price.primary.startsWith("Metered") && e.price_currency !== "USD" && e.price_sompi !== null
                ? formatUsdEquivalentFromSompi(e.price_sompi, liveKasUsd)
                : null;
            return (
              <li key={e.slug} className="card flex min-w-0 flex-col p-4">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <h2 className="truncate font-medium text-zinc-100">{e.name}</h2>
                    <p className="text-xs text-zinc-500">by {e.merchant_display_name}</p>
                  </div>
                  {profileOnly ? null : (
                    <div className="shrink-0 text-right">
                      <div className="font-mono text-sm font-semibold text-kas-300">
                        {price.primary}
                        {usdEquivalent ? (
                          <span className="ml-1 text-xs font-normal text-zinc-400" data-directory-usd-equivalent="">
                            ({usdEquivalent})
                          </span>
                        ) : null}
                      </div>
                      <div className="font-mono text-[10px] text-zinc-600/80" data-directory-sompi="">{price.secondary}</div>
                    </div>
                  )}
                </div>
                {e.description ? <p className="mt-2 line-clamp-3 text-sm text-zinc-400">{e.description}</p> : null}
                <DirectoryTrustBadges entry={e} />
                <div className="mt-3 flex flex-wrap items-center gap-2">
                  <DemoChip slug={e.slug} payTo={e.pay_to} />
                  <ReputationChip reputation={e.reputation} />
                  <NodeHealthBadge health={e.node_health} />
                  {e.listing_type === "agent" ? (
                    <span className="badge border-kas-800 bg-kas-500/10 text-kas-300" data-directory-agent-badge="">Agent</span>
                  ) : null}
                  {categoryLabel(e.category) ? (
                    <span className="badge border-zinc-700 bg-zinc-900 text-zinc-400" data-directory-category-badge={normalizeCategorySlugSafe(e.category)}>
                      {categoryLabel(e.category)}
                    </span>
                  ) : null}
                  {(e.agent_roles ?? []).map((r) => (
                    <span key={r} className="badge border-sky-800 bg-sky-500/10 text-sky-300" title={ROLE_LABELS[r] ?? "Agent role"}>{r}</span>
                  ))}
                  {e.prepaid_only ? <span className="badge border-kas-800 bg-kas-500/10 text-kas-300">prepaid only</span> : null}
                  {e.private402 ? (
                    <span className="badge border-violet-800 bg-violet-500/10 text-violet-300" title={IS_TESTNET ? "Request and response bodies are encrypted between buyer and seller (testnet)" : "Request and response bodies are encrypted between buyer and seller"}>
                      Private 402
                    </span>
                  ) : null}
                  {e.allowed_methods.map((m) => (
                    <span key={m} className="badge border-zinc-800 bg-zinc-950 font-mono text-zinc-400">
                      {m}
                    </span>
                  ))}
                </div>
                {profileOnly ? (
                  <p className="mt-4 text-sm text-zinc-400" data-directory-profile-only="">Profile only. This agent is not charged through KasGate.</p>
                ) : (
                  <>
                    <DirectoryPlaygroundTrial slug={e.slug} freeTrialCalls={e.free_trial_calls ?? 0} />
                    <div className="mt-4 space-y-1">
                      <span className="block font-mono text-[11px] text-zinc-500">Example request URL</span>
                      <div className="flex items-center gap-2">
                        <code className="flex-1 overflow-x-auto rounded border border-zinc-800 bg-zinc-950 px-2.5 py-2 font-mono text-xs text-zinc-300" data-directory-example-url="">
                          {exampleUrl}
                        </code>
                        <CopyButton value={exampleUrl} />
                      </div>
                      {IS_TESTNET && exampleUrl.endsWith("<64_hex_tx_id>") ? (
                        <p className="text-xs text-zinc-400">
                          Replace <code className="font-mono">&lt;64_hex_tx_id&gt;</code> with the <code className="font-mono">tx_id</code> returned by the free trial for{" "}
                          <code className="font-mono">kaspa-tx-decode</code>. That trial chooses its own default transaction.
                        </p>
                      ) : null}
                    </div>
                  </>
                )}
                <p className="mt-2 font-mono text-[11px] text-zinc-600" title={e.pay_to}>
                  pay_to {shortAddress(e.pay_to)}
                </p>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

"use client";

import { Search, X } from "lucide-react";
import Link from "next/link";
import { useMemo, useState } from "react";
import { DOCS_GROUPS, DOCS_GUIDES, type DocsGuideEntry } from "@/lib/docs-catalog";

export interface DocsHubExtraCard {
  href: string;
  title: string;
  summary: string;
  group: "merchants" | "developers" | "agents";
  keywords: readonly string[];
}

type CardItem = Pick<DocsGuideEntry, "href" | "title" | "summary" | "group" | "keywords"> & { slug?: string };

export function DocsHubClient({ extraCards = [] }: { extraCards?: readonly DocsHubExtraCard[] }) {
  const [query, setQuery] = useState("");

  const allItems: readonly CardItem[] = useMemo(() => [...DOCS_GUIDES, ...extraCards], [extraCards]);

  const filteredByGroup = useMemo(() => {
    const q = query.trim().toLowerCase();
    return DOCS_GROUPS.map((group) => {
      const items = allItems.filter((item) => {
        if (item.group !== group.id) return false;
        if (!q) return true;
        return (
          item.title.toLowerCase().includes(q) ||
          item.summary.toLowerCase().includes(q) ||
          group.title.toLowerCase().includes(q) ||
          item.keywords.some((kw) => kw.toLowerCase().includes(q))
        );
      });
      return { group, items };
    }).filter((section) => section.items.length > 0);
  }, [allItems, query]);

  const totalMatches = filteredByGroup.reduce((acc, s) => acc + s.items.length, 0);

  return (
    <div className="mt-6 space-y-8">
      <div className="relative" data-docs-search="">
        <Search className="pointer-events-none absolute left-3.5 top-1/2 h-4 w-4 -translate-y-1/2 text-zinc-500" aria-hidden />
        <input
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Search docs, guides, endpoints, and protocols..."
          aria-label="Search documentation"
          className="input min-h-[44px] pl-10 pr-12"
        />
        {query ? (
          <button
            type="button"
            onClick={() => setQuery("")}
            aria-label="Clear documentation search"
            className="absolute right-1 top-1/2 flex h-11 w-11 -translate-y-1/2 items-center justify-center rounded-md text-zinc-400 hover:text-zinc-100"
          >
            <X className="h-4 w-4" aria-hidden />
          </button>
        ) : null}
      </div>

      {query.trim() ? (
        <p className="font-mono text-xs text-zinc-400" data-docs-search-count="">
          {totalMatches} {totalMatches === 1 ? "guide" : "guides"} matching &ldquo;{query.trim()}&rdquo;
        </p>
      ) : null}

      {filteredByGroup.length === 0 ? (
        <div className="card p-8 text-center">
          <p className="text-sm text-zinc-400">No documentation guides match your search.</p>
          <button type="button" onClick={() => setQuery("")} className="btn-secondary mt-3 min-h-[44px] px-4 text-xs">
            Clear search
          </button>
        </div>
      ) : (
        filteredByGroup.map(({ group, items }) => (
          <section key={group.id} data-docs-group={group.id} aria-labelledby={"docs-group-" + group.id}>
            <div className="mb-3">
              <h2 id={"docs-group-" + group.id} className="text-lg font-semibold text-zinc-100">
                {group.title}
              </h2>
              <p className="mt-1 text-sm text-zinc-400">{group.description}</p>
            </div>
            <ul className="grid gap-3 sm:grid-cols-2">
              {items.map((item) => {
                const isExternalLike = item.href.endsWith(".txt") || item.href.endsWith(".json");
                return (
                  <li key={item.href}>
                    {isExternalLike ? (
                      <a
                        href={item.href}
                        className="card flex h-full flex-col justify-between p-4 transition hover:border-kas-500/60"
                      >
                        <div>
                          <h3 className="font-medium text-zinc-100">{item.title}</h3>
                          <p className="mt-1.5 text-sm text-zinc-400">{item.summary}</p>
                        </div>
                      </a>
                    ) : (
                      <Link
                        href={item.href}
                        className="card flex h-full flex-col justify-between p-4 transition hover:border-kas-500/60"
                      >
                        <div>
                          <h3 className="font-medium text-zinc-100">{item.title}</h3>
                          <p className="mt-1.5 text-sm text-zinc-400">{item.summary}</p>
                        </div>
                      </Link>
                    )}
                  </li>
                );
              })}
            </ul>
          </section>
        ))
      )}
    </div>
  );
}

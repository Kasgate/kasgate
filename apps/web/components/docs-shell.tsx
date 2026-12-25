"use client";

import { BookOpen, Check, ChevronDown, Copy, FileText } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { IS_TESTNET } from "@/lib/config";
import { DOCS_GROUPS, DOCS_GUIDE_MAP, getGuidesByGroup } from "@/lib/docs-catalog";
import { getDocMarkdown } from "@/lib/docs-markdown";

interface TocItem {
  id: string;
  text: string;
}

function slugifyHeading(text: string): string {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "") || "section";
}

export function DocsShell({ children }: { children: ReactNode }) {
  const pathname = usePathname() ?? "/docs";
  const contentRef = useRef<HTMLDivElement>(null);
  const [toc, setToc] = useState<TocItem[]>([]);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);
  const [copiedMd, setCopiedMd] = useState(false);

  const isHub = pathname === "/docs" || pathname === "/docs/";
  const slug = isHub ? "" : pathname.replace(/^\/docs\//, "").replace(/\/+$/, "");
  const activeGuide = slug ? DOCS_GUIDE_MAP.get(slug) ?? null : null;
  const mdHref = isHub ? "/docs.md" : "/docs/" + slug + ".md";

  const markdownText = useMemo(() => getDocMarkdown(pathname, IS_TESTNET) ?? "", [pathname]);

  useEffect(() => {
    setMobileNavOpen(false);
  }, [pathname]);

  useEffect(() => {
    const root = contentRef.current;
    if (!root) {
      setToc([]);
      return;
    }
    const headings = Array.from(root.querySelectorAll("h2"));
    const seen = new Map<string, number>();
    const items: TocItem[] = [];
    for (const h of headings) {
      const text = (h.textContent ?? "").replace(/\s+/g, " ").trim();
      if (!text) continue;
      let id = h.id?.trim();
      if (!id) {
        const base = slugifyHeading(text);
        const count = seen.get(base) ?? 0;
        seen.set(base, count + 1);
        id = count === 0 ? base : base + "-" + (count + 1);
        h.id = id;
      }
      if (!h.classList.contains("scroll-mt-24")) {
        h.classList.add("scroll-mt-24");
      }
      items.push({ id, text });
    }
    setToc(items);
  }, [pathname]);

  async function copyMarkdown() {
    if (!markdownText) return;
    try {
      await navigator.clipboard.writeText(markdownText);
    } catch {
      const area = document.createElement("textarea");
      area.value = markdownText;
      area.setAttribute("readonly", "");
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      document.execCommand("copy");
      document.body.removeChild(area);
    }
    setCopiedMd(true);
    window.setTimeout(() => setCopiedMd(false), 1800);
  }

  const sidebarNav = (
    <nav aria-label="Documentation sections" className="space-y-5" data-docs-sidebar="">
      <div>
        <Link
          href="/docs"
          aria-current={isHub ? "page" : undefined}
          className={
            "flex min-h-[44px] items-center gap-2 rounded-md px-3 py-2 text-sm font-medium transition " +
            (isHub ? "bg-kas-500/15 text-kas-200" : "text-zinc-300 hover:bg-zinc-900 hover:text-zinc-100")
          }
        >
          <BookOpen className="h-4 w-4 shrink-0" aria-hidden />
          <span>Docs Home</span>
        </Link>
      </div>
      {DOCS_GROUPS.map((group) => {
        const guides = getGuidesByGroup(group.id);
        return (
          <div key={group.id}>
            <p className="px-3 text-xs font-semibold uppercase tracking-wider text-zinc-500">{group.title}</p>
            <ul className="mt-1.5 space-y-0.5">
              {guides.map((guide) => {
                const active = pathname === guide.href;
                return (
                  <li key={guide.slug}>
                    <Link
                      href={guide.href}
                      aria-current={active ? "page" : undefined}
                      className={
                        "flex min-h-[44px] items-center rounded-md px-3 py-2 text-sm transition " +
                        (active
                          ? "bg-kas-500/15 font-medium text-kas-200"
                          : "text-zinc-400 hover:bg-zinc-900 hover:text-zinc-100")
                      }
                    >
                      {guide.shortTitle}
                    </Link>
                  </li>
                );
              })}
            </ul>
          </div>
        );
      })}
      <div className="border-t border-zinc-800/80 pt-4">
        <p className="px-3 text-xs font-semibold uppercase tracking-wider text-zinc-500">Machine readable</p>
        <ul className="mt-1.5 space-y-0.5">
          <li>
            <a href="/llms.txt" className="flex min-h-[44px] items-center rounded-md px-3 py-2 font-mono text-xs text-zinc-400 hover:bg-zinc-900 hover:text-zinc-100">
              /llms.txt
            </a>
          </li>
          <li>
            <a href="/llms-full.txt" className="flex min-h-[44px] items-center rounded-md px-3 py-2 font-mono text-xs text-zinc-400 hover:bg-zinc-900 hover:text-zinc-100">
              /llms-full.txt
            </a>
          </li>
          <li>
            <a href="/openapi.json" className="flex min-h-[44px] items-center rounded-md px-3 py-2 font-mono text-xs text-zinc-400 hover:bg-zinc-900 hover:text-zinc-100">
              /openapi.json
            </a>
          </li>
        </ul>
      </div>
    </nav>
  );

  return (
    <div className="mx-auto max-w-7xl px-4 py-3 sm:py-6">
      {/* Mobile docs navigation drawer */}
      <div className="mb-2 lg:hidden">
        <button
          type="button"
          onClick={() => setMobileNavOpen((v) => !v)}
          aria-expanded={mobileNavOpen}
          data-docs-mobile-toggle=""
          className="btn-secondary flex min-h-[44px] w-full items-center justify-between px-3 py-2 text-sm"
        >
          <span className="inline-flex items-center gap-2">
            <BookOpen className="h-4 w-4 text-kas-400" aria-hidden />
            <span>{activeGuide ? activeGuide.shortTitle : "Docs navigation"}</span>
          </span>
          <ChevronDown className={"h-4 w-4 transition " + (mobileNavOpen ? "rotate-180" : "")} aria-hidden />
        </button>
        {mobileNavOpen ? (
          <div className="mt-2 rounded-xl border border-zinc-800 bg-zinc-950 p-3">{sidebarNav}</div>
        ) : null}
      </div>

      <div className="flex items-start gap-8">
        {/* Persistent left sidebar on desktop */}
        <aside className="hidden lg:sticky lg:top-20 lg:block lg:max-h-[calc(100dvh-6rem)] lg:w-60 lg:shrink-0 lg:overflow-y-auto lg:pr-2">
          {sidebarNav}
        </aside>

        {/* Main docs column */}
        <div className="min-w-0 flex-1">
          {/* Utility bar: breadcrumb + Copy page as Markdown + raw .md link */}
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2 border-b border-zinc-800/80 pb-2 sm:mb-5 sm:pb-3" data-docs-toolbar="">
            <div className="flex min-w-0 items-center gap-2 text-xs text-zinc-400">
              <Link href="/docs" className="hover:text-zinc-200">
                Docs
              </Link>
              {activeGuide ? (
                <>
                  <span aria-hidden>/</span>
                  <span className="truncate text-zinc-200">{activeGuide.shortTitle}</span>
                </>
              ) : null}
            </div>
            {markdownText ? (
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  onClick={copyMarkdown}
                  data-copy-markdown=""
                  aria-live="polite"
                  className="btn-secondary min-h-[44px] min-w-[44px] px-3 py-2 text-xs"
                >
                  {copiedMd ? <Check className="h-3.5 w-3.5 text-kas-400" aria-hidden /> : <Copy className="h-3.5 w-3.5" aria-hidden />}
                  <span>{copiedMd ? "Copied Markdown" : "Copy page as Markdown"}</span>
                </button>
                <a
                  href={mdHref}
                  data-raw-markdown-link=""
                  className="btn-ghost min-h-[44px] min-w-[44px] border border-zinc-800 px-3 py-2 font-mono text-xs text-zinc-300 hover:border-zinc-700 hover:text-zinc-100"
                >
                  <FileText className="h-3.5 w-3.5" aria-hidden />
                  <span>.md</span>
                </a>
              </div>
            ) : null}
          </div>

          {/* Compact On this page TOC on < xl */}
          {!isHub && toc.length >= 2 ? (
            <details className="mb-2 rounded-lg border border-zinc-800 bg-zinc-900/40 px-4 py-1 sm:mb-5 sm:py-2.5 xl:hidden" data-docs-toc-mobile="">
              <summary className="flex min-h-[44px] cursor-pointer items-center justify-between text-xs font-semibold uppercase tracking-wide text-zinc-300">
                <span>On this page</span>
                <ChevronDown className="h-4 w-4 text-zinc-500" aria-hidden />
              </summary>
              <ul className="mt-2 space-y-1 border-t border-zinc-800/80 pt-2 text-sm">
                {toc.map((item) => (
                  <li key={item.id}>
                    <a href={"#" + item.id} className="block rounded py-1.5 text-zinc-400 hover:text-kas-300">
                      {item.text}
                    </a>
                  </li>
                ))}
              </ul>
            </details>
          ) : null}

          <div ref={contentRef} data-docs-content="">
            {children}
          </div>
        </div>

        {/* Right rail On this page TOC on xl+ */}
        {!isHub && toc.length >= 1 ? (
          <aside className="hidden xl:sticky xl:top-20 xl:block xl:max-h-[calc(100dvh-6rem)] xl:w-52 xl:shrink-0 xl:overflow-y-auto" data-docs-toc="">
            <p className="text-xs font-semibold uppercase tracking-wider text-zinc-500">On this page</p>
            <ul className="mt-2.5 space-y-1.5 border-l border-zinc-800 pl-3 text-xs">
              {toc.map((item) => (
                <li key={item.id}>
                  <a href={"#" + item.id} className="block py-0.5 text-zinc-400 transition hover:text-kas-300">
                    {item.text}
                  </a>
                </li>
              ))}
            </ul>
          </aside>
        ) : null}
      </div>
    </div>
  );
}

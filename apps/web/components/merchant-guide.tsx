import { ExternalLink } from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";
import { KasGateMark } from "@/components/kasgate-mark";
import { KaspaLogo } from "@/components/kaspa-logo";

/** Header brand row shared by the WooCommerce and Shopify setup guides: official KasGate mark, platform logo, Kaspa coin mark. */
export function GuideBrand({ logo }: { logo: ReactNode }) {
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-3" data-guide-brand="">
      <span className="flex h-12 w-12 flex-none items-center justify-center rounded-xl border border-kas-800 bg-kas-900/30">
        <KasGateMark className="h-8 w-auto" />
      </span>
      <span className="text-lg text-zinc-600" aria-hidden>
        +
      </span>
      <span className="flex h-12 min-w-12 flex-none items-center justify-center rounded-xl border border-zinc-800 bg-zinc-950/60 px-2.5">{logo}</span>
      <span className="text-lg text-zinc-600" aria-hidden>
        +
      </span>
      <span className="flex h-12 w-12 flex-none items-center justify-center rounded-xl border border-zinc-800 bg-zinc-950/60">
        <KaspaLogo className="h-8 w-8" />
      </span>
    </div>
  );
}

export function GuideStep({ n, id, title, children }: { n: number; id: string; title: string; children: ReactNode }) {
  return (
    <section id={id} aria-labelledby={id + "-heading"} className="mt-8 min-w-0 scroll-mt-24" data-guide-step={n}>
      <div className="flex min-w-0 items-start gap-3">
        <span className="flex h-8 w-8 flex-none items-center justify-center rounded-full border border-kas-700 font-mono text-sm text-kas-300" aria-hidden>
          {n}
        </span>
        <h2 id={id + "-heading"} className="min-w-0 pt-0.5 text-xl font-semibold text-zinc-50">
          {title}
        </h2>
      </div>
      <div className="mt-3 min-w-0 space-y-3 text-sm leading-relaxed text-zinc-400 sm:pl-11">{children}</div>
    </section>
  );
}

export function GuideList({ items }: { items: ReactNode[] }) {
  return (
    <ol className="list-decimal space-y-2 pl-5">
      {items.map((item, i) => (
        <li key={i} className="min-w-0">
          {item}
        </li>
      ))}
    </ol>
  );
}

export function C({ children }: { children: ReactNode }) {
  return <code className="break-words font-mono text-zinc-300">{children}</code>;
}

/** Small optional source link at the bottom of a setup guide. */
export function GuideSourceLink({ href }: { href: string }) {
  return (
    <p className="mt-10 border-t border-zinc-800 pt-5 text-xs text-zinc-500">
      Developers can{" "}
      <a href={href} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 text-zinc-400 underline-offset-2 hover:text-zinc-200 hover:underline" data-guide-source="">
        View source on GitHub
        <ExternalLink className="h-3 w-3" aria-hidden />
        <span className="sr-only"> (opens in a new tab)</span>
      </a>
      .
    </p>
  );
}

export function GuideBreadcrumb({ label }: { label: string }) {
  return (
    <p className="text-sm text-zinc-500">
      <Link href="/docs" className="hover:text-zinc-300">
        Docs
      </Link>{" "}
      /{" "}
      <Link href="/docs/pay" className="hover:text-zinc-300">
        KasGate Pay
      </Link>{" "}
      / {label}
    </p>
  );
}

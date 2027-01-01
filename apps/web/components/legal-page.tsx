import Link from "next/link";
import type { ReactNode } from "react";
import { EmailOffLink } from "@/components/email-off";
import { LEGAL_EMAIL, SUPPORT_EMAIL } from "@/lib/site-nav";

export const LEGAL_UPDATED = "December 17, 2026";

export const LEGAL_PAGES = [
  { href: "/legal/terms", label: "Terms of Service" },
  { href: "/legal/privacy", label: "Privacy Policy" },
  { href: "/legal/risk", label: "Risk & Non Custodial Disclaimer" },
  { href: "/legal/fees", label: "Fee Disclosure" },
  { href: "/legal/acceptable-use", label: "Acceptable Use Policy" },
  { href: "/contact", label: "Contact" },
] as const;

export interface LegalSection {
  id: string;
  title: string;
  body: ReactNode;
}

/** Shared layout for the legal and trust pages: title, last-updated date, contents, sections and links to the others. */
export function LegalPage({ title, intro, sections, current, updated = LEGAL_UPDATED }: { title: string; intro: ReactNode; sections: readonly LegalSection[]; current: string; updated?: string }) {
  return (
    <div className="mx-auto max-w-6xl px-4 py-12">
      <div className="grid gap-10 lg:grid-cols-[minmax(0,1fr)_240px]">
        <article className="min-w-0 max-w-3xl">
          <p className="text-xs font-medium uppercase tracking-wide text-kas-400">Legal</p>
          <h1 className="mt-2 text-3xl font-bold tracking-tight text-zinc-50 sm:text-4xl">{title}</h1>
          <p className="mt-2 text-sm text-zinc-500">Last updated: {updated}</p>
          <div className="mt-6 space-y-4 text-zinc-300">{intro}</div>
          <nav aria-label="On this page" className="mt-8 rounded-lg border border-zinc-800 bg-zinc-900/40 p-4">
            <p className="text-xs font-medium uppercase tracking-wide text-zinc-500">On this page</p>
            <ol className="mt-2 list-decimal space-y-1 pl-5 text-sm">
              {sections.map((s) => (
                <li key={s.id}>
                  <a href={"#" + s.id} className="text-zinc-400 hover:text-kas-300">
                    {s.title}
                  </a>
                </li>
              ))}
            </ol>
          </nav>
          {sections.map((s, i) => (
            <section key={s.id} id={s.id} className="mt-10 scroll-mt-20">
              <h2 className="text-xl font-semibold text-zinc-100">
                {i + 1}. {s.title}
              </h2>
              <div className="legal-body mt-3 space-y-3 text-sm leading-relaxed text-zinc-400">{s.body}</div>
            </section>
          ))}
          <p className="mt-12 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
            Questions? Email{" "}
            <EmailOffLink href={"mailto:" + LEGAL_EMAIL} className="text-kas-400 hover:underline">
              {LEGAL_EMAIL}
            </EmailOffLink>{" "}
            (legal) or{" "}
            <EmailOffLink href={"mailto:" + SUPPORT_EMAIL} className="text-kas-400 hover:underline">
              {SUPPORT_EMAIL}
            </EmailOffLink>{" "}
            (support).
          </p>
        </article>
        <aside className="min-w-0 lg:sticky lg:top-24 lg:self-start">
          <p className="text-xs font-medium uppercase tracking-wide text-zinc-500">Legal & trust</p>
          <ul className="mt-2 space-y-1 text-sm">
            {LEGAL_PAGES.map((p) => (
              <li key={p.href}>
                <Link href={p.href} aria-current={p.href === current ? "page" : undefined} className={p.href === current ? "text-kas-300" : "text-zinc-400 hover:text-zinc-100"}>
                  {p.label}
                </Link>
              </li>
            ))}
          </ul>
        </aside>
      </div>
    </div>
  );
}

/** Operator identity, shown the same way everywhere. */
export function OperatorDetails() {
  return (
    <ul className="list-disc space-y-1 pl-5">
      <li>
        Service name: <span className="text-zinc-200">KasGate</span>
      </li>
      <li>
        Operated by: <span className="text-zinc-200">Kyle Fry</span>, as an individual sole owner. KasGate is not a registered company.
      </li>
      <li>
        Based in: <span className="text-zinc-200">Hanoi, Vietnam</span>
      </li>
      <li>
        Support:{" "}
        <EmailOffLink href={"mailto:" + SUPPORT_EMAIL} className="text-kas-400 hover:underline">
          {SUPPORT_EMAIL}
        </EmailOffLink>{" "}
        · Legal:{" "}
        <EmailOffLink href={"mailto:" + LEGAL_EMAIL} className="text-kas-400 hover:underline">
          {LEGAL_EMAIL}
        </EmailOffLink>
      </li>
    </ul>
  );
}

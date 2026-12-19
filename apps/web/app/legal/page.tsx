import type { Metadata } from "next";
import Link from "next/link";
import { LEGAL_PAGES } from "@/components/legal-page";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "Legal", description: "KasGate terms, privacy, risk, fee and acceptable use policies.", path: "/legal" });

export default function LegalIndexPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Legal & trust</h1>
      <p className="mt-4 text-zinc-400">KasGate is operated by Kyle Fry from Hanoi, Vietnam. These pages explain the rules, the risks and every fee.</p>
      <ul className="mt-8 grid gap-3 sm:grid-cols-2">
        {LEGAL_PAGES.map((p) => (
          <li key={p.href}>
            <Link href={p.href} className="card block p-4 text-zinc-100 hover:border-zinc-700">
              {p.label}
            </Link>
          </li>
        ))}
      </ul>
    </div>
  );
}

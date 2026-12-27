import type { Metadata } from "next";
import { Mail, MapPin, Scale, User } from "lucide-react";
import Link from "next/link";
import { LEGAL_PAGES, LEGAL_UPDATED } from "@/components/legal-page";
import { LEGAL_EMAIL, SUPPORT_EMAIL } from "@/lib/site-nav";
import { EmailOffLink } from "@/components/email-off";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "Contact", description: "Contact KasGate: support@kasgate.app and legal@kasgate.app. Operated by Kyle Fry, Hanoi, Vietnam.", path: "/contact" });

const CARDS = [
  { icon: Mail, title: "Support", body: "Help with checkouts, the dashboard, SDKs and integrations.", href: "mailto:" + SUPPORT_EMAIL, link: SUPPORT_EMAIL },
  { icon: Scale, title: "Legal & privacy", body: "Terms, privacy requests, abuse reports and legal notices.", href: "mailto:" + LEGAL_EMAIL, link: LEGAL_EMAIL },
] as const;

export default function ContactPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <p className="text-xs font-medium uppercase tracking-wide text-kas-400">Contact</p>
      <h1 className="mt-2 text-3xl font-bold tracking-tight text-zinc-50 sm:text-4xl">Contact KasGate</h1>
      <p className="mt-4 text-zinc-400">Email is the fastest way to reach us. For a payment question, include the order id or transaction id (never your seed phrase or private key).</p>
      <div className="mt-8 grid gap-4 sm:grid-cols-2">
        {CARDS.map(({ icon: Icon, title, body, href, link }) => (
          <div key={title} className="card min-w-0 p-5">
            <Icon className="h-5 w-5 text-kas-400" aria-hidden />
            <p className="mt-3 font-medium text-zinc-100">{title}</p>
            <p className="mt-1 text-sm text-zinc-400">{body}</p>
            <EmailOffLink href={href} className="mt-3 inline-block break-all font-mono text-sm text-kas-300 hover:underline">
              {link}
            </EmailOffLink>
          </div>
        ))}
      </div>
      <div className="card mt-4 p-5">
        <p className="font-medium text-zinc-100">Operator</p>
        <ul className="mt-3 space-y-2 text-sm text-zinc-400">
          <li className="flex items-center gap-2">
            <User className="h-4 w-4 flex-none text-zinc-500" aria-hidden />
            KasGate is operated by Kyle Fry, its sole owner (not a registered company).
          </li>
          <li className="flex items-center gap-2">
            <MapPin className="h-4 w-4 flex-none text-zinc-500" aria-hidden />
            Hanoi, Vietnam
          </li>
        </ul>
      </div>
      <h2 className="mt-10 text-lg font-medium text-zinc-100">Legal & trust</h2>
      <ul className="mt-3 grid gap-2 text-sm sm:grid-cols-2">
        {LEGAL_PAGES.filter((p) => p.href !== "/contact").map((p) => (
          <li key={p.href}>
            <Link href={p.href} className="text-kas-400 hover:underline">
              {p.label}
            </Link>
          </li>
        ))}
      </ul>
      <p className="mt-8 text-xs text-zinc-600">Last updated: {LEGAL_UPDATED}</p>
    </div>
  );
}

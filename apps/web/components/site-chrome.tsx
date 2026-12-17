import Link from "next/link";
import { KasGateMark } from "@/components/kasgate-mark";
import { DesktopNav, MobileNav } from "@/components/mobile-nav";
import { GITHUB_REPO_URL, NETWORK_LABEL } from "@/lib/config";
import { FOOTER_GROUPS, SUPPORT_EMAIL } from "@/lib/site-nav";

export function SiteHeader() {
  return (
    <header className="sticky top-0 z-30 border-b border-zinc-800/80 bg-zinc-950/90 backdrop-blur">
      <div className="relative mx-auto flex h-16 max-w-6xl items-center justify-between gap-3 px-4">
        <Link href="/" className="flex min-h-[44px] min-w-0 items-center gap-2 font-semibold text-zinc-100">
          <KasGateMark className="h-7 w-auto flex-none" />
          <span>
            Kas<span className="text-kas-400">Gate</span>
          </span>
        </Link>
        <DesktopNav />
        <div className="flex flex-none items-center gap-1.5 sm:gap-2">
          <span className="badge border-zinc-700 bg-zinc-900 font-mono text-zinc-400 max-lg:hidden" data-network-pill="">
            {NETWORK_LABEL}
          </span>
          <Link href="/onboarding" className="btn-primary min-h-[44px] px-3 text-xs sm:px-4 sm:text-sm" data-get-started="">
            Get Started
          </Link>
          <MobileNav />
        </div>
      </div>
    </header>
  );
}

export function SiteFooter() {
  return (
    <footer className="border-t border-zinc-800/80 py-10 text-sm text-zinc-500">
      <div className="mx-auto max-w-6xl px-4">
        <div className="grid grid-cols-2 gap-6 sm:grid-cols-4">
          {FOOTER_GROUPS.map((group) => (
            <div key={group.title} className="min-w-0">
              <p className="text-xs font-medium uppercase tracking-wide text-zinc-400">{group.title}</p>
              <ul className="mt-2 space-y-1.5">
                {group.links.map((item) => (
                  <li key={item.href}>
                    <a href={item.href} className="hover:text-zinc-300">
                      {item.label}
                    </a>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
        <div className="mt-8 flex flex-col gap-3 border-t border-zinc-800/80 pt-6 text-xs sm:flex-row sm:items-center sm:justify-between">
          <p>
            © KasGate · Operated by Kyle Fry, Hanoi, Vietnam. Non-custodial: payments settle directly on the Kaspa network.
          </p>
          <div className="flex flex-wrap gap-4">
            <a href={"mailto:" + SUPPORT_EMAIL} className="hover:text-zinc-300">
              {SUPPORT_EMAIL}
            </a>
            <a href={GITHUB_REPO_URL} className="hover:text-zinc-300" rel="noreferrer">
              GitHub
            </a>
          </div>
        </div>
      </div>
    </footer>
  );
}

import Link from "next/link";
import { KasGateHexagonLogo } from "@/components/kasgate-hexagon-logo";
import { PoweredByKaspa } from "@/components/powered-by-kaspa";
import { DesktopNav, MobileNav, NetworkSwitchLink } from "@/components/mobile-nav";
import { GITHUB_REPO_URL, IS_TESTNET } from "@/lib/config";
import { FOOTER_GROUPS, SUPPORT_EMAIL } from "@/lib/site-nav";

/** Network pill text: switches to the mainnet wording only when the site is built for mainnet (at cutover). */
export const NETWORK_PILL_TEXT = IS_TESTNET ? "Kaspa testnet-10" : "Live on Kaspa mainnet";

export function NetworkPill({ className = "" }: { className?: string }) {
  return (
    <span className={"network-pill " + className} data-network-pill="">
      <span className="h-1.5 w-1.5 flex-none rounded-full bg-[#72b9a8]" aria-hidden />
      {NETWORK_PILL_TEXT}
    </span>
  );
}

export function SiteHeader() {
  return (
    <header className="sticky top-0 z-30 border-b border-zinc-800/80 bg-zinc-950/90 backdrop-blur">
      <div className="relative mx-auto flex h-16 max-w-7xl items-center justify-between gap-3 px-4 lg:gap-4">
        <Link href="/" className="flex min-h-[44px] shrink-0 items-center gap-2 whitespace-nowrap font-semibold text-zinc-100">
          <KasGateHexagonLogo className="h-[34px] w-auto flex-none" preserveCheckoutMark legacyClassName="h-7 w-auto flex-none" />
          <span>
            Kas<span className="text-[#49eacb]">Gate</span>
          </span>
        </Link>
        <DesktopNav />
        <div className="flex flex-none items-center gap-1.5 sm:gap-2">
          <Link href="/onboarding" className="btn-primary min-h-[44px] whitespace-nowrap px-3 text-xs sm:px-4 sm:text-sm" data-get-started="">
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
        <div className="mt-8 flex flex-wrap items-center justify-center gap-x-6 gap-y-4 sm:justify-start" data-footer-powered-by="">
          <Link href="/" className="flex min-h-[44px] items-center gap-2 font-semibold text-zinc-100" data-footer-kasgate="">
            <KasGateHexagonLogo className="h-[34px] w-auto flex-none" preserveCheckoutMark legacyClassName="h-7 w-auto flex-none" />
            <span>
              Kas<span className="text-[#49eacb]">Gate</span>
            </span>
          </Link>
          <PoweredByKaspa />
        </div>
        <div className="mt-6 flex flex-col gap-3 border-t border-zinc-800/80 pt-6 text-xs sm:flex-row sm:items-center sm:justify-between">
          <p>
            © KasGate · Operated by Kyle Fry, Hanoi, Vietnam. Non custodial: payments settle directly on the Kaspa network.
          </p>
          <div className="flex flex-wrap items-center gap-4">
            <span data-footer-network="">{NETWORK_PILL_TEXT}</span>
            <NetworkSwitchLink variant="footer" />
            {/*
              The email_off comments stop edge email obfuscation from rewriting this link in the served HTML.
              That rewrite swaps the text for a placeholder before hydration, which caused intermittent
              React hydration mismatches (#418) on every page that renders the footer.
            */}
            <span
              className="contents"
              dangerouslySetInnerHTML={{
                __html:
                  '<!--email_off--><a href="mailto:' +
                  SUPPORT_EMAIL +
                  '" class="hover:text-zinc-300">' +
                  SUPPORT_EMAIL +
                  "</a><!--/email_off-->",
              }}
            />
            <a href={GITHUB_REPO_URL} className="hover:text-zinc-300" rel="noreferrer">
              GitHub
            </a>
          </div>
        </div>
      </div>
    </footer>
  );
}

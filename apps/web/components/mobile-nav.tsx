"use client";

import { ArrowLeftRight, ChevronDown, Menu, X } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useId, useRef, useState } from "react";
import {
  COUNTERPART_ORIGIN,
  DASHBOARD_NAV,
  DESKTOP_NAV_BEFORE,
  DEVELOPERS_NAV,
  NETWORK_SWITCH_LABEL,
  KASRELAY_NAV,
  PRIMARY_NAV,
  SIGN_IN_NAV,
} from "@/lib/site-nav";

function isActive(pathname: string, href: string): boolean {
  return href === "/" ? pathname === "/" : pathname === href || pathname.startsWith(href + "/");
}

function useSessionAuthenticated(): boolean {
  const [authenticated, setAuthenticated] = useState(false);
  const pathname = usePathname();

  useEffect(() => {
    let cancelled = false;
    fetch("/api/session", { method: "GET", credentials: "same-origin", cache: "no-store" })
      .then((res) => (res.ok ? res.json() : null))
      .then((data: { authenticated?: boolean } | null) => {
        if (!cancelled && data && typeof data.authenticated === "boolean") {
          setAuthenticated(data.authenticated);
        }
      })
      .catch(() => {
        /* keep signed-out default */
      });
    return () => {
      cancelled = true;
    };
  }, [pathname]);

  return authenticated;
}

/** Bidirectional Mainnet <-> Testnet switcher link preserving the current pathname cleanly. */
export function NetworkSwitchLink({ className = "", variant = "header" }: { className?: string; variant?: "header" | "mobile" | "footer" }) {
  const pathname = usePathname() ?? "/";
  const safePath = pathname.startsWith("/") ? pathname : "/";
  const href = safePath === "/" ? COUNTERPART_ORIGIN : COUNTERPART_ORIGIN + safePath;

  if (variant === "mobile") {
    return (
      <a
        href={href}
        data-network-switch="mobile"
        className={`flex min-h-[44px] items-center justify-between rounded-md border border-zinc-800 bg-zinc-900/70 px-3 py-2 text-sm text-zinc-200 transition hover:border-kas-500/50 hover:text-zinc-50 ${className}`}
      >
        <span>{NETWORK_SWITCH_LABEL}</span>
        <ArrowLeftRight className="h-4 w-4 text-kas-400" aria-hidden />
      </a>
    );
  }

  if (variant === "footer") {
    return (
      <a href={href} data-network-switch="footer" className={`inline-flex items-center gap-1.5 text-zinc-400 hover:text-zinc-200 ${className}`}>
        <ArrowLeftRight className="h-3.5 w-3.5 text-kas-400" aria-hidden />
        {NETWORK_SWITCH_LABEL}
      </a>
    );
  }

  return (
    <a
      href={href}
      data-network-switch="header"
      className={`inline-flex min-h-[36px] items-center gap-1 rounded-full border border-zinc-700/80 bg-zinc-900/80 px-2.5 py-1 text-xs font-medium text-zinc-300 transition hover:border-kas-500/60 hover:text-zinc-100 ${className}`}
    >
      <ArrowLeftRight className="h-3 w-3 text-kas-400" aria-hidden />
      <span>{NETWORK_SWITCH_LABEL}</span>
    </a>
  );
}

/** Desktop header links in one row, with Directory visible and auth-aware Sign in / Dashboard link. */
export function DesktopNav() {
  const pathname = usePathname() ?? "/";
  const authenticated = useSessionAuthenticated();
  const [open, setOpen] = useState(false);
  const menuId = useId();
  const wrapRef = useRef<HTMLDivElement>(null);
  const devActive = DEVELOPERS_NAV.some((item) => isActive(pathname, item.href));
  const authLink = authenticated ? DASHBOARD_NAV : SIGN_IN_NAV;

  useEffect(() => {
    setOpen(false);
  }, [pathname]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    const onDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("mousedown", onDown);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("mousedown", onDown);
    };
  }, [open]);

  const linkClass = (active: boolean) =>
    "whitespace-nowrap rounded-md px-2.5 py-2 transition hover:bg-zinc-800/70 hover:text-zinc-100 " + (active ? "text-zinc-100" : "text-zinc-400");

  return (
    <nav aria-label="Main" className="hidden shrink-0 items-center gap-0.5 text-sm lg:flex xl:gap-1" data-desktop-nav="">
      {DESKTOP_NAV_BEFORE.map((item) => (
        <Link key={item.href} href={item.href} aria-current={isActive(pathname, item.href) ? "page" : undefined} className={linkClass(isActive(pathname, item.href))}>
          {item.label}
        </Link>
      ))}
      <div ref={wrapRef} className="relative" onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setOpen(false); }}>
        <button
          type="button"
          className={"inline-flex items-center gap-1 " + linkClass(devActive)}
          aria-expanded={open}
          aria-controls={menuId}
          aria-haspopup="true"
          data-developers-toggle=""
          onClick={() => setOpen((v) => !v)}
        >
          For developers and AI agents
          <ChevronDown className={"h-4 w-4 transition " + (open ? "rotate-180" : "")} aria-hidden />
        </button>
        {open ? (
          <div id={menuId} className="absolute right-0 top-full z-40 mt-2 w-[22rem] rounded-lg border border-zinc-800 bg-zinc-950 p-1.5 shadow-2xl" data-developers-menu="">
            <ul>
              {DEVELOPERS_NAV.map((item) => (
                <li key={item.href}>
                  <Link
                    href={item.href}
                    aria-current={isActive(pathname, item.href) ? "page" : undefined}
                    className={"block rounded-md px-3 py-2 hover:bg-zinc-800/70 hover:text-zinc-100 " + (isActive(pathname, item.href) ? "text-zinc-100" : "text-zinc-300")}
                  >
                    {item.label}
                    {item.description ? <span className="mt-0.5 block text-xs font-normal text-zinc-400">{item.description}</span> : null}
                  </Link>
                </li>
              ))}
            </ul>
          </div>
        ) : null}
      </div>
      <Link
        href={authLink.href}
        aria-current={isActive(pathname, authLink.href) ? "page" : undefined}
        className={linkClass(isActive(pathname, authLink.href))}
        data-desktop-auth-link=""
      >
        {authLink.label}
      </Link>
    </nav>
  );
}

/** Slim mobile menu: primary links, Sign in / Dashboard, and Mainnet / Testnet switch, all >= 44px touch targets. */
export function MobileNav() {
  const pathname = usePathname() ?? "/";
  const authenticated = useSessionAuthenticated();
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const authLink = authenticated ? DASHBOARD_NAV : SIGN_IN_NAV;

  useEffect(() => {
    setOpen(false);
  }, [pathname]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open]);

  return (
    <div className="lg:hidden">
      <button
        type="button"
        className="btn-ghost h-11 w-11 p-0"
        aria-expanded={open}
        aria-controls={panelId}
        aria-label={open ? "Close menu" : "Open menu"}
        data-mobile-nav-toggle=""
        onClick={() => setOpen((v) => !v)}
      >
        {open ? <X className="h-5 w-5" aria-hidden /> : <Menu className="h-5 w-5" aria-hidden />}
      </button>
      {open ? (
        <div id={panelId} className="absolute inset-x-0 top-full max-h-[calc(100dvh-4rem)] overflow-y-auto border-b border-zinc-800 bg-zinc-950 px-4 pb-5 pt-3 shadow-2xl" data-mobile-nav-panel="">
          <nav aria-label="Mobile" className="space-y-3">
            <ul className="space-y-1">
              {PRIMARY_NAV.map((item) => (
                <li key={item.href}>
                  <Link
                    href={item.href}
                    aria-current={isActive(pathname, item.href) ? "page" : undefined}
                    className={"flex min-h-[44px] items-center rounded-md px-3 py-2 text-sm hover:bg-zinc-800/70 " + (isActive(pathname, item.href) ? "bg-zinc-900 font-medium text-zinc-100" : "text-zinc-300")}
                  >
                    {item.label}
                  </Link>
                  {item.href === "/developers" ? (
                    <Link
                      href={KASRELAY_NAV.href}
                      aria-current={isActive(pathname, KASRELAY_NAV.href) ? "page" : undefined}
                      className="ml-3 mt-1 flex min-h-[44px] flex-col justify-center rounded-md border-l-2 border-kas-400/50 px-3 py-2 text-sm text-zinc-300 hover:bg-zinc-800/70"
                      data-mobile-kasrelay=""
                    >
                      <span className="font-medium">{KASRELAY_NAV.label}</span>
                      <span className="mt-0.5 text-xs text-zinc-400">{KASRELAY_NAV.description}</span>
                    </Link>
                  ) : null}
                </li>
              ))}
            </ul>
            <div className="grid gap-2 border-t border-zinc-800 pt-3">
              <Link
                href={authLink.href}
                aria-current={isActive(pathname, authLink.href) ? "page" : undefined}
                data-mobile-auth-link=""
                className={"flex min-h-[44px] items-center justify-center rounded-md border px-3 py-2 text-sm font-medium transition " + (isActive(pathname, authLink.href) ? "border-kas-500/60 bg-kas-500/10 text-kas-200" : "border-zinc-700 bg-zinc-900 text-zinc-100 hover:border-zinc-500")}
              >
                {authLink.label}
              </Link>
            </div>
          </nav>
        </div>
      ) : null}
    </div>
  );
}

"use client";

import { ChevronDown, Menu, X } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useId, useRef, useState } from "react";
import { DESKTOP_NAV_AFTER, DESKTOP_NAV_BEFORE, DEVELOPERS_NAV, FOOTER_GROUPS, PRIMARY_NAV } from "@/lib/site-nav";

function isActive(pathname: string, href: string): boolean {
  return href === "/" ? pathname === "/" : pathname === href || pathname.startsWith(href + "/");
}

/** Desktop header links in one row, with a Developers dropdown (click, keyboard and Escape friendly). */
export function DesktopNav() {
  const pathname = usePathname() ?? "/";
  const [open, setOpen] = useState(false);
  const menuId = useId();
  const wrapRef = useRef<HTMLDivElement>(null);
  const devActive = DEVELOPERS_NAV.some((item) => isActive(pathname, item.href));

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
    "rounded-md px-3 py-2 transition hover:bg-zinc-800/70 hover:text-zinc-100 " + (active ? "text-zinc-100" : "text-zinc-400");

  return (
    <nav aria-label="Main" className="hidden items-center gap-1 text-sm lg:flex" data-desktop-nav="">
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
          Developers
          <ChevronDown className={"h-4 w-4 transition " + (open ? "rotate-180" : "")} aria-hidden />
        </button>
        {open ? (
          <div id={menuId} className="absolute left-0 top-full z-40 mt-2 w-48 rounded-lg border border-zinc-800 bg-zinc-950 p-1.5 shadow-2xl" data-developers-menu="">
            <ul>
              {DEVELOPERS_NAV.map((item) => (
                <li key={item.href}>
                  <Link
                    href={item.href}
                    aria-current={isActive(pathname, item.href) ? "page" : undefined}
                    className={"block rounded-md px-3 py-2 hover:bg-zinc-800/70 hover:text-zinc-100 " + (isActive(pathname, item.href) ? "text-zinc-100" : "text-zinc-300")}
                  >
                    {item.label}
                  </Link>
                </li>
              ))}
            </ul>
          </div>
        ) : null}
      </div>
      {DESKTOP_NAV_AFTER.map((item) => (
        <Link key={item.href} href={item.href} aria-current={isActive(pathname, item.href) ? "page" : undefined} className={linkClass(isActive(pathname, item.href))}>
          {item.label}
        </Link>
      ))}
    </nav>
  );
}

/** Mobile menu: one tap opens it, a second tap reaches any page (primary links plus every footer group). */
export function MobileNav() {
  const pathname = usePathname() ?? "/";
  const [open, setOpen] = useState(false);
  const panelId = useId();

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
        <div id={panelId} className="absolute inset-x-0 top-full max-h-[calc(100dvh-4rem)] overflow-y-auto border-b border-zinc-800 bg-zinc-950 px-4 pb-6 pt-2 shadow-2xl" data-mobile-nav-panel="">
          <nav aria-label="Mobile">
            <ul className="grid grid-cols-2 gap-1">
              {PRIMARY_NAV.map((item) => (
                <li key={item.href}>
                  <Link
                    href={item.href}
                    aria-current={isActive(pathname, item.href) ? "page" : undefined}
                    className={"block rounded-md px-3 py-2.5 text-sm hover:bg-zinc-800/70 " + (isActive(pathname, item.href) ? "bg-zinc-900 text-zinc-100" : "text-zinc-300")}
                  >
                    {item.label}
                  </Link>
                </li>
              ))}
            </ul>
            <div className="mt-3 grid grid-cols-2 gap-x-4 gap-y-3 border-t border-zinc-800 pt-3">
              {FOOTER_GROUPS.map((group) => (
                <div key={group.title} className="min-w-0">
                  <p className="px-3 text-[11px] font-medium uppercase tracking-wide text-zinc-500">{group.title}</p>
                  <ul className="mt-1">
                    {group.links.map((item) => (
                      <li key={item.href}>
                        <a href={item.href} className="block truncate rounded-md px-3 py-1.5 text-sm text-zinc-400 hover:bg-zinc-800/70 hover:text-zinc-100">
                          {item.label}
                        </a>
                      </li>
                    ))}
                  </ul>
                </div>
              ))}
            </div>
          </nav>
        </div>
      ) : null}
    </div>
  );
}

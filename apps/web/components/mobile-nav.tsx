"use client";

import { Menu, X } from "lucide-react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useId, useState } from "react";
import { FOOTER_GROUPS, PRIMARY_NAV } from "@/lib/site-nav";

function isActive(pathname: string, href: string): boolean {
  return href === "/" ? pathname === "/" : pathname === href || pathname.startsWith(href + "/");
}

/** Desktop header links with the current page highlighted. */
export function DesktopNav() {
  const pathname = usePathname() ?? "/";
  return (
    <nav aria-label="Main" className="hidden items-center gap-1 text-sm lg:flex">
      {PRIMARY_NAV.map((item) => (
        <Link
          key={item.href}
          href={item.href}
          aria-current={isActive(pathname, item.href) ? "page" : undefined}
          className={"rounded-md px-3 py-1.5 transition hover:bg-zinc-800/70 hover:text-zinc-100 " + (isActive(pathname, item.href) ? "text-zinc-100" : "text-zinc-400")}
        >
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
        className="btn-ghost h-10 w-10 p-0"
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

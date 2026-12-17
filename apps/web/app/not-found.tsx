import Link from "next/link";
import { PRIMARY_NAV } from "@/lib/site-nav";

export default function NotFound() {
  return (
    <div className="mx-auto max-w-2xl px-4 py-20 text-center">
      <p className="font-mono text-sm text-kas-400">404</p>
      <h1 className="mt-2 text-3xl font-bold tracking-tight text-zinc-50">Page not found</h1>
      <p className="mt-4 text-zinc-400">This page does not exist or has moved. Try one of these instead.</p>
      <div className="mt-8 flex flex-wrap justify-center gap-3">
        <Link href="/" className="btn-primary">
          Home
        </Link>
        <Link href="/docs" className="btn-secondary">
          Docs
        </Link>
        <Link href="/contact" className="btn-secondary">
          Contact
        </Link>
      </div>
      <ul className="mt-10 flex flex-wrap justify-center gap-x-4 gap-y-2 text-sm">
        {PRIMARY_NAV.map((item) => (
          <li key={item.href}>
            <Link href={item.href} className="text-zinc-400 hover:text-zinc-100">
              {item.label}
            </Link>
          </li>
        ))}
      </ul>
    </div>
  );
}

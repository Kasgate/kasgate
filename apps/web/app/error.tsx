"use client";

import Link from "next/link";
import { EmailOffText } from "@/components/email-off";

export default function ErrorPage({ reset }: { error: Error & { digest?: string }; reset: () => void }) {
  return (
    <div className="mx-auto max-w-2xl px-4 py-20 text-center">
      <p className="font-mono text-sm text-amber-400">Something went wrong</p>
      <h1 className="mt-2 text-3xl font-bold tracking-tight text-zinc-50">This page could not load</h1>
      <p className="mt-4 text-zinc-400">No payment was made by this error. Try again, or go back to the home page. If it keeps happening, email <EmailOffText text="support@kasgate.app" />.</p>
      <div className="mt-8 flex flex-wrap justify-center gap-3">
        <button type="button" className="btn-primary" onClick={() => reset()}>
          Try again
        </button>
        <Link href="/" className="btn-secondary">
          Home
        </Link>
        <Link href="/contact" className="btn-secondary">
          Contact
        </Link>
      </div>
    </div>
  );
}

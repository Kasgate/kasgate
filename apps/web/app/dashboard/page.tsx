import type { Metadata } from "next";
import { redirect } from "next/navigation";
import { DashboardClient } from "@/components/dashboard-client";
import { isFiatSellEnabled } from "@/lib/server/fiat-redirect";
import { readSessionToken } from "@/lib/server/session";

export const metadata: Metadata = { title: "Dashboard" };
export const dynamic = "force-dynamic";

export default async function DashboardPage({ searchParams }: { searchParams: Promise<Record<string, string | string[] | undefined>> }) {
  const token = await readSessionToken();
  if (!token) {
    // Keep the query string (for example ?tab=showcase) so sign in returns to the same dashboard view.
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(await searchParams)) {
      if (typeof value === "string" && /^[A-Za-z0-9_-]{1,40}$/.test(key) && /^[A-Za-z0-9_.-]{0,80}$/.test(value)) params.set(key, value);
    }
    const qs = params.toString();
    redirect(qs ? "/login?next=" + encodeURIComponent("/dashboard?" + qs) : "/login");
  }
  return <DashboardClient sellKasEnabled={isFiatSellEnabled()} />;
}

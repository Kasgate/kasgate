import { offlineHealthFeed, parsePublicHealthFeed } from "@/lib/gatekeeper";

export const dynamic = "force-dynamic";

const FETCH_TIMEOUT_MS = 4000;

function resolveHealthUrl(): string | null {
  const raw = process.env.GATEKEEPER_HEALTH_URL?.trim();
  if (!raw) return null;
  try {
    const parsed = new URL(raw);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return parsed.toString();
  } catch {
    return null;
  }
}

export async function GET(): Promise<Response> {
  const url = resolveHealthUrl();
  if (!url) {
    return Response.json(offlineHealthFeed(), {
      headers: { "Cache-Control": "no-store" },
    });
  }

  try {
    const res = await fetch(url, {
      method: "GET",
      headers: { Accept: "application/json" },
      cache: "no-store",
      signal: AbortSignal.timeout(FETCH_TIMEOUT_MS),
    });

    if (!res.ok) {
      return Response.json(offlineHealthFeed(), {
        headers: { "Cache-Control": "no-store" },
      });
    }

    const data: unknown = await res.json();
    const feed = parsePublicHealthFeed(data);
    if (!feed) {
      return Response.json(offlineHealthFeed(), {
        headers: { "Cache-Control": "no-store" },
      });
    }

    return Response.json(feed, {
      headers: { "Cache-Control": "public, max-age=15, stale-while-revalidate=30" },
    });
  } catch {
    return Response.json(offlineHealthFeed(), {
      headers: { "Cache-Control": "no-store" },
    });
  }
}

import "server-only";
import { offlineHealthFeed, parsePublicHealthFeed } from "../gatekeeper";

/**
 * GET /api/gatekeeper/health: the public Gatekeeper canary feed (GATEKEEPER_HEALTH_URL), validated before it is
 * cached. Redirects are never followed (redirect: "manual"; any 3xx is a clean 502), the body is read through a 64 KB
 * streaming cap, and every other upstream problem falls back to the offline feed with no-store.
 */

export const GATEKEEPER_HEALTH_TIMEOUT_MS = 4000;
export const GATEKEEPER_HEALTH_MAX_BYTES = 64 * 1024;
const NO_STORE = { "Cache-Control": "no-store" } as const;
const FEED_CACHE = "public, max-age=15, stale-while-revalidate=30";

export function resolveHealthUrl(raw: string | undefined = process.env.GATEKEEPER_HEALTH_URL): string | null {
  const value = raw?.trim();
  if (!value) return null;
  try {
    const parsed = new URL(value);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return parsed.toString();
  } catch {
    return null;
  }
}

class TooLarge extends Error {}

async function readCappedText(response: Response, maxBytes: number): Promise<string> {
  const declared = Number(response.headers.get("content-length") ?? "");
  if (Number.isFinite(declared) && declared > maxBytes) {
    await response.body?.cancel().catch(() => undefined);
    throw new TooLarge();
  }
  if (!response.body) return "";
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maxBytes) {
      await reader.cancel().catch(() => undefined);
      throw new TooLarge();
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
}

function offline(status = 200): Response {
  return Response.json(offlineHealthFeed(), { status, headers: NO_STORE });
}

export interface HealthProxyOptions {
  url?: string | null;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
  maxBytes?: number;
}

export async function proxyGatekeeperHealth(opts: HealthProxyOptions = {}): Promise<Response> {
  const url = opts.url === undefined ? resolveHealthUrl() : opts.url;
  if (!url) return offline();
  try {
    const res = await (opts.fetchImpl ?? fetch)(url, {
      method: "GET",
      headers: { Accept: "application/json" },
      cache: "no-store",
      redirect: "manual",
      signal: AbortSignal.timeout(opts.timeoutMs ?? GATEKEEPER_HEALTH_TIMEOUT_MS),
    });
    // redirect: "manual" surfaces a 3xx (or an opaque redirect with status 0): never follow it.
    if (res.type === "opaqueredirect" || (res.status >= 300 && res.status < 400)) {
      await res.body?.cancel().catch(() => undefined);
      return offline(502);
    }
    if (!res.ok) {
      await res.body?.cancel().catch(() => undefined);
      return offline();
    }
    let text: string;
    try {
      text = await readCappedText(res, opts.maxBytes ?? GATEKEEPER_HEALTH_MAX_BYTES);
    } catch (error) {
      return error instanceof TooLarge ? offline(502) : offline();
    }
    const feed = parsePublicHealthFeed(JSON.parse(text) as unknown);
    if (!feed) return offline();
    return Response.json(feed, { headers: { "Cache-Control": FEED_CACHE } });
  } catch {
    return offline();
  }
}

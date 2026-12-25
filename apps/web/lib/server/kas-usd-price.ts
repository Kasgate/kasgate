import "server-only";
import { parseGatewayKasUsd, type KasUsdPriceResponse } from "../kas-usd-price";
import { resolveOpenApiBase } from "./openapi-proxy";

/**
 * Server side live KAS/USD rate for GET /api/kas-price. Reads the gateway's public GET /v1/pay/config
 * (kas_usd_rate, only when kas_usd_rate_source is "oracle") with a short timeout, no redirects and a small
 * in memory TTL cache. Any upstream problem resolves to "unavailable"; the route always answers 200 so the
 * browser never logs a failed request.
 */

export const KAS_USD_TTL_MS = 60_000;
/** Failures are cached briefly so an unreachable gateway is not hammered, but recovery is quick. */
export const KAS_USD_FAILURE_TTL_MS = 10_000;
export const KAS_USD_TIMEOUT_MS = 4_000;
export const KAS_USD_MAX_BYTES = 64 * 1024;
export const KAS_USD_CACHE_CONTROL = "public, max-age=60, stale-while-revalidate=120";
const UPSTREAM_PATH = "/v1/pay/config";

export interface KasUsdLoaderOptions {
  baseUrl?: string | null;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
  now?: () => number;
}

interface CacheEntry {
  value: number | null;
  expiresAt: number;
}

let cache: CacheEntry | null = null;
let inflight: Promise<number | null> | null = null;

/** Test helper: drop the in memory cache. */
export function resetKasUsdCache(): void {
  cache = null;
  inflight = null;
}

async function readCapped(response: Response, maxBytes: number): Promise<string | null> {
  const declared = Number(response.headers.get("content-length") ?? "");
  if (Number.isFinite(declared) && declared > maxBytes) {
    await response.body?.cancel().catch(() => undefined);
    return null;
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
      return null;
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return null;
  }
}

/** One uncached upstream read. Never throws. */
export async function loadKasUsdFromGateway(opts: KasUsdLoaderOptions = {}): Promise<number | null> {
  const base = opts.baseUrl === undefined ? resolveOpenApiBase() : opts.baseUrl;
  if (!base) return null;
  const fetchImpl = opts.fetchImpl ?? fetch;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), opts.timeoutMs ?? KAS_USD_TIMEOUT_MS);
  try {
    const response = await fetchImpl(base.replace(/\/+$/, "") + UPSTREAM_PATH, {
      method: "GET",
      headers: { Accept: "application/json" },
      cache: "no-store",
      redirect: "error",
      signal: controller.signal,
    });
    if (response.status !== 200) {
      await response.body?.cancel().catch(() => undefined);
      return null;
    }
    const text = await readCapped(response, KAS_USD_MAX_BYTES);
    if (text === null) return null;
    return parseGatewayKasUsd(JSON.parse(text) as unknown);
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

/** Cached live rate (TTL 60 s on success, 10 s on failure), with concurrent callers sharing one upstream read. */
export async function getLiveKasUsd(opts: KasUsdLoaderOptions = {}): Promise<number | null> {
  const now = opts.now ?? Date.now;
  if (cache && cache.expiresAt > now()) return cache.value;
  if (inflight) return inflight;
  inflight = loadKasUsdFromGateway(opts)
    .then((value) => {
      cache = { value, expiresAt: now() + (value === null ? KAS_USD_FAILURE_TTL_MS : KAS_USD_TTL_MS) };
      return value;
    })
    .finally(() => {
      inflight = null;
    });
  return inflight;
}

export function kasUsdResponseBody(rate: number | null): KasUsdPriceResponse {
  return rate === null ? { available: false, kas_usd: null } : { available: true, kas_usd: rate };
}

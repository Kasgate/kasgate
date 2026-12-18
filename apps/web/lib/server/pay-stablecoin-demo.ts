import "server-only";
import { demoDisabledResponse, serverDemoFlowsEnabled } from "@/lib/demo-gate";
import { clientIpFromForwardedFor, parseTrustedProxyHops } from "./client-ip";
import { opsError } from "./pay-ops-proxy";
import {
  stablecoinConfig,
  stablecoinCreateSettlement,
  stablecoinQuote,
  stablecoinReadSettlement,
  stablecoinSyncSettlement,
} from "./pay-stablecoin-proxy";

/**
 * Public TN10 /pay demo proxy for /api/pay/demo/stablecoin/*.
 *
 * Forwards /pay demo stablecoin quotes (and mock TN10 settlement reads/creates) to the gateway using the
 * server-side KASGATE_DEMO_STABLECOIN_API_KEY env var (never exposed to the browser). Strictly rate-limited
 * per client IP and restricted to same-origin POSTs so third-party sites cannot abuse the demo key.
 */

const TRUSTED_PROXY_HOPS = parseTrustedProxyHops(process.env.TRUSTED_PROXY_HOPS);
const WINDOW_MS = 60_000;
const MAX_REQUESTS_PER_WINDOW = 30;
const MAX_TRACKED_IPS = 2048;

interface WindowEntry {
  count: number;
  resetAt: number;
}

const ipBuckets = new Map<string, WindowEntry>();

function demoBearer(): string | null {
  const key = process.env.KASGATE_DEMO_STABLECOIN_API_KEY?.trim();
  return key ? key : null;
}

function clientIp(request: Request): string {
  const xff = request.headers.get("x-forwarded-for");
  if (TRUSTED_PROXY_HOPS > 0) {
    const derived = clientIpFromForwardedFor(xff, TRUSTED_PROXY_HOPS);
    if (derived) return derived;
  }
  const first = xff?.split(",")[0]?.trim();
  return first || request.headers.get("x-real-ip")?.trim() || "unknown";
}

function checkRateLimit(request: Request): Response | null {
  const now = Date.now();
  const ip = clientIp(request);
  const existing = ipBuckets.get(ip);
  if (existing && existing.resetAt > now) {
    if (existing.count >= MAX_REQUESTS_PER_WINDOW) {
      const retryAfter = Math.max(1, Math.ceil((existing.resetAt - now) / 1000));
      return new Response(
        JSON.stringify({ error: "Demo quote rate limit exceeded. Try again shortly.", code: "rate_limited" }),
        {
          status: 429,
          headers: {
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "no-store",
            "Retry-After": String(retryAfter),
          },
        },
      );
    }
    existing.count += 1;
    return null;
  }
  if (ipBuckets.size >= MAX_TRACKED_IPS) {
    for (const [k, v] of ipBuckets) {
      if (v.resetAt <= now) ipBuckets.delete(k);
    }
    if (ipBuckets.size >= MAX_TRACKED_IPS) ipBuckets.clear();
  }
  ipBuckets.set(ip, { count: 1, resetAt: now + WINDOW_MS });
  return null;
}

function checkSameOrigin(request: Request): Response | null {
  const origin = request.headers.get("origin");
  if (!origin) return null;
  const host = request.headers.get("x-forwarded-host") || request.headers.get("host");
  if (!host) return opsError("Forbidden origin.", 403, "forbidden_origin");
  try {
    const parsed = new URL(origin);
    if (parsed.host.toLowerCase() !== (host.split(",")[0] ?? "").trim().toLowerCase()) {
      return opsError("Demo stablecoin endpoint is same-origin only.", 403, "forbidden_origin");
    }
  } catch {
    return opsError("Invalid origin header.", 403, "forbidden_origin");
  }
  return null;
}

function guardDemoRequest(request: Request, requireSameOrigin: boolean): { ok: true; bearer: string } | { ok: false; response: Response } {
  // Mainnet Beta: the public /pay demo proxy does not exist (404), before any origin, rate-limit or key check.
  if (!serverDemoFlowsEnabled()) return { ok: false, response: demoDisabledResponse() };
  if (requireSameOrigin) {
    const originErr = checkSameOrigin(request);
    if (originErr) return { ok: false, response: originErr };
  }
  const limited = checkRateLimit(request);
  if (limited) return { ok: false, response: limited };
  const bearer = demoBearer();
  if (!bearer) return { ok: false, response: opsError("Demo stablecoin quotes are not enabled on this host.", 503, "stablecoin_settlement_disabled") };
  return { ok: true, bearer };
}

export function demoStablecoinConfig(): Promise<Response> {
  return stablecoinConfig();
}

export async function demoStablecoinQuote(request: Request): Promise<Response> {
  const gate = guardDemoRequest(request, true);
  if (!gate.ok) return gate.response;
  return stablecoinQuote(request, gate.bearer);
}

export async function demoStablecoinCreateSettlement(request: Request): Promise<Response> {
  const gate = guardDemoRequest(request, true);
  if (!gate.ok) return gate.response;
  return stablecoinCreateSettlement(request, gate.bearer);
}

export async function demoStablecoinReadSettlement(id: string, request: Request): Promise<Response> {
  const gate = guardDemoRequest(request, false);
  if (!gate.ok) return gate.response;
  return stablecoinReadSettlement(id, gate.bearer);
}

export async function demoStablecoinSyncSettlement(id: string, request: Request): Promise<Response> {
  const gate = guardDemoRequest(request, true);
  if (!gate.ok) return gate.response;
  return stablecoinSyncSettlement(id, gate.bearer);
}

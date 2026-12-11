import "server-only";

/**
 * Same-origin TN10 covenant parameters: GET /api/covenants/params proxies the gateway's /v1/covenants/params, and the
 * /docs/covenants page reads the same document server-side. The upstream is fetched with a timeout and a streaming byte
 * cap, redirects are refused, and the payload must be a JSON object for kaspa:testnet-10, so an error object is never
 * cached publicly. Every failure is a clean 502 JSON body that never names the upstream URL.
 */

export const COVENANT_PARAMS_NETWORK = "kaspa:testnet-10";
export const COVENANT_PARAMS_CACHE_CONTROL = "public, max-age=60";
export const COVENANT_PARAMS_TIMEOUT_MS = 8_000;
/** Short budget while rendering the docs page, so an unreachable gateway never stalls a build or a revalidation. */
export const COVENANT_PARAMS_SSR_TIMEOUT_MS = 2_500;
/** A parameters document is a few hundred bytes today; 256 KiB stops a runaway upstream from exhausting memory. */
export const COVENANT_PARAMS_MAX_BYTES = 256 * 1024;

const UPSTREAM_PATH = "/v1/covenants/params";
/** Same default as GATEWAY_INTERNAL_URL in ./gateway.ts (not imported: that module needs a request context). */
const DEFAULT_GATEWAY_URL = "http://gateway:8000";

export type CovenantParams = Record<string, unknown> & { network: typeof COVENANT_PARAMS_NETWORK };

/**
 * Testnet-10 defaults shown when the gateway is unreachable. KAS only; mainnet parameters are reserved for launch.
 * The 36,000 DAA score unbonding cooldown is about one hour at the testnet-10 block rate.
 */
export const STATIC_TN10_COVENANT_PARAMS = {
  network: COVENANT_PARAMS_NETWORK,
  asset: "KAS",
  streaming: {
    domain_separator: "KasGate-Streaming-Vault-v1",
    close_paths: ["coop_close", "batch_close", "refund"],
  },
  staking: {
    min_stake_sompi: 1_000_000_000,
    unbond_age_daa: 36_000,
    slash_paths: ["slash"],
  },
  vouchers: {
    transfer_domain_separator: "KasGate-Compute-Voucher-Transfer-v1",
    asset: "KAS",
  },
} as const satisfies CovenantParams;

type Env = Record<string, string | undefined>;

/** First of GATEWAY_INTERNAL_URL, NEXT_PUBLIC_GATEWAY_URL, then the internal default, that is an http(s) URL. */
export function resolveCovenantParamsBase(env: Env = process.env): string | null {
  const candidates = [env.GATEWAY_INTERNAL_URL, env.NEXT_PUBLIC_GATEWAY_URL, DEFAULT_GATEWAY_URL];
  for (const raw of candidates) {
    const value = raw?.trim();
    if (!value) continue;
    try {
      const url = new URL(value);
      if (url.protocol !== "http:" && url.protocol !== "https:") return null;
      return value.replace(/\/+$/, "");
    } catch {
      return null;
    }
  }
  return null;
}

export class CovenantParamsUpstreamError extends Error {}

/** Reads at most maxBytes from the body, cancelling the stream as soon as it passes the cap. */
async function readCapped(response: Response, maxBytes: number): Promise<Uint8Array> {
  const declared = Number(response.headers.get("content-length") ?? "");
  if (Number.isFinite(declared) && declared > maxBytes) throw new CovenantParamsUpstreamError("too large");
  if (!response.body) return new Uint8Array(0);
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maxBytes) {
      await reader.cancel().catch(() => undefined);
      throw new CovenantParamsUpstreamError("too large");
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return bytes;
}

/** Parses and checks the document: a non-array JSON object for kaspa:testnet-10. Throws CovenantParamsUpstreamError. */
export function validateCovenantParamsText(text: string): CovenantParams {
  const trimmed = text.trim();
  if (trimmed === "") throw new CovenantParamsUpstreamError("empty");
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    throw new CovenantParamsUpstreamError("invalid json");
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new CovenantParamsUpstreamError("not an object");
  if ((parsed as Record<string, unknown>).network !== COVENANT_PARAMS_NETWORK) throw new CovenantParamsUpstreamError("wrong network");
  return parsed as CovenantParams;
}

export interface CovenantParamsOptions {
  baseUrl?: string | null;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
  maxBytes?: number;
  /** Next.js fetch cache hint (the docs page passes a revalidate window; the API route leaves it unset). */
  nextRevalidate?: number;
}

/** Fetches, caps and validates the upstream document. Throws CovenantParamsUpstreamError (or an abort) on any problem. */
export async function fetchCovenantParams(opts: CovenantParamsOptions = {}): Promise<CovenantParams> {
  const base = opts.baseUrl === undefined ? resolveCovenantParamsBase() : opts.baseUrl;
  if (!base) throw new CovenantParamsUpstreamError("no gateway url");
  const fetchImpl = opts.fetchImpl ?? fetch;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), opts.timeoutMs ?? COVENANT_PARAMS_TIMEOUT_MS);
  try {
    const init: RequestInit & { next?: { revalidate: number } } = {
      method: "GET",
      headers: { Accept: "application/json" },
      redirect: "error",
      signal: controller.signal,
    };
    if (opts.nextRevalidate === undefined) init.cache = "no-store";
    else init.next = { revalidate: opts.nextRevalidate };
    const response = await fetchImpl(base + UPSTREAM_PATH, init);
    if (response.status !== 200) {
      await response.body?.cancel().catch(() => undefined);
      throw new CovenantParamsUpstreamError("bad status");
    }
    const bytes = await readCapped(response, opts.maxBytes ?? COVENANT_PARAMS_MAX_BYTES);
    return validateCovenantParamsText(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  } finally {
    clearTimeout(timer);
  }
}

function upstreamUnavailable(): Response {
  const body = {
    error: "upstream_unavailable",
    message: "The testnet-10 covenant parameters are temporarily unavailable. Try again shortly.",
  };
  return new Response(JSON.stringify(body), {
    status: 502,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

/** GET /api/covenants/params: the validated gateway document, cached for a minute; 502 JSON on any upstream problem. */
export async function proxyCovenantParams(opts: CovenantParamsOptions = {}): Promise<Response> {
  try {
    const params = await fetchCovenantParams(opts);
    return new Response(JSON.stringify(params), {
      status: 200,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": COVENANT_PARAMS_CACHE_CONTROL,
        "Access-Control-Allow-Origin": "*",
        "X-Content-Type-Options": "nosniff",
      },
    });
  } catch {
    return upstreamUnavailable();
  }
}

export type LoadedCovenantParams =
  | { source: "live"; params: CovenantParams }
  | { source: "fallback"; params: CovenantParams };

/**
 * Server-side loader for /docs/covenants: the live gateway document when it is reachable (short timeout), otherwise the
 * static testnet-10 defaults. It never throws, so the page renders without a browser-visible error either way.
 */
export async function loadCovenantParams(opts: CovenantParamsOptions = {}): Promise<LoadedCovenantParams> {
  try {
    const params = await fetchCovenantParams({ timeoutMs: COVENANT_PARAMS_SSR_TIMEOUT_MS, nextRevalidate: 60, ...opts });
    return { source: "live", params };
  } catch {
    return { source: "fallback", params: STATIC_TN10_COVENANT_PARAMS };
  }
}

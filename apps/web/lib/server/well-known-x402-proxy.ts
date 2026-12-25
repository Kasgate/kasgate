import "server-only";
import { resolveOpenApiBase } from "./openapi-proxy";

/**
 * Same origin x402 discovery: GET /.well-known/x402 proxies the active gateway's GET /.well-known/x402 so agents can
 * discover the catalog on this site. The upstream is fetched server side with a timeout and a byte cap, the payload
 * must be a JSON object, and every failure is a clean 502 JSON body that never names the upstream URL or error.
 */

export const X402_CACHE_CONTROL = "public, max-age=60, stale-while-revalidate=300";
export const X402_TIMEOUT_MS = 8_000;
/** Generous for the catalog page yet small enough that a runaway upstream can't exhaust memory. */
export const X402_MAX_BYTES = 4 * 1024 * 1024;
export const X402_CONTENT_TYPE = "application/json; charset=utf-8";

const UPSTREAM_PATH = "/.well-known/x402";

export interface WellKnownX402ProxyOptions {
  baseUrl?: string | null;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
  maxBytes?: number;
}

class X402UpstreamError extends Error {}

function unavailable(): Response {
  return new Response(JSON.stringify({ error: "x402_discovery_unavailable" }), {
    status: 502,
    headers: {
      "Content-Type": X402_CONTENT_TYPE,
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

/** Reads at most maxBytes from the body, cancelling the stream as soon as it passes the cap. */
async function readCapped(response: Response, maxBytes: number): Promise<Uint8Array> {
  const declared = Number(response.headers.get("content-length") ?? "");
  if (Number.isFinite(declared) && declared > maxBytes) throw new X402UpstreamError("too large");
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
      throw new X402UpstreamError("too large");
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

/** Throws unless the text is a JSON object (the gateway catalog page). */
export function validateX402Json(text: string): void {
  const trimmed = text.trim();
  if (trimmed === "") throw new X402UpstreamError("empty");
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    throw new X402UpstreamError("invalid json");
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new X402UpstreamError("not an object");
}

/** Fetches, caps, validates, and re-serves the gateway x402 discovery document; 502 JSON on any upstream problem. */
export async function proxyWellKnownX402(opts: WellKnownX402ProxyOptions = {}): Promise<Response> {
  const base = opts.baseUrl === undefined ? resolveOpenApiBase() : opts.baseUrl;
  if (!base) return unavailable();
  const fetchImpl = opts.fetchImpl ?? fetch;
  const timeoutMs = opts.timeoutMs ?? X402_TIMEOUT_MS;
  const maxBytes = opts.maxBytes ?? X402_MAX_BYTES;

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetchImpl(base + UPSTREAM_PATH, {
      method: "GET",
      headers: { Accept: "application/json" },
      cache: "no-store",
      redirect: "error",
      signal: controller.signal,
    });
    if (response.status !== 200) {
      await response.body?.cancel().catch(() => undefined);
      return unavailable();
    }
    const bytes = await readCapped(response, maxBytes);
    const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    validateX402Json(text);
    return new Response(text, {
      status: 200,
      headers: {
        "Content-Type": X402_CONTENT_TYPE,
        "Cache-Control": X402_CACHE_CONTROL,
        "Access-Control-Allow-Origin": "*",
        "X-Content-Type-Options": "nosniff",
      },
    });
  } catch {
    return unavailable();
  } finally {
    clearTimeout(timer);
  }
}

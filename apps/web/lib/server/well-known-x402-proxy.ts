import "server-only";
import { resolveOpenApiBase } from "./openapi-proxy";

/**
 * Same origin /.well-known discovery: GET /.well-known/x402, GET /.well-known/kasrelay.json, and
 * GET /.well-known/kasgate-keys.json proxy the active gateway's matching /.well-known document so agents can discover
 * them on this site. The upstream is fetched server side with a timeout and a byte cap, the payload must be a JSON
 * object, and the raw upstream text is re-served unchanged so large integers keep full precision. Every failure is a
 * clean 502 JSON body that never names the upstream URL or error.
 */

export type WellKnownDocument = "x402" | "kasrelay.json" | "kasgate-keys.json";

export const WELL_KNOWN_CACHE_CONTROL = "public, max-age=60, stale-while-revalidate=300";
export const WELL_KNOWN_TIMEOUT_MS = 8_000;
/** Generous for a discovery document yet small enough that a runaway upstream can't exhaust memory. */
export const WELL_KNOWN_MAX_BYTES = 4 * 1024 * 1024;
export const WELL_KNOWN_CONTENT_TYPE = "application/json; charset=utf-8";

/** Backwards compatible aliases for the original x402 proxy. */
export const X402_CACHE_CONTROL = WELL_KNOWN_CACHE_CONTROL;
export const X402_TIMEOUT_MS = WELL_KNOWN_TIMEOUT_MS;
export const X402_MAX_BYTES = WELL_KNOWN_MAX_BYTES;
export const X402_CONTENT_TYPE = WELL_KNOWN_CONTENT_TYPE;

const DOCUMENTS: Record<WellKnownDocument, { path: string; error: string }> = {
  x402: { path: "/.well-known/x402", error: "x402_discovery_unavailable" },
  "kasrelay.json": { path: "/.well-known/kasrelay.json", error: "kasrelay_discovery_unavailable" },
  "kasgate-keys.json": { path: "/.well-known/kasgate-keys.json", error: "kasgate_keys_unavailable" },
};

export interface WellKnownProxyOptions {
  baseUrl?: string | null;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
  maxBytes?: number;
}

export type WellKnownX402ProxyOptions = WellKnownProxyOptions;

class WellKnownUpstreamError extends Error {}

function unavailable(document: WellKnownDocument): Response {
  return new Response(JSON.stringify({ error: DOCUMENTS[document].error }), {
    status: 502,
    headers: {
      "Content-Type": WELL_KNOWN_CONTENT_TYPE,
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

/** Reads at most maxBytes from the body, cancelling the stream as soon as it passes the cap. */
async function readCapped(response: Response, maxBytes: number): Promise<Uint8Array> {
  const declared = Number(response.headers.get("content-length") ?? "");
  if (Number.isFinite(declared) && declared > maxBytes) throw new WellKnownUpstreamError("too large");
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
      throw new WellKnownUpstreamError("too large");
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

/** Throws unless the text is a JSON object. Parsing is only used to validate; the raw text is what gets served. */
export function validateWellKnownJson(text: string): void {
  const trimmed = text.trim();
  if (trimmed === "") throw new WellKnownUpstreamError("empty");
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    throw new WellKnownUpstreamError("invalid json");
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new WellKnownUpstreamError("not an object");
}

export const validateX402Json = validateWellKnownJson;

/** Fetches, caps, validates, and re-serves one gateway /.well-known JSON document; 502 JSON on any upstream problem. */
export async function proxyWellKnown(document: WellKnownDocument, opts: WellKnownProxyOptions = {}): Promise<Response> {
  const base = opts.baseUrl === undefined ? resolveOpenApiBase() : opts.baseUrl;
  if (!base) return unavailable(document);
  const fetchImpl = opts.fetchImpl ?? fetch;
  const timeoutMs = opts.timeoutMs ?? WELL_KNOWN_TIMEOUT_MS;
  const maxBytes = opts.maxBytes ?? WELL_KNOWN_MAX_BYTES;

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetchImpl(base + DOCUMENTS[document].path, {
      method: "GET",
      headers: { Accept: "application/json" },
      cache: "no-store",
      redirect: "error",
      signal: controller.signal,
    });
    if (response.status !== 200) {
      await response.body?.cancel().catch(() => undefined);
      return unavailable(document);
    }
    const bytes = await readCapped(response, maxBytes);
    const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    validateWellKnownJson(text);
    return new Response(text, {
      status: 200,
      headers: {
        "Content-Type": WELL_KNOWN_CONTENT_TYPE,
        "Cache-Control": WELL_KNOWN_CACHE_CONTROL,
        "Access-Control-Allow-Origin": "*",
        "X-Content-Type-Options": "nosniff",
      },
    });
  } catch {
    return unavailable(document);
  } finally {
    clearTimeout(timer);
  }
}

/** Fetches, caps, validates, and re-serves the gateway x402 discovery document; 502 JSON on any upstream problem. */
export async function proxyWellKnownX402(opts: WellKnownX402ProxyOptions = {}): Promise<Response> {
  return proxyWellKnown("x402", opts);
}

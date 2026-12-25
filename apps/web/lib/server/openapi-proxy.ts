import "server-only";
import { IS_TESTNET } from "../config";

/**
 * Same-origin OpenAPI 3.1 downloads: /openapi.json and /openapi.yaml proxy the gateway's /v1/openapi.json and
 * /v1/openapi.yaml so codegen tools can point at this site. The upstream is fetched server-side with a timeout and a
 * byte cap, its payload is validated and normalized for the active network, and every failure is a clean 502 JSON body
 * that never names the upstream URL.
 */

export type OpenApiFormat = "json" | "yaml";

export const OPENAPI_CACHE_CONTROL = "public, max-age=300, stale-while-revalidate=600";
export const OPENAPI_TIMEOUT_MS = 8_000;
/** Generous for a full spec (today's is well under 1 MB) yet small enough that a runaway upstream can't exhaust memory. */
export const OPENAPI_MAX_BYTES = 4 * 1024 * 1024;

export const OPENAPI_CONTENT_TYPES: Record<OpenApiFormat, string> = {
  json: "application/json; charset=utf-8",
  yaml: "application/yaml; charset=utf-8",
};

const UPSTREAM_PATHS: Record<OpenApiFormat, string> = {
  json: "/v1/openapi.json",
  yaml: "/v1/openapi.yaml",
};

/** Same default as GATEWAY_INTERNAL_URL in ./gateway.ts (not imported: that module needs a request context). */
const DEFAULT_GATEWAY_URL = "http://gateway:8000";
const PUBLIC_MAINNET_GATEWAY = "https://gw.kasgate.app";
const PUBLIC_TESTNET_GATEWAY = "https://gw-testnet.kasgate.app";
const PUBLIC_MAINNET_SITE = "https://kasgate.app";
const PUBLIC_TESTNET_SITE = "https://testnet.kasgate.app";

type Env = Record<string, string | undefined>;

/** First of GATEWAY_INTERNAL_URL, NEXT_PUBLIC_GATEWAY_URL, then the internal default, that is an http(s) URL. */
export function resolveOpenApiBase(env: Env = process.env): string | null {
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

export function publicOpenApiGateway(isTestnet: boolean = IS_TESTNET): string {
  return isTestnet ? PUBLIC_TESTNET_GATEWAY : PUBLIC_MAINNET_GATEWAY;
}

export class OpenApiUpstreamError extends Error {}

/** Reads at most maxBytes from the body, cancelling the stream as soon as it passes the cap. */
async function readCapped(response: Response, maxBytes: number): Promise<Uint8Array> {
  const declared = Number(response.headers.get("content-length") ?? "");
  if (Number.isFinite(declared) && declared > maxBytes) throw new OpenApiUpstreamError("too large");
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
      throw new OpenApiUpstreamError("too large");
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

const YAML_SPEC_LINE = /^(?:openapi\s*:\s*["']?3\.|swagger\s*:\s*["']?2\.)/m;

/** Throws OpenApiUpstreamError unless the text is a usable spec in the given format. */
export function validateOpenApiText(format: OpenApiFormat, text: string): void {
  const trimmed = text.trim();
  if (trimmed === "") throw new OpenApiUpstreamError("empty");
  if (format === "json") {
    let parsed: unknown;
    try {
      parsed = JSON.parse(trimmed);
    } catch {
      throw new OpenApiUpstreamError("invalid json");
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new OpenApiUpstreamError("not an object");
    const doc = parsed as Record<string, unknown>;
    const isSpec = (typeof doc.openapi === "string" && /^3\./.test(doc.openapi)) || typeof doc.swagger === "string";
    // An arbitrary JSON error object must never be cached publicly for 5 minutes as if it were the spec.
    if (!isSpec) throw new OpenApiUpstreamError("not an openapi document");
    return;
  }
  // An HTML error page or any other text is not a spec: require the top-level openapi:/swagger: version line.
  if (trimmed.startsWith("<") || !YAML_SPEC_LINE.test(text)) throw new OpenApiUpstreamError("not an openapi document");
}

function sanitizeStringForNetwork(value: string, isTestnet: boolean): string {
  const hasDagvault = value.toLowerCase().includes("dagvault.io");
  const hasMainnetLeak = !isTestnet && (value.toLowerCase().includes("gw-testnet.kasgate.app") || /testnet[- ]10 only/i.test(value));
  if (!hasDagvault && !hasMainnetLeak) return value;

  const gatewayUrl = publicOpenApiGateway(isTestnet);
  const siteUrl = isTestnet ? PUBLIC_TESTNET_SITE : PUBLIC_MAINNET_SITE;
  let out = value;
  if (hasDagvault) {
    out = out
      .replace(/https?:\/\/gw-kasgate\.dagvault\.io/gi, gatewayUrl)
      .replace(/gw-kasgate\.dagvault\.io/gi, gatewayUrl.replace(/^https?:\/\//, ""))
      .replace(/https?:\/\/(?:www\.)?kasgate\.dagvault\.io/gi, siteUrl)
      .replace(/https?:\/\/[a-z0-9.-]{0,64}dagvault\.io/gi, siteUrl)
      .replace(/dagvault\.io/gi, siteUrl.replace(/^https?:\/\//, ""));
  }
  if (hasMainnetLeak) {
    out = out
      .replace(/https?:\/\/gw-testnet\.kasgate\.app/gi, PUBLIC_MAINNET_GATEWAY)
      .replace(/Testnet-10 only/gi, "Kaspa Mainnet")
      .replace(/Testnet 10 only/gi, "Kaspa Mainnet");
  }
  return out;
}

function sanitizeJsonValue(value: unknown, isTestnet: boolean): unknown {
  if (typeof value === "string") return sanitizeStringForNetwork(value, isTestnet);
  if (Array.isArray(value)) return value.map((item) => sanitizeJsonValue(item, isTestnet));
  if (value && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      out[k] = sanitizeJsonValue(v, isTestnet);
    }
    return out;
  }
  return value;
}

/**
 * Normalizes any legacy hostnames (dagvault.io) and network-specific claims so Mainnet never advertises
 * dagvault.io or "Testnet-10 only" even if an upstream gateway serves an older spec file.
 */
export function sanitizeOpenApiText(format: OpenApiFormat, text: string, isTestnet: boolean = IS_TESTNET): string {
  if (format === "json") {
    const parsed = JSON.parse(text) as Record<string, unknown>;
    const sanitized = sanitizeJsonValue(parsed, isTestnet);
    return JSON.stringify(sanitized);
  }
  return sanitizeStringForNetwork(text, isTestnet);
}

export interface OpenApiProxyOptions {
  baseUrl?: string | null;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
  maxBytes?: number;
  isTestnet?: boolean;
}

function upstreamUnavailable(format: OpenApiFormat): Response {
  const body = {
    error: "upstream_unavailable",
    message: "The OpenAPI " + (format === "json" ? "JSON" : "YAML") + " document is temporarily unavailable. Try again shortly.",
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

async function fetchOneSpec(
  base: string,
  format: OpenApiFormat,
  fetchImpl: typeof fetch,
  timeoutMs: number,
  maxBytes: number,
  isTestnet: boolean,
): Promise<Response | null> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetchImpl(base + UPSTREAM_PATHS[format], {
      method: "GET",
      headers: { Accept: format === "json" ? "application/json" : "application/yaml, text/yaml;q=0.9, text/plain;q=0.5" },
      cache: "no-store",
      redirect: "manual",
      signal: controller.signal,
    });
    if (response.status !== 200) {
      await response.body?.cancel().catch(() => undefined);
      return null;
    }
    const bytes = await readCapped(response, maxBytes);
    const rawText = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    validateOpenApiText(format, rawText);
    const cleanText = sanitizeOpenApiText(format, rawText, isTestnet);
    return new Response(cleanText, {
      status: 200,
      headers: {
        "Content-Type": OPENAPI_CONTENT_TYPES[format],
        "Cache-Control": OPENAPI_CACHE_CONTROL,
        "Access-Control-Allow-Origin": "*",
        "X-Content-Type-Options": "nosniff",
      },
    });
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

/** Fetches, caps, validates, normalizes, and re-serves the gateway's OpenAPI document; 502 JSON on any upstream problem. */
export async function proxyOpenApi(format: OpenApiFormat, opts: OpenApiProxyOptions = {}): Promise<Response> {
  const base = opts.baseUrl === undefined ? resolveOpenApiBase() : opts.baseUrl;
  if (!base) return upstreamUnavailable(format);
  const fetchImpl = opts.fetchImpl ?? fetch;
  const maxBytes = opts.maxBytes ?? OPENAPI_MAX_BYTES;
  const timeoutMs = opts.timeoutMs ?? OPENAPI_TIMEOUT_MS;
  const isTestnet = opts.isTestnet ?? IS_TESTNET;

  const primary = await fetchOneSpec(base, format, fetchImpl, timeoutMs, maxBytes, isTestnet);
  if (primary) return primary;

  // When running without an explicit baseUrl and the default internal Docker DNS host is unreachable,
  // fall back to the live public network gateway so standalone deployments still serve the live spec.
  if (opts.baseUrl === undefined && base === DEFAULT_GATEWAY_URL) {
    const publicFallback = await fetchOneSpec(publicOpenApiGateway(isTestnet), format, fetchImpl, timeoutMs, maxBytes, isTestnet);
    if (publicFallback) return publicFallback;
  }

  return upstreamUnavailable(format);
}

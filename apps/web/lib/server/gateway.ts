import "server-only";
import { headers } from "next/headers";
import { parseGatewayJson } from "../safe-json";
import { clientIpFromForwardedFor, parseTrustedProxyHops } from "./client-ip";
import { extractErrorCode, extractErrorMessage } from "./gateway-errors";
import { DEMO_SETTLEMENT_TX_ID, TESTNET_EXPLORER_URL } from "../config";
import type { DirectoryManifest } from "../types";

export const GATEWAY_INTERNAL_URL = (process.env.GATEWAY_INTERNAL_URL ?? "http://gateway:8000").replace(/\/+$/, "");
/** Reverse proxies in front of this server whose X-Forwarded-For is trusted (README "Client IP"); 0 = none. */
const TRUSTED_PROXY_HOPS = parseTrustedProxyHops(process.env.TRUSTED_PROXY_HOPS);

export type GatewayResult<T> =
  | { ok: true; status: number; data: T }
  | { ok: false; status: number; message: string; code?: string; retryAfter?: number };

/** Whole seconds from a `Retry-After` header (the gateway sends seconds on 429/503), or undefined. */
export function parseRetryAfter(value: string | null): number | undefined {
  if (!value || !/^\d{1,5}$/.test(value.trim())) return undefined;
  return Number(value.trim());
}

interface GatewayRequest {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  /** Session token (`kgs_…`) sent as `Authorization: Bearer`. */
  bearer?: string;
  /** Pre-serialised JSON body. */
  body?: string;
  query?: Record<string, string | number | undefined>;
  accept?: string;
  revalidate?: number;
  /** Extra request headers chosen by the route handler (e.g. the validated buyer balance signature). */
  headers?: Record<string, string>;
}

/**
 * The browser's IP for the gateway's per-IP rate limits, derived from the inbound request (never the browser's own
 * X-Forwarded-For unless TRUSTED_PROXY_HOPS says a proxy we run set it). Undefined outside a request (build, cached
 * fetches) or when nothing can be trusted; the gateway then sees this server's address.
 */
async function forwardedClientIp(req: GatewayRequest): Promise<string | undefined> {
  if (TRUSTED_PROXY_HOPS === 0 || req.revalidate !== undefined) return undefined;
  try {
    return clientIpFromForwardedFor((await headers()).get("x-forwarded-for"), TRUSTED_PROXY_HOPS);
  } catch {
    return undefined;
  }
}

function buildUrl(path: string, query?: GatewayRequest["query"]): string {
  const url = new URL(`${GATEWAY_INTERNAL_URL}${path}`);
  if (query) {
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined) url.searchParams.set(key, String(value));
    }
  }
  return url.toString();
}

/**
 * Every call carries an `X-Forwarded-For` WE set: exactly the derived client IP, or none. The gateway honours it only
 * when this server's address is in its TRUSTED_PROXY_IPS (CONTRACT v2.13 "Client IP behind a proxy").
 */
function buildInit(req: GatewayRequest, clientIp: string | undefined): RequestInit & { next?: { revalidate: number } } {
  const outbound: Record<string, string> = { Accept: req.accept ?? "application/json" };
  if (req.bearer) outbound.Authorization = `Bearer ${req.bearer}`;
  if (req.body !== undefined) outbound["Content-Type"] = "application/json";
  if (clientIp) outbound["X-Forwarded-For"] = clientIp;
  if (req.headers) Object.assign(outbound, req.headers);
  const init: RequestInit & { next?: { revalidate: number } } = {
    method: req.method ?? "GET",
    headers: outbound,
    body: req.body,
    signal: AbortSignal.timeout(15_000),
  };
  if (req.revalidate !== undefined) init.next = { revalidate: req.revalidate };
  else init.cache = "no-store";
  return init;
}

export { extractErrorCode, extractErrorMessage };

export async function gatewayRequest<T>(path: string, req: GatewayRequest = {}): Promise<GatewayResult<T>> {
  let response: Response;
  try {
    response = await fetch(buildUrl(path, req.query), buildInit(req, await forwardedClientIp(req)));
  } catch {
    return { ok: false, status: 502, message: "The KasGate gateway is unreachable. Try again shortly." };
  }
  const text = await response.text();
  if (!response.ok) {
    return {
      ok: false,
      status: response.status,
      message: extractErrorMessage(text, response.status),
      code: extractErrorCode(text),
      retryAfter: parseRetryAfter(response.headers.get("retry-after")),
    };
  }
  if (response.status === 204 || text === "") return { ok: true, status: response.status, data: undefined as T };
  try {
    return { ok: true, status: response.status, data: parseGatewayJson<T>(text) };
  } catch {
    return { ok: false, status: 502, message: "The gateway returned an unreadable response." };
  }
}

/** Raw upstream response (used for CSV streaming and the unchanged directory manifest). */
export async function gatewayRaw(path: string, req: GatewayRequest = {}): Promise<Response | null> {
  try {
    return await fetch(buildUrl(path, req.query), buildInit(req, await forwardedClientIp(req)));
  } catch {
    return null;
  }
}

/** Gateway's MIN_OUTPUT_SOMPI as advertised by the public directory manifest; null when it cannot be determined. */
export async function getMinOutputSompi(): Promise<bigint | null> {
  const result = await gatewayRequest<DirectoryManifest>("/v1/directory", { revalidate: 30 });
  if (result.ok && /^[1-9][0-9]{0,18}$/.test(result.data.min_output_sompi)) return BigInt(result.data.min_output_sompi);
  return null;
}

export interface PublicLatestSettlement {
  network: string;
  tx_id: string | null;
  settled_at: string | null;
  merchant_address: string | null;
}

const TX_ID_HEX64 = /^[0-9a-f]{64}$/;
const KASPA_ADDR = /^(kaspatest|kaspa):[a-z0-9]{40,80}$/;

/** Resolve the homepage explorer link: latest verified settled txid -> live merchant address -> verified fallback txid. */
export function resolveLatestSettlementUrl(data: PublicLatestSettlement | null | undefined): string {
  if (data?.tx_id && TX_ID_HEX64.test(data.tx_id)) {
    return `${TESTNET_EXPLORER_URL}/transactions/${data.tx_id}`;
  }
  if (data?.merchant_address && KASPA_ADDR.test(data.merchant_address)) {
    return `${TESTNET_EXPLORER_URL}/addresses/${data.merchant_address}`;
  }
  return `${TESTNET_EXPLORER_URL}/transactions/${DEMO_SETTLEMENT_TX_ID}`;
}

/** Latest verified settled TN10 explorer URL from the gateway, with safe fallbacks. */
export async function getLatestSettlementUrl(): Promise<string> {
  const result = await gatewayRequest<PublicLatestSettlement>("/v1/public/latest-settlement", { revalidate: 30 });
  return resolveLatestSettlementUrl(result.ok ? result.data : null);
}

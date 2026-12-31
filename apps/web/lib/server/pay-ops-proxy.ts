import "server-only";
import { parseGatewayJson } from "../safe-json";
import { appendGatewayRefundRates } from "../csv-export";
import { extractErrorCode, extractErrorMessage } from "./gateway-errors";

/**
 * Merchant-authenticated KasGate Pay operations proxy (/api/pay/orders/*, /api/pay/export). Every upstream call is
 * no-store, refuses redirects, times out, and reads the body through a streaming byte cap that cancels the stream as
 * soon as it passes the limit. Failures become clean JSON errors that never name the upstream URL or echo a stack.
 */

export const PAY_OPS_TIMEOUT_MS = 15_000;
/** Orders / refund JSON documents: a page of 200 orders with receipts stays well under 2 MiB. */
export const PAY_OPS_MAX_JSON_BYTES = 2 * 1024 * 1024;
/** Accounting exports (CSV / JSON): up to 10,000 orders with receipts. */
export const PAY_OPS_MAX_EXPORT_BYTES = 32 * 1024 * 1024;
/** Request bodies from the dashboard are tiny. */
export const PAY_OPS_MAX_REQUEST_BYTES = 8 * 1024;
const DEFAULT_GATEWAY_URL = "http://gateway:8000";
const NO_STORE = { "Cache-Control": "no-store" } as const;

export function resolvePayOpsBase(env: Record<string, string | undefined> = process.env): string {
  return (env.GATEWAY_INTERNAL_URL ?? DEFAULT_GATEWAY_URL).replace(/\/+$/, "");
}

export class PayOpsUpstreamError extends Error {
  readonly reason: "too_large" | "unreadable" | "redirect" | "unreachable";
  constructor(reason: "too_large" | "unreadable" | "redirect" | "unreachable") {
    super(reason);
    this.reason = reason;
  }
}

/** Reads at most maxBytes from a body stream, cancelling it as soon as the total passes the cap. */
export async function readCappedBytes(body: ReadableStream<Uint8Array> | null, maxBytes: number, declaredLength?: string | null): Promise<Uint8Array> {
  const declared = Number(declaredLength ?? "");
  if (declaredLength && Number.isFinite(declared) && declared > maxBytes) {
    await body?.cancel().catch(() => undefined);
    throw new PayOpsUpstreamError("too_large");
  }
  if (!body) return new Uint8Array(0);
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    let step: ReadableStreamReadResult<Uint8Array>;
    try {
      step = await reader.read();
    } catch {
      throw new PayOpsUpstreamError("unreadable");
    }
    if (step.done) break;
    total += step.value.byteLength;
    if (total > maxBytes) {
      await reader.cancel().catch(() => undefined);
      throw new PayOpsUpstreamError("too_large");
    }
    chunks.push(step.value);
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return bytes;
}

/** Parsed JSON object from a request body (8 KB streaming cap), or null when missing, too large or not a JSON object. */
export async function readOpsBody(request: Request): Promise<Record<string, unknown> | null> {
  let bytes: Uint8Array;
  try {
    bytes = await readCappedBytes(request.body, PAY_OPS_MAX_REQUEST_BYTES, request.headers.get("content-length"));
  } catch {
    return null;
  }
  if (bytes.byteLength === 0) return null;
  try {
    const parsed: unknown = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? (parsed as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

export interface PayOpsRequest {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  /** Merchant session / API key; omitted only for the gateway's public reads (e.g. GET /v1/pay/stablecoin/config). */
  bearer?: string;
  body?: unknown;
  query?: Record<string, string>;
  accept?: string;
  maxBytes?: number;
  timeoutMs?: number;
  baseUrl?: string;
  fetchImpl?: typeof fetch;
}

export interface PayOpsRaw {
  status: number;
  headers: Headers;
  bytes: Uint8Array;
}

/** One upstream call with no-store, redirect: "error", a timeout and a streaming byte cap. */
export async function payOpsFetch(path: string, req: PayOpsRequest): Promise<PayOpsRaw> {
  if (!path.startsWith("/v1/pay/")) throw new Error("pay ops proxy only reaches /v1/pay/*");
  const url = new URL((req.baseUrl ?? resolvePayOpsBase()) + path);
  for (const [key, value] of Object.entries(req.query ?? {})) url.searchParams.set(key, value);
  const headers: Record<string, string> = { Accept: req.accept ?? "application/json" };
  if (req.bearer !== undefined) headers.Authorization = "Bearer " + req.bearer;
  if (req.body !== undefined) headers["Content-Type"] = "application/json";
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), req.timeoutMs ?? PAY_OPS_TIMEOUT_MS);
  try {
    let response: Response;
    try {
      response = await (req.fetchImpl ?? fetch)(url.toString(), {
        method: req.method ?? "GET",
        headers,
        body: req.body === undefined ? undefined : JSON.stringify(req.body),
        cache: "no-store",
        redirect: "error",
        signal: controller.signal,
      });
    } catch {
      throw new PayOpsUpstreamError("unreachable");
    }
    if (response.status >= 300 && response.status < 400) {
      await response.body?.cancel().catch(() => undefined);
      throw new PayOpsUpstreamError("redirect");
    }
    const bytes = await readCappedBytes(response.body, req.maxBytes ?? PAY_OPS_MAX_JSON_BYTES, response.headers.get("content-length"));
    return { status: response.status, headers: response.headers, bytes };
  } finally {
    clearTimeout(timer);
  }
}

export function opsError(message: string, status: number, code?: string, extra: Record<string, string> = {}): Response {
  const text = message.length > 300 ? message.slice(0, 299) + "…" : message;
  return Response.json(code ? { error: text, code } : { error: text }, { status, headers: { ...NO_STORE, ...extra } });
}

function withHeaders(response: Response, extra: Record<string, string> | undefined): Response {
  if (!extra) return response;
  for (const [key, value] of Object.entries(extra)) response.headers.set(key, value);
  return response;
}

function upstreamFailure(error: unknown): Response {
  if (error instanceof PayOpsUpstreamError && error.reason === "too_large") return opsError("The KasGate Pay response was too large.", 502, "pay_upstream_too_large");
  if (error instanceof PayOpsUpstreamError && error.reason === "unreachable") return opsError("The KasGate gateway is unreachable. Try again shortly.", 502, "pay_upstream_unreachable");
  return opsError("KasGate Pay returned an unreadable response.", 502, "pay_upstream_error");
}

/** Maps a non-2xx gateway answer onto this app's error body (5xx details hidden; 404 on the list means Pay is off). */
function gatewayFailure(raw: PayOpsRaw, notFoundMeansUnavailable: boolean): Response {
  let text = "";
  try {
    text = new TextDecoder("utf-8").decode(raw.bytes);
  } catch {
    text = "";
  }
  const retry = raw.headers.get("retry-after");
  const extra: Record<string, string> = retry && /^\d{1,5}$/.test(retry.trim()) ? { "Retry-After": retry.trim() } : {};
  if (raw.status === 401) return opsError("Not signed in", 401);
  if (raw.status === 404 && notFoundMeansUnavailable) return opsError("KasGate Pay merchant operations are not enabled on this gateway yet.", 503, "pay_unavailable");
  if (raw.status >= 500) return opsError("KasGate Pay is temporarily unavailable. Try again shortly.", raw.status === 503 ? 503 : 502, "pay_upstream_error", extra);
  return opsError(extractErrorMessage(text, raw.status), raw.status, extractErrorCode(text), extra);
}

/**
 * JSON passthrough: 2xx bodies must be a JSON object (sompi integers are kept exact as strings) and are re-serialised;
 * everything else becomes a clean error.
 */
export async function proxyPayOpsJson(
  path: string,
  req: PayOpsRequest & { notFoundMeansUnavailable?: boolean; allowArray?: boolean; validate?: (data: unknown) => boolean; extraHeaders?: Record<string, string> },
): Promise<Response> {
  let raw: PayOpsRaw;
  try {
    raw = await payOpsFetch(path, req);
  } catch (error) {
    return withHeaders(upstreamFailure(error), req.extraHeaders);
  }
  if (raw.status < 200 || raw.status >= 300) return withHeaders(gatewayFailure(raw, req.notFoundMeansUnavailable === true), req.extraHeaders);
  if (raw.status === 204 || raw.bytes.byteLength === 0) {
    return withHeaders(new Response(null, { status: raw.status === 204 ? 204 : raw.status, headers: NO_STORE }), req.extraHeaders);
  }
  let data: unknown;
  try {
    data = parseGatewayJson<unknown>(new TextDecoder("utf-8", { fatal: true }).decode(raw.bytes));
  } catch {
    return upstreamFailure(new PayOpsUpstreamError("unreadable"));
  }
  if (!data || typeof data !== "object" || (Array.isArray(data) && !req.allowArray)) return withHeaders(upstreamFailure(new PayOpsUpstreamError("unreadable")), req.extraHeaders);
  // Optional strict shape check of a 2xx body (e.g. the stablecoin settlement's 2-output invariants): fail closed.
  if (req.validate && !req.validate(data)) return withHeaders(upstreamFailure(new PayOpsUpstreamError("unreadable")), req.extraHeaders);
  return Response.json(data, { status: raw.status, headers: { ...NO_STORE, ...(req.extraHeaders ?? {}) } });
}

/** Export passthrough as a download: CSV must be UTF-8 text, JSON must parse; attachment + no-store. */
export async function proxyPayOpsExport(path: string, format: "csv" | "json", fileName: string, req: PayOpsRequest): Promise<Response> {
  let raw: PayOpsRaw;
  try {
    raw = await payOpsFetch(path, {
      ...req,
      accept: format === "csv" ? "text/csv" : "application/json",
      maxBytes: req.maxBytes ?? PAY_OPS_MAX_EXPORT_BYTES,
    });
  } catch (error) {
    return upstreamFailure(error);
  }
  if (raw.status !== 200) return gatewayFailure(raw, true);
  let text: string;
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(raw.bytes);
    if (format === "json") JSON.parse(text);
  } catch {
    return upstreamFailure(new PayOpsUpstreamError("unreadable"));
  }
  if (format === "csv" && path === "/v1/pay/export.csv") text = appendGatewayRefundRates(text);
  const safeName = fileName.replace(/[^A-Za-z0-9_.-]/g, "_").slice(0, 120);
  const headers: Record<string, string> = {
    "Content-Type": format === "csv" ? "text/csv; charset=utf-8" : "application/json; charset=utf-8",
    "Content-Disposition": 'attachment; filename="' + safeName + '"',
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
  };
  // Forward the gateway's truncation flag (exports stop at 10,000 rows) so the dashboard can warn the merchant.
  const truncated = raw.headers.get("x-kasgate-export-truncated");
  if (truncated !== null && /^(?:true|false)$/i.test(truncated.trim())) {
    headers["X-KasGate-Export-Truncated"] = truncated.trim().toLowerCase();
    headers["Access-Control-Expose-Headers"] = "X-KasGate-Export-Truncated, Content-Disposition";
  }
  return new Response(text, { status: 200, headers });
}

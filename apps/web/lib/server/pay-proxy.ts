import "server-only";
import { NextResponse } from "next/server";
import { gatewayRequest } from "./gateway";
import { rememberPreviewQuote } from "./preview-fx";

/**
 * KasGate Pay proxy helpers. /pay/v1/auto.js runs on merchant sites and calls /api/pay/* on this origin, so these
 * public, cookie-less routes answer CORS with "*". The browser never talks to the gateway directly.
 */

export const PAY_CORS_HEADERS: Record<string, string> = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type, Accept",
  "Access-Control-Max-Age": "600",
};

const NO_STORE = { "Cache-Control": "no-store" } as const;
/** Request bodies are tiny ({merchant, item, amount_usd, ...}); anything larger is rejected before parsing. */
const MAX_BODY_BYTES = 8 * 1024;
const MAX_ERROR_CHARS = 300;

export function payJson(body: unknown, status = 200, extra: Record<string, string> = {}): NextResponse {
  return NextResponse.json(body, { status, headers: { ...NO_STORE, ...PAY_CORS_HEADERS, ...extra } });
}

export function payError(message: string, status: number, code?: string, extra: Record<string, string> = {}): NextResponse {
  const text = message.length > MAX_ERROR_CHARS ? message.slice(0, MAX_ERROR_CHARS - 1) + "…" : message;
  return payJson(code ? { error: text, code } : { error: text }, status, extra);
}

export function payPreflight(): NextResponse {
  return new NextResponse(null, { status: 204, headers: PAY_CORS_HEADERS });
}

/**
 * Parsed JSON body, or null when it is missing, too large, not UTF-8 or not JSON. The body is streamed with a hard
 * 8 KB cap: reading stops (and the stream is cancelled) as soon as the total passes MAX_BODY_BYTES.
 */
export async function readPayBody(request: Request): Promise<unknown | null> {
  const declared = Number(request.headers.get("content-length") ?? "0");
  if (Number.isFinite(declared) && declared > MAX_BODY_BYTES) return null;
  if (!request.body) return null;
  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > MAX_BODY_BYTES) {
        await reader.cancel().catch(() => undefined);
        return null;
      }
      chunks.push(value);
    }
  } catch {
    return null;
  }
  if (total === 0) return null;
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  let text: string;
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return null;
  }
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return null;
  }
}

interface ForwardOptions {
  method?: "GET" | "POST";
  body?: unknown;
  /** A 404 from the gateway means the /v1/pay backend is not deployed there (config and session create). */
  notFoundMeansUnavailable?: boolean;
}

/** Forwards to the gateway's /v1/pay/* route and maps the result onto a clean JSON response (never a stack trace). */
export async function forwardPay(path: string, opts: ForwardOptions = {}): Promise<NextResponse> {
  const result = await gatewayRequest<unknown>(path, {
    method: opts.method ?? "GET",
    body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
  });
  if (result.ok) {
    if (path === "/v1/pay/sessions" && opts.method === "POST" && result.status === 201) rememberPreviewQuote(result.data);
    return payJson(result.data ?? {}, result.status);
  }
  if (result.status === 404 && opts.notFoundMeansUnavailable) {
    return payError("KasGate Pay is not enabled on this gateway yet.", 503, "pay_unavailable");
  }
  if (result.status >= 500) {
    // 502 from gatewayRequest itself means unreachable / timeout / unreadable; keep its safe message.
    const message = result.status === 502 ? result.message : "KasGate Pay is temporarily unavailable. Try again shortly.";
    const extra: Record<string, string> = result.retryAfter !== undefined ? { "Retry-After": String(result.retryAfter) } : {};
    return payError(message, result.status === 503 ? 503 : 502, result.code ?? "pay_upstream_error", extra);
  }
  const extra: Record<string, string> = result.retryAfter !== undefined ? { "Retry-After": String(result.retryAfter) } : {};
  return payError(result.message, result.status, result.code, extra);
}

import "server-only";
import { cookies } from "next/headers";
import { NextResponse } from "next/server";
import { parseGatewayJson } from "../safe-json";
import { extractErrorCode, extractErrorMessage } from "./gateway-errors";
import {
  PAY_OPS_MAX_JSON_BYTES,
  PAY_OPS_MAX_REQUEST_BYTES,
  PAY_OPS_TIMEOUT_MS,
  PayOpsUpstreamError,
  readCappedBytes,
  resolvePayOpsBase,
} from "./pay-ops-proxy";
import { maxAgeFromExpiry } from "./session";

/**
 * Server-side proxy helpers for KasGate Pay v2 Phase B (/api/pos/* -> /v1/pos/*).
 *
 * Security boundaries:
 * - Scoped staff POS token lives ONLY in the httpOnly `kg_pos_session` cookie.
 * - Scoped POS routes NEVER fall back to the merchant owner session cookie.
 * - `pos_token` is NEVER returned to browser JavaScript.
 * - All request bodies enforce a streaming 8 KB cap (413 on overflow, 400 on malformed JSON).
 */

export const POS_SESSION_COOKIE = "kg_pos_session";
export const POS_MAX_REQUEST_BYTES = PAY_OPS_MAX_REQUEST_BYTES;
const DEFAULT_POS_MAX_AGE = 60 * 60 * 8;
const NO_STORE = { "Cache-Control": "no-store" } as const;

/** Secure unless KASGATE_COOKIE_SECURE is explicitly "false" / "0" / "no" (default: true). */
const COOKIE_SECURE = !["false", "0", "no"].includes(
  (process.env.KASGATE_COOKIE_SECURE ?? "true").trim().toLowerCase(),
);

/** Opaque / JWT bearer token format accepted for the scoped POS cookie. */
export const POS_TOKEN_RE = /^[A-Za-z0-9._~+/=-]{16,512}$/;

export async function readPosSessionToken(): Promise<string | null> {
  const store = await cookies();
  const value = store.get(POS_SESSION_COOKIE)?.value;
  return value && POS_TOKEN_RE.test(value) ? value : null;
}

export function setPosSessionCookie(
  response: NextResponse,
  posToken: string,
  expiresAt?: string,
): void {
  if (!POS_TOKEN_RE.test(posToken)) {
    throw new Error("refusing to store an invalid POS token in a cookie");
  }
  const maxAge = (expiresAt ? maxAgeFromExpiry(expiresAt) : null) ?? DEFAULT_POS_MAX_AGE;
  response.cookies.set({
    name: POS_SESSION_COOKIE,
    value: posToken,
    httpOnly: true,
    secure: COOKIE_SECURE,
    sameSite: "lax",
    path: "/",
    maxAge,
  });
}

export function clearPosSessionCookie(response: NextResponse): void {
  response.cookies.set({
    name: POS_SESSION_COOKIE,
    value: "",
    httpOnly: true,
    secure: COOKIE_SECURE,
    sameSite: "lax",
    path: "/",
    maxAge: 0,
  });
}

export function posError(
  message: string,
  status: number,
  code?: string,
  extra: Record<string, string> = {},
): NextResponse {
  const text = message.length > 300 ? message.slice(0, 299) + "…" : message;
  return NextResponse.json(code ? { error: text, code } : { error: text }, {
    status,
    headers: { ...NO_STORE, ...extra },
  });
}

export type CappedJsonResult =
  | { ok: true; value: unknown }
  | { ok: false; response: NextResponse };

/**
 * Reads a JSON request body with a streaming 8 KB cap.
 * Returns 413 on overflow and 400 on invalid UTF-8 or malformed JSON (even without Content-Length).
 */
export async function readCappedJsonBody(
  request: Request,
  options: { allowEmpty?: boolean } = {},
): Promise<CappedJsonResult> {
  let bytes: Uint8Array;
  try {
    bytes = await readCappedBytes(
      request.body,
      POS_MAX_REQUEST_BYTES,
      request.headers.get("content-length"),
    );
  } catch (error) {
    if (error instanceof PayOpsUpstreamError && error.reason === "too_large") {
      return {
        ok: false,
        response: posError("Request body must be a JSON object (max 8 KB).", 413, "payload_too_large"),
      };
    }
    return {
      ok: false,
      response: posError("Request body could not be read.", 400, "invalid_request"),
    };
  }

  let text: string;
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return {
      ok: false,
      response: posError("Request body must be valid JSON.", 400, "invalid_request"),
    };
  }

  if (text.trim() === "") {
    if (options.allowEmpty) return { ok: true, value: {} };
    return {
      ok: false,
      response: posError("Request body must be a JSON object.", 400, "invalid_request"),
    };
  }

  try {
    const parsed: unknown = JSON.parse(text);
    return { ok: true, value: parsed };
  } catch {
    return {
      ok: false,
      response: posError("Request body must be valid JSON.", 400, "invalid_request"),
    };
  }
}

export interface PosRequest {
  method?: "GET" | "POST" | "DELETE";
  bearer?: string;
  body?: unknown;
  maxBytes?: number;
  timeoutMs?: number;
  baseUrl?: string;
  fetchImpl?: typeof fetch;
}

export interface PosRaw {
  status: number;
  headers: Headers;
  bytes: Uint8Array;
}

/** One upstream call to /v1/pos/* with no-store, redirect: "error", timeout, and streaming byte cap. */
export async function posFetch(path: string, req: PosRequest): Promise<PosRaw> {
  if (!path.startsWith("/v1/pos/")) throw new Error("pos proxy only reaches /v1/pos/*");
  const url = new URL((req.baseUrl ?? resolvePayOpsBase()) + path);
  const headers: Record<string, string> = { Accept: "application/json" };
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
    const bytes = await readCappedBytes(
      response.body,
      req.maxBytes ?? PAY_OPS_MAX_JSON_BYTES,
      response.headers.get("content-length"),
    );
    return { status: response.status, headers: response.headers, bytes };
  } finally {
    clearTimeout(timer);
  }
}

export function posUpstreamFailure(error: unknown): NextResponse {
  if (error instanceof PayOpsUpstreamError && error.reason === "too_large") {
    return posError("The KasGate POS response was too large.", 502, "pos_upstream_too_large");
  }
  if (error instanceof PayOpsUpstreamError && error.reason === "unreachable") {
    return posError("The KasGate gateway is unreachable. Try again shortly.", 502, "pos_upstream_unreachable");
  }
  return posError("KasGate POS returned an unreadable response.", 502, "pos_upstream_error");
}

export function posGatewayFailure(
  raw: PosRaw,
  options: { clearPosCookieOn401?: boolean; notFoundMeansUnavailable?: boolean } = {},
): NextResponse {
  let text = "";
  try {
    text = new TextDecoder("utf-8").decode(raw.bytes);
  } catch {
    text = "";
  }
  const retry = raw.headers.get("retry-after");
  const extra: Record<string, string> =
    retry && /^\d{1,5}$/.test(retry.trim()) ? { "Retry-After": retry.trim() } : {};

  if (raw.status === 401) {
    const msg = extractErrorMessage(text, 401) || "POS session expired or invalid PIN.";
    const code = extractErrorCode(text) ?? "unauthorized";
    const res = posError(msg, 401, code, extra);
    if (options.clearPosCookieOn401) clearPosSessionCookie(res);
    return res;
  }
  if (raw.status === 404 && options.notFoundMeansUnavailable) {
    return posError("KasGate POS is not enabled on this gateway yet.", 503, "pos_unavailable");
  }
  if (raw.status >= 500) {
    return posError(
      "KasGate POS is temporarily unavailable. Try again shortly.",
      raw.status === 503 ? 503 : 502,
      "pos_upstream_error",
      extra,
    );
  }
  return posError(extractErrorMessage(text, raw.status), raw.status, extractErrorCode(text), extra);
}

/**
 * Proxies a JSON call to /v1/pos/*. Preserves large integer sompi values as strings
 * via parseGatewayJson, enforces no-store, and optionally clears stale kg_pos_session on 401.
 */
export async function proxyPosJson(
  path: string,
  req: PosRequest & { clearPosCookieOn401?: boolean; notFoundMeansUnavailable?: boolean },
): Promise<NextResponse> {
  let raw: PosRaw;
  try {
    raw = await posFetch(path, req);
  } catch (error) {
    return posUpstreamFailure(error);
  }
  if (raw.status < 200 || raw.status >= 300) {
    return posGatewayFailure(raw, {
      clearPosCookieOn401: req.clearPosCookieOn401,
      notFoundMeansUnavailable: req.notFoundMeansUnavailable,
    });
  }
  if (raw.status === 204 || raw.bytes.byteLength === 0) {
    return new NextResponse(null, { status: raw.status, headers: NO_STORE });
  }
  let data: unknown;
  try {
    data = parseGatewayJson<unknown>(new TextDecoder("utf-8", { fatal: true }).decode(raw.bytes));
  } catch {
    return posUpstreamFailure(new PayOpsUpstreamError("unreadable"));
  }
  if (!data || typeof data !== "object") {
    return posUpstreamFailure(new PayOpsUpstreamError("unreadable"));
  }
  return NextResponse.json(data, { status: raw.status, headers: NO_STORE });
}

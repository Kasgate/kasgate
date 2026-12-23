import "server-only";
import { NextResponse } from "next/server";
import { KASPA_UNAVAILABLE_MESSAGE } from "../errors";
import type { ApiErrorBody } from "../types";
import { isSameOriginMutation } from "./csrf";
import type { GatewayResult } from "./gateway";
import { readSessionToken } from "./session";

const NO_STORE = { "Cache-Control": "no-store" } as const;

export function jsonError(message: string, status: number, code?: string): NextResponse<ApiErrorBody> {
  const body: ApiErrorBody = code ? { error: message, code } : { error: message };
  return NextResponse.json(body, { status, headers: NO_STORE });
}

export function jsonOk<T>(data: T, status = 200): NextResponse {
  return NextResponse.json(data, { status, headers: NO_STORE });
}

/** Maps a gateway failure onto this app's error body, hiding gateway-internal 5xx details. */
export function fromGatewayFailure(result: Extract<GatewayResult<unknown>, { ok: false }>): NextResponse<ApiErrorBody> {
  // Email delivery outages are not Kaspa node outages: keep the gateway's own message and code.
  if (result.status === 503 && result.code === "email_delivery_unavailable") {
    return jsonError(result.message, 503, "email_delivery_unavailable");
  }
  if (result.code === "rpc_unavailable" || result.status === 503) {
    return jsonError(KASPA_UNAVAILABLE_MESSAGE, 503, "rpc_unavailable");
  }
  const status = result.status >= 500 && result.status !== 502 ? 502 : result.status;
  if (result.retryAfter !== undefined) {
    const body: ApiErrorBody = { error: result.message, retry_after: result.retryAfter };
    if (result.code) body.code = result.code;
    return NextResponse.json(body, { status, headers: { ...NO_STORE, "Retry-After": String(result.retryAfter) } });
  }
  return jsonError(result.message, status, result.code);
}

/**
 * Rejects cross-origin state-changing browser requests (defence in depth on top of SameSite=Lax).
 * Routes under /api/auth/*, /api/merchants*, /api/merchant*, and /api/payout* automatically enforce strict
 * Origin or Referer presence.
 */
export function checkSameOrigin(request: Request, strict?: boolean): NextResponse<ApiErrorBody> | null {
  if (isSameOriginMutation(request, { strict, siteUrl: process.env.NEXT_PUBLIC_SITE_URL })) return null;
  return jsonError("Cross-origin request rejected", 403, "csrf_rejected");
}

/** Enforces strict same-origin Origin or Referer presence on mutating requests. */
export function requireStrictSameOrigin(request: Request): NextResponse<ApiErrorBody> | null {
  return checkSameOrigin(request, true);
}

export type AuthContext = { token: string };

/** Resolves the `kgs_` session token from the httpOnly cookie, or returns a 401 response. */
export async function requireSession(request?: Request): Promise<AuthContext | NextResponse<ApiErrorBody>> {
  if (request && request.method !== "GET" && request.method !== "HEAD") {
    const blocked = checkSameOrigin(request);
    if (blocked) return blocked;
  }
  const token = await readSessionToken();
  if (!token) return jsonError("Not signed in", 401);
  return { token };
}

export function isAuth(value: AuthContext | NextResponse): value is AuthContext {
  return !(value instanceof NextResponse);
}

export async function readJsonBody(request: Request): Promise<Record<string, unknown> | null> {
  try {
    const body: unknown = await request.json();
    if (body && typeof body === "object" && !Array.isArray(body)) return body as Record<string, unknown>;
    return null;
  } catch {
    return null;
  }
}

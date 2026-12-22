import {
  posError,
  proxyPosJson,
  readPosSessionToken,
} from "@/lib/server/pos-proxy";

export const dynamic = "force-dynamic";

/**
 * GET /api/pos/receipts/today -> gateway GET /v1/pos/receipts/today.
 * Uses scoped kg_pos_session cookie ONLY; never falls back to merchant owner cookie.
 */
export async function GET(): Promise<Response> {
  const posToken = await readPosSessionToken();
  if (!posToken) {
    return posError("Register is locked. Enter a staff PIN to unlock.", 401, "pos_locked");
  }

  return proxyPosJson("/v1/pos/receipts/today", {
    bearer: posToken,
    clearPosCookieOn401: true,
  });
}

import { isValidPosSessionId } from "@/lib/pos";
import {
  posError,
  proxyPosJson,
  readPosSessionToken,
} from "@/lib/server/pos-proxy";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ sessionId: string }> };

/**
 * GET /api/pos/charges/{sessionId} -> gateway GET /v1/pos/charges/{session_id}.
 * Uses scoped kg_pos_session cookie ONLY; never falls back to merchant owner cookie.
 */
export async function GET(_request: Request, context: Context): Promise<Response> {
  const posToken = await readPosSessionToken();
  if (!posToken) {
    return posError("Register is locked. Enter a staff PIN to unlock.", 401, "pos_locked");
  }

  const { sessionId } = await context.params;
  if (!isValidPosSessionId(sessionId)) {
    return posError("Invalid charge session id.", 400, "invalid_session_id");
  }

  return proxyPosJson("/v1/pos/charges/" + encodeURIComponent(sessionId), {
    bearer: posToken,
    clearPosCookieOn401: true,
  });
}

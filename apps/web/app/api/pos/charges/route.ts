import { checkCreatePosChargeBody } from "@/lib/pos";
import {
  posError,
  proxyPosJson,
  readCappedJsonBody,
  readPosSessionToken,
} from "@/lib/server/pos-proxy";
import { checkSameOrigin } from "@/lib/server/route";

export const dynamic = "force-dynamic";

/**
 * POST /api/pos/charges -> gateway POST /v1/pos/charges.
 * Uses scoped kg_pos_session cookie ONLY; never falls back to merchant owner cookie.
 */
export async function POST(request: Request): Promise<Response> {
  const blocked = checkSameOrigin(request);
  if (blocked) return blocked;

  const posToken = await readPosSessionToken();
  if (!posToken) {
    return posError("Register is locked. Enter a staff PIN to unlock.", 401, "pos_locked");
  }

  const parsed = await readCappedJsonBody(request);
  if (!parsed.ok) return parsed.response;

  const checked = checkCreatePosChargeBody(parsed.value);
  if (!checked.ok) return posError(checked.error, 422, "invalid_request");

  return proxyPosJson("/v1/pos/charges", {
    method: "POST",
    bearer: posToken,
    body: checked.value,
    clearPosCookieOn401: true,
    notFoundMeansUnavailable: true,
  });
}

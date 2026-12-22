import type { NextRequest } from "next/server";
import { checkCreatePosPinBody } from "@/lib/pos";
import { posError, proxyPosJson, readCappedJsonBody } from "@/lib/server/pos-proxy";
import { checkSameOrigin, isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

/** GET /api/pos/pins -> gateway GET /v1/pos/pins (merchant dashboard session). */
export async function GET(request: NextRequest): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  return proxyPosJson("/v1/pos/pins", {
    bearer: auth.token,
    notFoundMeansUnavailable: true,
  });
}

/** POST /api/pos/pins -> gateway POST /v1/pos/pins (create staff PIN). */
export async function POST(request: NextRequest): Promise<Response> {
  const blocked = checkSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const parsed = await readCappedJsonBody(request);
  if (!parsed.ok) return parsed.response;
  const checked = checkCreatePosPinBody(parsed.value);
  if (!checked.ok) return posError(checked.error, 422, "invalid_request");
  return proxyPosJson("/v1/pos/pins", {
    method: "POST",
    bearer: auth.token,
    body: checked.value,
    notFoundMeansUnavailable: true,
  });
}

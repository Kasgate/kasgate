import type { NextRequest } from "next/server";
import { checkCreatePaymentLinkBody } from "@/lib/pay-links";
import { opsError, proxyPayOpsJson, readOpsBody } from "@/lib/server/pay-ops-proxy";
import { isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

/** GET /api/pay/links -> gateway GET /v1/pay/links (merchant payment links list). */
export async function GET(request: NextRequest): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  return proxyPayOpsJson("/v1/pay/links", { bearer: auth.token, allowArray: true, notFoundMeansUnavailable: true });
}

/** POST /api/pay/links -> gateway POST /v1/pay/links (create merchant payment link). */
export async function POST(request: NextRequest): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const body = await readOpsBody(request);
  if (body === null) return opsError("Request body must be a JSON object (max 8 KB).", 400, "invalid_request");
  const checked = checkCreatePaymentLinkBody(body);
  if (!checked.ok) return opsError(checked.error, 422, "invalid_request");
  return proxyPayOpsJson("/v1/pay/links", { method: "POST", bearer: auth.token, body: checked.value, notFoundMeansUnavailable: true });
}

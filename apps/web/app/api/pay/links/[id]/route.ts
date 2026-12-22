import type { NextRequest } from "next/server";
import { checkUpdatePaymentLinkBody, isValidLinkId } from "@/lib/pay-links";
import { opsError, proxyPayOpsJson, readOpsBody } from "@/lib/server/pay-ops-proxy";
import { isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ id: string }> };

/** GET /api/pay/links/{id} -> gateway GET /v1/pay/links/{id}. */
export async function GET(request: NextRequest, context: Context): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const { id } = await context.params;
  if (!isValidLinkId(id)) return opsError("Invalid payment link id.", 400, "invalid_link_id");
  return proxyPayOpsJson("/v1/pay/links/" + encodeURIComponent(id), { bearer: auth.token });
}

/** PATCH /api/pay/links/{id} -> gateway PATCH /v1/pay/links/{id}. */
export async function PATCH(request: NextRequest, context: Context): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const { id } = await context.params;
  if (!isValidLinkId(id)) return opsError("Invalid payment link id.", 400, "invalid_link_id");
  const body = await readOpsBody(request);
  if (body === null) return opsError("Request body must be a JSON object (max 8 KB).", 400, "invalid_request");
  const checked = checkUpdatePaymentLinkBody(body);
  if (!checked.ok) return opsError(checked.error, 422, "invalid_request");
  return proxyPayOpsJson("/v1/pay/links/" + encodeURIComponent(id), { method: "PATCH", bearer: auth.token, body: checked.value });
}

/** DELETE /api/pay/links/{id} -> gateway DELETE /v1/pay/links/{id}. */
export async function DELETE(request: NextRequest, context: Context): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const { id } = await context.params;
  if (!isValidLinkId(id)) return opsError("Invalid payment link id.", 400, "invalid_link_id");
  return proxyPayOpsJson("/v1/pay/links/" + encodeURIComponent(id), { method: "DELETE", bearer: auth.token });
}

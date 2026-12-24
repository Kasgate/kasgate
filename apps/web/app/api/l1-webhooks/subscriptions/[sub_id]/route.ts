import type { NextRequest } from "next/server";
import { NextResponse } from "next/server";
import {
  isStrictUuid,
  isValidL1WebhookTargetUrl,
  validateL1WebhookEvents,
  validateMinConfirmations,
  validatePatchStatus,
  type L1WebhookSubscription,
} from "@/lib/l1-webhooks";
import { gatewayRequest } from "@/lib/server/gateway";
import {
  fromGatewayFailure,
  isAuth,
  jsonError,
  jsonOk,
  readJsonBody,
  requireSession,
  requireStrictSameOrigin,
} from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ sub_id: string }> };

/** Updates a Kaspa L1 webhook subscription (status, target_url, events, min_confirmations). */
export async function PATCH(request: NextRequest, context: Context): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const { sub_id } = await context.params;
  if (!isStrictUuid(sub_id)) return jsonError("Invalid subscription id", 400, "invalid_request");

  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400, "invalid_request");

  const payload: Record<string, unknown> = {};

  if (body.status !== undefined) {
    const statusCheck = validatePatchStatus(body.status);
    if (!statusCheck.ok) return jsonError(statusCheck.error, 422, "invalid_request");
    if (statusCheck.value) payload.status = statusCheck.value;
  }

  if (body.target_url !== undefined) {
    const targetUrl = typeof body.target_url === "string" ? body.target_url.trim() : "";
    if (!isValidL1WebhookTargetUrl(targetUrl)) {
      return jsonError("target_url must be a valid https:// URL", 422, "invalid_request");
    }
    payload.target_url = targetUrl;
  }

  if (body.events !== undefined) {
    const eventsCheck = validateL1WebhookEvents(body.events);
    if (!eventsCheck.ok) return jsonError(eventsCheck.error, 422, "invalid_request");
    payload.events = eventsCheck.events;
  }

  if (body.min_confirmations !== undefined) {
    const confCheck = validateMinConfirmations(body.min_confirmations);
    if (!confCheck.ok) return jsonError(confCheck.error, 422, "invalid_request");
    payload.min_confirmations = confCheck.value;
  }

  if (Object.keys(payload).length === 0) {
    return jsonError("Provide at least one field to update", 422, "invalid_request");
  }

  const result = await gatewayRequest<L1WebhookSubscription>(
    `/api/l1-webhooks/subscriptions/${sub_id.trim()}`,
    {
      method: "PATCH",
      bearer: auth.token,
      body: JSON.stringify(payload),
    },
  );
  return result.ok ? jsonOk(result.data) : fromGatewayFailure(result);
}

/** Deletes a Kaspa L1 webhook subscription. */
export async function DELETE(request: NextRequest, context: Context): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const { sub_id } = await context.params;
  if (!isStrictUuid(sub_id)) return jsonError("Invalid subscription id", 400, "invalid_request");

  const result = await gatewayRequest<void>(`/api/l1-webhooks/subscriptions/${sub_id.trim()}`, {
    method: "DELETE",
    bearer: auth.token,
  });
  if (!result.ok) return fromGatewayFailure(result);
  return new NextResponse(null, { status: 204, headers: { "Cache-Control": "no-store" } });
}

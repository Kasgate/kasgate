import type { NextRequest } from "next/server";
import type { NextResponse } from "next/server";
import { isStrictUuid, type L1WebhookTestResponse } from "@/lib/l1-webhooks";
import { gatewayRequest } from "@/lib/server/gateway";
import {
  fromGatewayFailure,
  isAuth,
  jsonError,
  jsonOk,
  requireSession,
  requireStrictSameOrigin,
} from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ sub_id: string }> };

/** Sends a signed test event to a Kaspa L1 webhook subscription. */
export async function POST(request: NextRequest, context: Context): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const { sub_id } = await context.params;
  if (!isStrictUuid(sub_id)) return jsonError("Invalid subscription id", 400, "invalid_request");

  const result = await gatewayRequest<L1WebhookTestResponse>(
    `/api/l1-webhooks/subscriptions/${sub_id.trim()}/test`,
    {
      method: "POST",
      bearer: auth.token,
    },
  );
  return result.ok ? jsonOk(result.data) : fromGatewayFailure(result);
}

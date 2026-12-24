import type { NextRequest } from "next/server";
import type { NextResponse } from "next/server";
import {
  clampDeliveriesLimit,
  isStrictUuid,
  type L1WebhookDeliveriesResponse,
} from "@/lib/l1-webhooks";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, isAuth, jsonError, jsonOk, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ sub_id: string }> };

/** Lists recent deliveries for one Kaspa L1 webhook subscription. */
export async function GET(request: NextRequest, context: Context): Promise<NextResponse> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const { sub_id } = await context.params;
  if (!isStrictUuid(sub_id)) return jsonError("Invalid subscription id", 400, "invalid_request");

  const limit = clampDeliveriesLimit(request.nextUrl.searchParams.get("limit"));
  const result = await gatewayRequest<L1WebhookDeliveriesResponse>(
    `/api/l1-webhooks/subscriptions/${sub_id.trim()}/deliveries`,
    {
      bearer: auth.token,
      query: { limit },
    },
  );
  return result.ok ? jsonOk(result.data) : fromGatewayFailure(result);
}

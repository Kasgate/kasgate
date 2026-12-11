import type { NextRequest } from "next/server";
import { checkOrdersQuery } from "@/lib/pay-ops";
import { opsError, proxyPayOpsJson } from "@/lib/server/pay-ops-proxy";
import { isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

/** GET /api/pay/orders -> gateway GET /v1/pay/orders (status, order_id, from_ts, to_ts, limit, offset) -> {orders, total, summary}. */
export async function GET(request: NextRequest): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const query = checkOrdersQuery(request.nextUrl.searchParams);
  if (!query.ok) return opsError(query.error, 422, "invalid_request");
  return proxyPayOpsJson("/v1/pay/orders", { bearer: auth.token, query: query.value, notFoundMeansUnavailable: true });
}

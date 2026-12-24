import type { NextRequest } from "next/server";
import { gatewayRequest } from "@/lib/server/gateway";
import { isAuth, jsonError, jsonOk, requireSession } from "@/lib/server/route";
import { normalizeModerationQueue } from "@/lib/merchants-showcase";

export const dynamic = "force-dynamic";

/**
 * GET /api/admin/merchants/showcase?status=pending -> gateway GET /api/admin/merchants/showcase?status=pending.
 *
 * Always answers 200 so the dashboard probe never logs a failed request in the browser console:
 *   { "admin": true, "items": [...] }   when the gateway answers 200
 *   { "admin": false, "items": [] }     when signed out, not an admin, or the endpoint is missing (401/403/404)
 * Other gateway failures answer 502 with admin false.
 */
export async function GET(request: NextRequest): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return jsonOk({ admin: false, items: [] });
  const status = (request.nextUrl.searchParams.get("status") ?? "pending").trim().toLowerCase();
  const safeStatus = ["pending", "approved", "rejected", "draft", "all"].includes(status) ? status : "pending";
  const result = await gatewayRequest<unknown>("/api/admin/merchants/showcase", { bearer: auth.token, query: { status: safeStatus } });
  if (result.ok) return jsonOk({ admin: true, items: normalizeModerationQueue(result.data) });
  if ([401, 403, 404, 405].includes(result.status)) return jsonOk({ admin: false, items: [] });
  return jsonError("Moderation queue unavailable", 502, "showcase_admin_unavailable");
}

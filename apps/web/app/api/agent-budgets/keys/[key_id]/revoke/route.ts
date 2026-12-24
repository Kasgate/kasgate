import type { NextRequest } from "next/server";
import type { NextResponse } from "next/server";
import { isAgentBudgetKeyId } from "@/lib/agent-budgets";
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

type Context = { params: Promise<{ key_id: string }> };

/** Revokes a scoped agent budget key in one click. */
export async function POST(request: NextRequest, context: Context): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const { key_id } = await context.params;
  if (!isAgentBudgetKeyId(key_id)) return jsonError("Invalid key id", 400, "invalid_request");

  const result = await gatewayRequest<unknown>(
    "/api/agent-budgets/keys/" + encodeURIComponent(key_id.toLowerCase()) + "/revoke",
    { method: "POST", bearer: auth.token, body: "{}" },
  );
  if (!result.ok) return fromGatewayFailure(result);
  return jsonOk(result.data ?? { ok: true });
}

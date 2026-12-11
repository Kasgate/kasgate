import type { NextRequest } from "next/server";
import { isValidSessionId } from "@/lib/kasgate-pay";
import { sessionPath } from "@/lib/pay-ops";
import { opsError, proxyPayOpsJson } from "@/lib/server/pay-ops-proxy";
import { isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ sessionId: string }> };

/** GET /api/pay/orders/{sessionId} -> gateway GET /v1/pay/orders/{session_id} (order + refunds[] + itemized_receipt). */
export async function GET(request: NextRequest, context: Context): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const { sessionId } = await context.params;
  if (!isValidSessionId(sessionId)) return opsError("Invalid session id.", 400, "invalid_session_id");
  return proxyPayOpsJson(sessionPath(sessionId), { bearer: auth.token });
}

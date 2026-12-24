import type { NextRequest } from "next/server";
import { NextResponse } from "next/server";
import { validateCreateBody, type AgentBudgetKeysResponse } from "@/lib/agent-budgets";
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

const UPSTREAM = "/api/agent-budgets/keys";

/** Lists the signed in account's scoped agent budget keys. Falls back gracefully until the backend is deployed. */
export async function GET(request: NextRequest): Promise<NextResponse> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const result = await gatewayRequest<AgentBudgetKeysResponse>(UPSTREAM, { bearer: auth.token });
  if (!result.ok) {
    if (result.status === 404 || result.status === 405) {
      return jsonOk({ keys: [], unavailable: true });
    }
    return fromGatewayFailure(result);
  }
  const keys = Array.isArray(result.data?.keys) ? result.data.keys : [];
  return jsonOk({ keys });
}

/** Creates a scoped agent budget key. The plaintext kgb_ key is returned once and never cached. */
export async function POST(request: NextRequest): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400, "invalid_request");

  const check = validateCreateBody(body);
  if (!check.ok) return jsonError(check.error, 422, "invalid_request");

  const result = await gatewayRequest<unknown>(UPSTREAM, {
    method: "POST",
    bearer: auth.token,
    body: JSON.stringify(check.value),
  });
  if (!result.ok) {
    if (result.status === 404 || result.status === 405) {
      return jsonError("Agent budget keys are not available yet. Try again later.", 503, "unavailable");
    }
    return fromGatewayFailure(result);
  }
  return jsonOk(result.data, result.status === 200 ? 200 : 201);
}

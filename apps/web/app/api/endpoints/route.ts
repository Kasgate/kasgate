import type { NextRequest } from "next/server";
import type { NextResponse } from "next/server";
import { buildCreatePayload } from "@/lib/server/endpoint-input";
import { parseAgentListingBody } from "@/lib/seller-agent-listing";
import { gatewayRequest, getMinOutputSompi } from "@/lib/server/gateway";
import { checkPriceSompi } from "@/lib/validation";
import { fromGatewayFailure, isAuth, jsonError, jsonOk, readJsonBody, requireSession } from "@/lib/server/route";
import { stringifyWithIntegers } from "@/lib/safe-json";
import type { EndpointRead } from "@/lib/types";

export const dynamic = "force-dynamic";

export async function GET(request: NextRequest): Promise<NextResponse> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const result = await gatewayRequest<EndpointRead[]>("/v1/endpoints", { bearer: auth.token });
  return result.ok ? jsonOk(result.data) : fromGatewayFailure(result);
}

export async function POST(request: NextRequest): Promise<NextResponse> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400);

  // Agent listings use the same signed in session; the parsed body always carries visibility.
  if (body.listing_type !== undefined && body.listing_type !== "api") {
    const agent = parseAgentListingBody(body);
    if (!agent.ok) return jsonError(agent.error, 422, "invalid_request");
    if (agent.payload.price_sompi !== undefined) {
      const floor = await getMinOutputSompi();
      if (floor === null) return jsonError("Cannot verify the minimum price right now. Try again shortly.", 422, "invalid_request");
      const price = checkPriceSompi(agent.payload.price_sompi, floor);
      if (!price.ok) return jsonError(price.error, 422, "invalid_request");
    }
    const payload: Record<string, unknown> = { ...agent.payload, visibility: agent.payload.visibility };
    const sent = await gatewayRequest<unknown>("/v1/endpoints", {
      method: "POST",
      bearer: auth.token,
      body: stringifyWithIntegers(payload, ["price_sompi", "price_usd_micros"]),
    });
    return sent.ok ? jsonOk(sent.data, 201) : fromGatewayFailure(sent);
  }
  if (body.agent !== undefined || body.visibility !== undefined) {
    return jsonError("Agent details and visibility apply to agent listings only", 422, "invalid_request");
  }

  const built = await buildCreatePayload(body);
  if (!built.ok) return jsonError(built.error, 422);

  const result = await gatewayRequest<EndpointRead>("/v1/endpoints", {
    method: "POST",
    bearer: auth.token,
    body: stringifyWithIntegers(built.payload, ["price_sompi", "price_usd_micros"]),
  });
  return result.ok ? jsonOk(result.data, 201) : fromGatewayFailure(result);
}

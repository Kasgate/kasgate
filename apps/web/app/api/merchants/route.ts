import type { NextRequest } from "next/server";
import type { NextResponse } from "next/server";
import { checkChallenge } from "@/lib/challenge";
import { EXPECTED_AUTH_DOMAIN } from "@/lib/config";
import { checkMerchantCreate } from "@/lib/server/auth-input";
import { gatewayRequest } from "@/lib/server/gateway";
import { respondWithIssuedKey } from "@/lib/server/key-issue";
import { checkSameOrigin, fromGatewayFailure, jsonError, readJsonBody } from "@/lib/server/route";
import type { MerchantCreated } from "@/lib/types";
import { EMPTY_PUBLIC_MERCHANTS, isMerchantCategory, isMerchantChannel, normalizePublicMerchants } from "@/lib/merchants-showcase";

export const dynamic = "force-dynamic";

/**
 * Registers a merchant with a wallet signature over a purpose="register" challenge. The response carries the long-lived
 * api_key exactly once (shown once in the UI); the httpOnly cookie receives the `kgs_` session token only.
 */
export async function POST(request: NextRequest): Promise<NextResponse> {
  const blocked = checkSameOrigin(request);
  if (blocked) return blocked;

  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400);
  const checked = checkMerchantCreate(body);
  if (!checked.ok) return jsonError(checked.error, 422);
  const refusal = checkChallenge(checked.value.challenge, { purpose: "register", address: checked.value.kaspa_address, domain: EXPECTED_AUTH_DOMAIN });
  if (refusal) return jsonError(refusal, 422, "challenge_rejected");

  const result = await gatewayRequest<MerchantCreated>("/v1/merchants", { method: "POST", body: JSON.stringify(checked.value) });
  if (!result.ok) return fromGatewayFailure(result);
  return respondWithIssuedKey(result.data, 201);
}

const SHOWCASE_NO_STORE = { "Cache-Control": "no-store" };

/**
 * GET /api/merchants -> gateway GET /v1/merchants (public opt in "Merchants Accepting KasGate" showcase).
 * Forwards category, channel_type, q, limit and offset. When the gateway does not have the endpoint yet (404/405)
 * or is unreachable, answers 200 with an empty, valid payload so the page shows the Founding Merchants section.
 */
export async function GET(request: NextRequest): Promise<Response> {
  const sp = request.nextUrl.searchParams;
  const query: Record<string, string | number | undefined> = {};
  const category = (sp.get("category") ?? "").trim().toLowerCase();
  const channel = (sp.get("channel_type") ?? "").trim().toLowerCase();
  const q = (sp.get("q") ?? "").trim().slice(0, 120);
  if (category && category !== "all" && isMerchantCategory(category)) query.category = category;
  if (channel && channel !== "all" && isMerchantChannel(channel)) query.channel_type = channel;
  if (q) query.q = q;
  const limitRaw = sp.get("limit");
  const offsetRaw = sp.get("offset");
  query.limit = limitRaw && /^\d{1,3}$/.test(limitRaw) ? Math.min(100, Math.max(1, Number(limitRaw))) : 50;
  query.offset = offsetRaw && /^\d{1,6}$/.test(offsetRaw) ? Number(offsetRaw) : 0;

  const showcase = await gatewayRequest<unknown>("/v1/merchants", { query });
  if (!showcase.ok) return Response.json({ ...EMPTY_PUBLIC_MERCHANTS, unavailable: true }, { status: 200, headers: SHOWCASE_NO_STORE });
  return Response.json(normalizePublicMerchants(showcase.data), { status: 200, headers: SHOWCASE_NO_STORE });
}

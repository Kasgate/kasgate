import type { NextRequest } from "next/server";
import type { NextResponse } from "next/server";
import { EXPECTED_AUTH_DOMAIN } from "@/lib/config";
import { checkChallenge, type ChallengePurpose } from "@/lib/challenge";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, jsonError, jsonOk, readJsonBody, requireStrictSameOrigin } from "@/lib/server/route";
import { checkKaspaAddress } from "@/lib/validation";
import type { AuthChallenge, AuthChallengeRequest } from "@/lib/types";

export const dynamic = "force-dynamic";

const ALLOWED_PURPOSES = new Set<ChallengePurpose>(["login", "register", "payout_link", "step_up"]);

/**
 * Step 1 of wallet-signature login, registration, payout linking, or wallet step-up: asks the gateway for a
 * single-use challenge, then refuses to hand it to the browser unless its Domain, Purpose, Address and Expires
 * match what was requested.
 */
export async function POST(request: NextRequest): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400);
  const address = checkKaspaAddress(body.kaspa_address);
  if (!address.ok) return jsonError(address.error, 422);

  const rawPurpose = body.purpose === undefined ? "login" : body.purpose;
  if (typeof rawPurpose !== "string" || !ALLOWED_PURPOSES.has(rawPurpose as ChallengePurpose)) {
    return jsonError('purpose must be "login", "register", "payout_link", or "step_up"', 422);
  }
  const purpose = rawPurpose as ChallengePurpose;

  const payload: AuthChallengeRequest = { kaspa_address: address.value, purpose };
  const result = await gatewayRequest<AuthChallenge>("/v1/auth/challenge", { method: "POST", body: JSON.stringify(payload) });
  if (!result.ok) return fromGatewayFailure(result);

  const refusal = checkChallenge(result.data.challenge, {
    purpose,
    address: address.value,
    domain: EXPECTED_AUTH_DOMAIN,
    expiresAt: result.data.expires_at,
  });
  if (refusal) return jsonError(refusal, 502, "challenge_rejected");
  return jsonOk(result.data);
}

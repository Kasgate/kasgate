import type { NextRequest, NextResponse } from "next/server";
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
import type { PayoutSummaryRead, SettlementAssetSlug } from "@/lib/types";

export const dynamic = "force-dynamic";

const ALLOWED_ASSETS = new Set<SettlementAssetSlug>(["usdc:base", "usdt:base", "usdt:bnb", "usdt:solana"]);

export async function GET(): Promise<NextResponse> {
  const auth = await requireSession();
  if (!isAuth(auth)) return auth;

  const result = await gatewayRequest<PayoutSummaryRead>("/v1/merchants/me/payout", {
    bearer: auth.token,
  });
  return result.ok ? jsonOk(result.data) : fromGatewayFailure(result);
}

export async function PUT(request: NextRequest): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400);

  const mode = body.payout_mode;
  if (mode !== "kas" && mode !== "stablecoin") {
    return jsonError('payout_mode must be "kas" or "stablecoin"', 422);
  }

  const payload: Record<string, unknown> = { payout_mode: mode };

  if (typeof body.kaspa_address === "string" && body.kaspa_address.trim()) {
    payload.kaspa_address = body.kaspa_address.trim();
  }
  if (typeof body.challenge === "string" && body.challenge.trim()) {
    payload.challenge = body.challenge;
  }
  if (typeof body.signature === "string" && body.signature.trim()) {
    payload.signature = body.signature.trim();
  }
  if (typeof body.pubkey_hex === "string" && body.pubkey_hex.trim()) {
    payload.pubkey_hex = body.pubkey_hex.trim();
  } else if (typeof body.public_key === "string" && body.public_key.trim()) {
    payload.public_key = body.public_key.trim();
  }
  if (typeof body.settlement_asset === "string" && body.settlement_asset.trim()) {
    const slug = body.settlement_asset.trim() as SettlementAssetSlug;
    if (!ALLOWED_ASSETS.has(slug)) {
      return jsonError("settlement_asset must be one of usdc:base, usdt:base, usdt:bnb, usdt:solana", 422);
    }
    payload.settlement_asset = slug;
  }
  if (typeof body.settlement_address === "string" && body.settlement_address.trim()) {
    payload.settlement_address = body.settlement_address.trim();
  }
  if (typeof body.step_up_token === "string" && body.step_up_token.trim()) {
    payload.step_up_token = body.step_up_token.trim();
  }

  const result = await gatewayRequest<PayoutSummaryRead>("/v1/merchants/me/payout", {
    method: "PUT",
    bearer: auth.token,
    body: JSON.stringify(payload),
  });
  return result.ok ? jsonOk(result.data) : fromGatewayFailure(result);
}

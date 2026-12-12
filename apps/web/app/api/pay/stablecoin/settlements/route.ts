import { stablecoinCreateSettlement } from "@/lib/server/pay-stablecoin-proxy";
import { isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

/**
 * POST /api/pay/stablecoin/settlements -> gateway POST /v1/pay/stablecoin/settlements
 * ({session_id, settlement_rail, merchant_payout_address, buyer_refund_address}) -> the atomic 2-output settlement.
 */
export async function POST(request: Request): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  return stablecoinCreateSettlement(request, auth.token);
}

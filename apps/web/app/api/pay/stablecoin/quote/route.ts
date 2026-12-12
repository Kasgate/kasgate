import { stablecoinQuote } from "@/lib/server/pay-stablecoin-proxy";
import { isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

/** POST /api/pay/stablecoin/quote -> gateway POST /v1/pay/stablecoin/quote ({settlement_rail, merchant_payout_usd}). */
export async function POST(request: Request): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  return stablecoinQuote(request, auth.token);
}

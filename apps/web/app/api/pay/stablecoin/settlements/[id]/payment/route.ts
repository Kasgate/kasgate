import { stablecoinSubmitPayment } from "@/lib/server/pay-stablecoin-proxy";
import { isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ id: string }> };

/** POST /api/pay/stablecoin/settlements/{id}/payment -> gateway POST .../payment ({buyer_kas_txid}). */
export async function POST(request: Request, context: Context): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const { id } = await context.params;
  return stablecoinSubmitPayment(id, request, auth.token);
}

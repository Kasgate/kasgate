import { stablecoinReadSettlement } from "@/lib/server/pay-stablecoin-proxy";
import { isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ id: string }> };

/** GET /api/pay/stablecoin/settlements/{id} -> gateway GET /v1/pay/stablecoin/settlements/{id} (3-hash view). */
export async function GET(request: Request, context: Context): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const { id } = await context.params;
  return stablecoinReadSettlement(id, auth.token);
}

import { stablecoinSyncSettlement } from "@/lib/server/pay-stablecoin-proxy";
import { isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ id: string }> };

/** POST /api/pay/stablecoin/settlements/{id}/sync -> gateway POST .../sync (poll the provider, reconcile the 3 hashes). */
export async function POST(request: Request, context: Context): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const { id } = await context.params;
  return stablecoinSyncSettlement(id, auth.token);
}

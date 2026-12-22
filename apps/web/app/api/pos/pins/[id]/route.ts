import type { NextRequest } from "next/server";
import { isValidPosPinId } from "@/lib/pos";
import { posError, proxyPosJson } from "@/lib/server/pos-proxy";
import { checkSameOrigin, isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ id: string }> };

/** DELETE /api/pos/pins/{id} -> gateway DELETE /v1/pos/pins/{pin_id} (revoke staff PIN). */
export async function DELETE(request: NextRequest, context: Context): Promise<Response> {
  const blocked = checkSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  const { id } = await context.params;
  if (!isValidPosPinId(id)) return posError("Invalid staff PIN id.", 400, "invalid_pin_id");
  return proxyPosJson("/v1/pos/pins/" + encodeURIComponent(id), {
    method: "DELETE",
    bearer: auth.token,
    notFoundMeansUnavailable: true,
  });
}

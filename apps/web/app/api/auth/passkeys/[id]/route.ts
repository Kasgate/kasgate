import { NextResponse, type NextRequest } from "next/server";
import { gatewayRequest } from "@/lib/server/gateway";
import { fromGatewayFailure, isAuth, jsonError, requireSession, requireStrictSameOrigin } from "@/lib/server/route";

export const dynamic = "force-dynamic";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export async function DELETE(
  request: NextRequest,
  context: { params: Promise<{ id: string }> },
): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const { id } = await context.params;
  if (!UUID_RE.test(id)) return jsonError("invalid passkey id", 422);

  const result = await gatewayRequest<undefined>(`/v1/auth/passkeys/${encodeURIComponent(id)}`, {
    method: "DELETE",
    bearer: auth.token,
  });
  if (!result.ok) return fromGatewayFailure(result);
  return new NextResponse(null, { status: 204, headers: { "Cache-Control": "no-store" } });
}

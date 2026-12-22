import { NextResponse } from "next/server";
import {
  clearPosSessionCookie,
  posFetch,
  readPosSessionToken,
} from "@/lib/server/pos-proxy";
import { checkSameOrigin } from "@/lib/server/route";

export const dynamic = "force-dynamic";

/**
 * POST /api/pos/lock -> gateway POST /v1/pos/lock (best-effort) and ALWAYS clears kg_pos_session.
 */
export async function POST(request: Request): Promise<Response> {
  const blocked = checkSameOrigin(request);
  if (blocked) return blocked;

  const token = await readPosSessionToken();
  if (token) {
    try {
      await posFetch("/v1/pos/lock", {
        method: "POST",
        bearer: token,
        body: {},
        timeoutMs: 5_000,
      });
    } catch {
      // Best-effort upstream lock; cookie is always cleared below.
    }
  }

  const response = NextResponse.json(
    { locked: true },
    { status: 200, headers: { "Cache-Control": "no-store" } },
  );
  clearPosSessionCookie(response);
  return response;
}

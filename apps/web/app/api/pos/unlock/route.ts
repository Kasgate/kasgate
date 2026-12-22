import { NextResponse } from "next/server";
import { checkPosUnlockBody, stripPosToken } from "@/lib/pos";
import { parseGatewayJson } from "@/lib/safe-json";
import { PayOpsUpstreamError } from "@/lib/server/pay-ops-proxy";
import {
  POS_TOKEN_RE,
  posError,
  posFetch,
  posGatewayFailure,
  posUpstreamFailure,
  readCappedJsonBody,
  setPosSessionCookie,
} from "@/lib/server/pos-proxy";
import { checkSameOrigin } from "@/lib/server/route";

export const dynamic = "force-dynamic";

/**
 * POST /api/pos/unlock -> gateway POST /v1/pos/unlock.
 * Stores `pos_token` in the httpOnly `kg_pos_session` cookie and NEVER returns it to client JS.
 * Never touches the merchant owner session cookie.
 */
export async function POST(request: Request): Promise<Response> {
  const blocked = checkSameOrigin(request);
  if (blocked) return blocked;

  const parsed = await readCappedJsonBody(request);
  if (!parsed.ok) return parsed.response;

  const checked = checkPosUnlockBody(parsed.value);
  if (!checked.ok) return posError(checked.error, 422, "invalid_request");

  let raw;
  try {
    raw = await posFetch("/v1/pos/unlock", {
      method: "POST",
      body: checked.value,
    });
  } catch (error) {
    return posUpstreamFailure(error);
  }

  if (raw.status < 200 || raw.status >= 300) {
    return posGatewayFailure(raw, { notFoundMeansUnavailable: true });
  }

  let data: unknown;
  try {
    data = parseGatewayJson<unknown>(new TextDecoder("utf-8", { fatal: true }).decode(raw.bytes));
  } catch {
    return posUpstreamFailure(new PayOpsUpstreamError("unreadable"));
  }

  if (!data || typeof data !== "object" || Array.isArray(data)) {
    return posUpstreamFailure(new PayOpsUpstreamError("unreadable"));
  }

  const record = data as Record<string, unknown>;
  const posToken = typeof record.pos_token === "string" ? record.pos_token.trim() : "";
  if (!POS_TOKEN_RE.test(posToken)) {
    return posUpstreamFailure(new PayOpsUpstreamError("unreadable"));
  }

  const safeSession = stripPosToken(record);
  if (!safeSession) {
    return posUpstreamFailure(new PayOpsUpstreamError("unreadable"));
  }

  const response = NextResponse.json(safeSession, {
    status: 200,
    headers: { "Cache-Control": "no-store" },
  });
  setPosSessionCookie(response, posToken, safeSession.expires_at);
  return response;
}

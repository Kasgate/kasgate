import { checkOnrampRequestBody, parseOnrampResponse } from "@/lib/pay-phase-c";
import { isValidSessionId } from "@/lib/kasgate-pay";
import { parseGatewayJson } from "@/lib/safe-json";
import { opsError, payOpsFetch, PayOpsUpstreamError, readCappedBytes } from "@/lib/server/pay-ops-proxy";
import { checkSameOrigin } from "@/lib/server/route";

export const dynamic = "force-dynamic";

const MAX_BODY_BYTES = 8 * 1024;
const NO_STORE = { "Cache-Control": "no-store" } as const;

type Context = { params: Promise<{ sessionId: string }> };

function disabled(reason: string): Response {
  return Response.json({ enabled: false, reason }, { status: 200, headers: NO_STORE });
}

/**
 * POST /api/pay/sessions/{sessionId}/onramp -> gateway POST /v1/pay/sessions/{session_id}/onramp.
 * Public buyer route. Returns { enabled: false, reason } whenever the fiat on-ramp is not available,
 * and only forwards widget_url when it is a safe public https URL.
 */
export async function POST(request: Request, context: Context): Promise<Response> {
  const blocked = checkSameOrigin(request);
  if (blocked) return blocked;
  const { sessionId } = await context.params;
  if (!isValidSessionId(sessionId)) return opsError("Invalid session id.", 400, "invalid_session_id");

  // Streaming 8 KB cap: rejects on the declared Content-Length and cancels the stream as soon as it passes the cap.
  let bytes: Uint8Array;
  try {
    bytes = await readCappedBytes(request.body, MAX_BODY_BYTES, request.headers.get("content-length"));
  } catch (error) {
    if (error instanceof PayOpsUpstreamError && error.reason === "too_large") {
      return opsError("Request body must be a JSON object (max 8 KB).", 413, "payload_too_large");
    }
    return opsError("Request body could not be read.", 400, "invalid_request");
  }
  let text: string;
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
  } catch {
    return opsError("Request body must be valid JSON.", 400, "invalid_request");
  }
  let rawBody: unknown = {};
  if (text.trim() !== "") {
    try {
      rawBody = JSON.parse(text) as unknown;
    } catch {
      return opsError("Request body must be valid JSON.", 400, "invalid_request");
    }
  }
  const checked = checkOnrampRequestBody(rawBody);
  if (!checked.ok) return opsError(checked.error, 400, "invalid_request");

  let raw;
  try {
    raw = await payOpsFetch("/v1/pay/sessions/" + encodeURIComponent(sessionId) + "/onramp", { method: "POST", body: {} });
  } catch (error) {
    if (error instanceof PayOpsUpstreamError && error.reason === "unreachable") {
      return opsError("The KasGate gateway is unreachable. Try again shortly.", 502, "pay_upstream_unreachable");
    }
    return opsError("KasGate Pay returned an unreadable response.", 502, "pay_upstream_error");
  }
  // Gateway without the on-ramp feature (or unknown session): hide the option cleanly.
  if (raw.status === 404 || raw.status === 501) return disabled("onramp_not_configured");
  if (raw.status === 409 || raw.status === 410 || raw.status === 422) return disabled("onramp_unavailable");
  if (raw.status === 429) return disabled("onramp_rate_limited");
  if (raw.status < 200 || raw.status >= 300) return disabled("onramp_unavailable");

  let data: unknown;
  try {
    data = parseGatewayJson<unknown>(new TextDecoder("utf-8", { fatal: true }).decode(raw.bytes));
  } catch {
    return disabled("onramp_unavailable");
  }
  return Response.json(parseOnrampResponse(data), { status: 200, headers: NO_STORE });
}

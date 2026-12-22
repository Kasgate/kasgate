import { OFFRAMP_UNAVAILABLE } from "@/lib/pay-phase-c";
import { parseGatewayJson } from "@/lib/safe-json";
import { opsError, payOpsFetch, PayOpsUpstreamError, readCappedBytes } from "@/lib/server/pay-ops-proxy";
import { checkSameOrigin, isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

const MAX_BODY_BYTES = 8 * 1024;
const NO_STORE = { "Cache-Control": "no-store" } as const;

/** POST /api/pay/offramp/test -> gateway POST /v1/pay/offramp/test (merchant owner session, same-origin). */
export async function POST(request: Request): Promise<Response> {
  const blocked = checkSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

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
  if (text.trim() !== "") {
    let body: unknown;
    try {
      body = JSON.parse(text) as unknown;
    } catch {
      return opsError("Request body must be valid JSON.", 400, "invalid_request");
    }
    if (!body || typeof body !== "object" || Array.isArray(body) || Object.keys(body as Record<string, unknown>).length > 0) {
      return opsError("Request body must be an empty JSON object.", 400, "invalid_request");
    }
  }

  let raw;
  try {
    raw = await payOpsFetch("/v1/pay/offramp/test", { method: "POST", bearer: auth.token, body: {} });
  } catch (error) {
    if (error instanceof PayOpsUpstreamError && error.reason === "unreachable") {
      return opsError("The KasGate gateway is unreachable. Try again shortly.", 502, "pay_upstream_unreachable");
    }
    return opsError("KasGate Pay returned an unreadable response.", 502, "pay_upstream_error");
  }
  if (raw.status === 404 || raw.status === 501) {
    return Response.json({ ...OFFRAMP_UNAVAILABLE, partners: [], delivered: false }, { status: 200, headers: NO_STORE });
  }
  if (raw.status === 401) return opsError("Not signed in", 401);
  if (raw.status < 200 || raw.status >= 300) {
    if (raw.status >= 500) return opsError("KasGate Pay is temporarily unavailable. Try again shortly.", raw.status === 503 ? 503 : 502, "pay_upstream_error");
    let message = "The test event could not be sent (HTTP " + raw.status + ").";
    let code: string | undefined;
    try {
      const parsed = parseGatewayJson<unknown>(new TextDecoder("utf-8").decode(raw.bytes));
      if (parsed && typeof parsed === "object") {
        const rec = parsed as Record<string, unknown>;
        if (typeof rec.error === "string") message = rec.error;
        else if (typeof rec.detail === "string") message = rec.detail;
        if (typeof rec.code === "string") code = rec.code;
      }
    } catch {
      /* keep default message */
    }
    return opsError(message, raw.status, code);
  }
  let data: unknown = {};
  if (raw.bytes.byteLength > 0) {
    try {
      data = parseGatewayJson<unknown>(new TextDecoder("utf-8", { fatal: true }).decode(raw.bytes));
    } catch {
      return opsError("KasGate Pay returned an unreadable response.", 502, "pay_upstream_error");
    }
  }
  const rec = data && typeof data === "object" && !Array.isArray(data) ? (data as Record<string, unknown>) : {};
  // Only surface delivery outcome fields; never echo secrets or signatures.
  const out: Record<string, unknown> = { available: true, delivered: rec.delivered !== false && rec.ok !== false };
  if (typeof rec.status === "string" || typeof rec.status === "number") out.delivery_status = rec.status;
  if (typeof rec.status_code === "number") out.status_code = rec.status_code;
  if (typeof rec.event_id === "string") out.event_id = rec.event_id.slice(0, 128);
  return Response.json(out, { status: 200, headers: NO_STORE });
}

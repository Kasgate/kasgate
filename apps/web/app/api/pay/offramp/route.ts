import { checkOfframpConfigBody, normalizeOfframpConfig, OFFRAMP_UNAVAILABLE } from "@/lib/pay-phase-c";
import { parseGatewayJson } from "@/lib/safe-json";
import { opsError, payOpsFetch, PayOpsUpstreamError, readCappedBytes } from "@/lib/server/pay-ops-proxy";
import { checkSameOrigin, isAuth, requireSession } from "@/lib/server/route";

export const dynamic = "force-dynamic";

const MAX_BODY_BYTES = 8 * 1024;
const NO_STORE = { "Cache-Control": "no-store" } as const;

function unavailable(): Response {
  return Response.json({ ...OFFRAMP_UNAVAILABLE, partners: [] }, { status: 200, headers: NO_STORE });
}

function upstreamError(error: unknown): Response {
  if (error instanceof PayOpsUpstreamError && error.reason === "unreachable") {
    return opsError("The KasGate gateway is unreachable. Try again shortly.", 502, "pay_upstream_unreachable");
  }
  return opsError("KasGate Pay returned an unreadable response.", 502, "pay_upstream_error");
}

function parseBody(bytes: Uint8Array): { ok: true; data: unknown } | { ok: false } {
  try {
    return { ok: true, data: parseGatewayJson<unknown>(new TextDecoder("utf-8", { fatal: true }).decode(bytes)) };
  } catch {
    return { ok: false };
  }
}

function passthroughFailure(raw: { status: number; bytes: Uint8Array; headers: Headers }): Response {
  if (raw.status === 401) return opsError("Not signed in", 401);
  if (raw.status >= 500) return opsError("KasGate Pay is temporarily unavailable. Try again shortly.", raw.status === 503 ? 503 : 502, "pay_upstream_error");
  const parsed = parseBody(raw.bytes);
  const rec = parsed.ok && parsed.data && typeof parsed.data === "object" ? (parsed.data as Record<string, unknown>) : {};
  const detail = rec.detail;
  const message =
    typeof rec.error === "string"
      ? rec.error
      : typeof detail === "string"
        ? detail
        : detail && typeof detail === "object" && typeof (detail as { message?: unknown }).message === "string"
          ? String((detail as { message: string }).message)
          : "The off-ramp settings could not be saved (HTTP " + raw.status + ").";
  const code = typeof rec.code === "string" ? rec.code : undefined;
  return opsError(message, raw.status, code);
}

/** GET /api/pay/offramp -> gateway GET /v1/pay/offramp (merchant owner session). */
export async function GET(request: Request): Promise<Response> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;
  let raw;
  try {
    raw = await payOpsFetch("/v1/pay/offramp", { bearer: auth.token });
  } catch (error) {
    return upstreamError(error);
  }
  if (raw.status === 404 || raw.status === 501) return unavailable();
  if (raw.status < 200 || raw.status >= 300) return passthroughFailure(raw);
  const parsed = parseBody(raw.bytes);
  if (!parsed.ok || !parsed.data || typeof parsed.data !== "object" || Array.isArray(parsed.data)) {
    return upstreamError(new PayOpsUpstreamError("unreadable"));
  }
  return Response.json(normalizeOfframpConfig(parsed.data), { status: 200, headers: NO_STORE });
}

/** PUT /api/pay/offramp -> gateway PUT /v1/pay/offramp (merchant owner session, same-origin). */
export async function PUT(request: Request): Promise<Response> {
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
  let body: unknown;
  try {
    body = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)) as unknown;
  } catch {
    return opsError("Request body must be valid JSON.", 400, "invalid_request");
  }
  const checked = checkOfframpConfigBody(body);
  if (!checked.ok) return opsError(checked.error, 422, "invalid_request");

  let raw;
  try {
    raw = await payOpsFetch("/v1/pay/offramp", { method: "PUT", bearer: auth.token, body: checked.value });
  } catch (error) {
    return upstreamError(error);
  }
  if (raw.status === 404 || raw.status === 501) return unavailable();
  if (raw.status < 200 || raw.status >= 300) return passthroughFailure(raw);
  const parsed = parseBody(raw.bytes);
  if (!parsed.ok || !parsed.data || typeof parsed.data !== "object" || Array.isArray(parsed.data)) {
    return upstreamError(new PayOpsUpstreamError("unreadable"));
  }
  return Response.json(normalizeOfframpConfig(parsed.data), { status: raw.status, headers: NO_STORE });
}

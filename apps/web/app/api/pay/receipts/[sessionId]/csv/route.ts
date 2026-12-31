import { isValidPaySessionId, normalizeBuyerTaxReceiptCsv, receiptCsvFilename } from "@/lib/buyer-receipt";
import { extractErrorCode, extractErrorMessage } from "@/lib/server/gateway-errors";
import { opsError, PAY_OPS_MAX_JSON_BYTES, payOpsFetch, PayOpsUpstreamError } from "@/lib/server/pay-ops-proxy";
import { PAY_CORS_HEADERS, payPreflight } from "@/lib/server/pay-proxy";

export const dynamic = "force-dynamic";

type Context = { params: Promise<{ sessionId: string }> };

const SAFE_DISPOSITION_RE = /^attachment;\s*filename="[A-Za-z0-9_.-]{1,120}"$/;

/** GET /api/pay/receipts/{sessionId}/csv -> gateway GET /v1/pay/receipts/{session_id}/csv. */
export async function GET(_request: Request, context: Context): Promise<Response> {
  const { sessionId } = await context.params;
  if (!isValidPaySessionId(sessionId)) {
    return opsError("Invalid session id.", 400, "invalid_session_id", PAY_CORS_HEADERS);
  }

  let raw;
  try {
    raw = await payOpsFetch("/v1/pay/receipts/" + encodeURIComponent(sessionId) + "/csv", {
      accept: "text/csv",
      maxBytes: PAY_OPS_MAX_JSON_BYTES,
    });
  } catch (error) {
    if (error instanceof PayOpsUpstreamError && error.reason === "too_large") {
      return opsError("The tax receipt CSV response was too large.", 502, "pay_upstream_too_large", PAY_CORS_HEADERS);
    }
    if (error instanceof PayOpsUpstreamError && error.reason === "unreachable") {
      return opsError("The KasGate gateway is unreachable. Try again shortly.", 502, "pay_upstream_unreachable", PAY_CORS_HEADERS);
    }
    return opsError("KasGate Pay returned an unreadable response.", 502, "pay_upstream_error", PAY_CORS_HEADERS);
  }

  if (raw.status !== 200) {
    let bodyText = "";
    try {
      bodyText = new TextDecoder("utf-8").decode(raw.bytes);
    } catch {
      bodyText = "";
    }
    if (raw.status >= 500) {
      return opsError(
        "KasGate Pay is temporarily unavailable. Try again shortly.",
        raw.status === 503 ? 503 : 502,
        "pay_upstream_error",
        PAY_CORS_HEADERS,
      );
    }
    const retryAfter = raw.status === 429 ? raw.headers.get("retry-after")?.trim() ?? "" : "";
    const extra: Record<string, string> =
      retryAfter && /^\d{1,6}$/.test(retryAfter)
        ? { ...PAY_CORS_HEADERS, "Retry-After": retryAfter }
        : PAY_CORS_HEADERS;
    return opsError(extractErrorMessage(bodyText, raw.status), raw.status, extractErrorCode(bodyText), extra);
  }

  let csvText: string;
  try {
    csvText = new TextDecoder("utf-8", { fatal: true }).decode(raw.bytes);
  } catch {
    return opsError("KasGate Pay returned an unreadable CSV response.", 502, "pay_upstream_error", PAY_CORS_HEADERS);
  }

  const upstreamDisposition = raw.headers.get("content-disposition")?.trim() ?? "";
  const contentDisposition = SAFE_DISPOSITION_RE.test(upstreamDisposition)
    ? upstreamDisposition
    : 'attachment; filename="' + receiptCsvFilename(sessionId) + '"';

  return new Response(normalizeBuyerTaxReceiptCsv(csvText), {
    status: 200,
    headers: {
      ...PAY_CORS_HEADERS,
      "Content-Type": "text/csv; charset=utf-8",
      "Content-Disposition": contentDisposition,
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

export function OPTIONS(): Response {
  return payPreflight();
}

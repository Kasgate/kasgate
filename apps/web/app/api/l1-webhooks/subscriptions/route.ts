import type { NextRequest } from "next/server";
import { NextResponse } from "next/server";
import { IS_TESTNET } from "@/lib/config";
import { KASPA_UNAVAILABLE_MESSAGE } from "@/lib/errors";
import {
  isValidKaspaL1Address,
  isValidL1WebhookTargetUrl,
  sanitizePaymentHeader,
  validateBillingMode,
  validateL1WebhookEvents,
  validateMinConfirmations,
  type L1WebhookSubscriptionsResponse,
} from "@/lib/l1-webhooks";
import { parseGatewayJson } from "@/lib/safe-json";
import {
  extractErrorCode,
  extractErrorMessage,
  gatewayRaw,
  gatewayRequest,
  parseRetryAfter,
} from "@/lib/server/gateway";
import {
  fromGatewayFailure,
  isAuth,
  jsonError,
  jsonOk,
  readJsonBody,
  requireSession,
  requireStrictSameOrigin,
} from "@/lib/server/route";

export const dynamic = "force-dynamic";

const UPSTREAM = "/api/l1-webhooks/subscriptions";
const NO_STORE = { "Cache-Control": "no-store" } as const;

/** Lists the signed in merchant's Kaspa L1 webhook subscriptions and limits. */
export async function GET(request: NextRequest): Promise<NextResponse> {
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const result = await gatewayRequest<L1WebhookSubscriptionsResponse>(UPSTREAM, {
    bearer: auth.token,
  });
  if (!result.ok) {
    if (result.status === 404 || result.status === 405) {
      return jsonOk({ subscriptions: [], limits: null, unavailable: true });
    }
    return fromGatewayFailure(result);
  }
  return jsonOk(result.data);
}

/** Creates a Kaspa L1 webhook subscription, forwarding prepaid or HTTP 402 payment headers cleanly. */
export async function POST(request: NextRequest): Promise<NextResponse> {
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const body = await readJsonBody(request);
  if (!body) return jsonError("Request body must be a JSON object", 400, "invalid_request");

  const address = typeof body.address === "string" ? body.address.trim().toLowerCase() : "";
  if (!isValidKaspaL1Address(address, IS_TESTNET)) {
    return jsonError(
      IS_TESTNET
        ? "address must be a valid kaspatest: address"
        : "address must be a valid kaspa: address",
      422,
      "invalid_request",
    );
  }

  const targetUrl = typeof body.target_url === "string" ? body.target_url.trim() : "";
  if (!isValidL1WebhookTargetUrl(targetUrl)) {
    return jsonError("target_url must be a valid https:// URL", 422, "invalid_request");
  }

  const eventsCheck = validateL1WebhookEvents(body.events);
  if (!eventsCheck.ok) return jsonError(eventsCheck.error, 422, "invalid_request");

  const confCheck = validateMinConfirmations(body.min_confirmations ?? 1);
  if (!confCheck.ok) return jsonError(confCheck.error, 422, "invalid_request");

  const billingCheck = validateBillingMode(body.billing_mode);
  if (!billingCheck.ok) return jsonError(billingCheck.error, 422, "invalid_request");

  const payload: Record<string, unknown> = {
    address,
    target_url: targetUrl,
    events: eventsCheck.events,
    min_confirmations: confCheck.value,
  };
  if (billingCheck.value) payload.billing_mode = billingCheck.value;

  const extraHeaders: Record<string, string> = {};
  const prepaid = sanitizePaymentHeader(request.headers.get("x-kasgate-prepaid"));
  if (prepaid) extraHeaders["X-KasGate-Prepaid"] = prepaid;
  const paymentSig = sanitizePaymentHeader(request.headers.get("payment-signature"));
  if (paymentSig) extraHeaders["PAYMENT-SIGNATURE"] = paymentSig;

  const upstream = await gatewayRaw(UPSTREAM, {
    method: "POST",
    bearer: auth.token,
    body: JSON.stringify(payload),
    headers: Object.keys(extraHeaders).length > 0 ? extraHeaders : undefined,
  });

  if (!upstream) {
    return jsonError("The KasGate gateway is unreachable. Try again shortly.", 502);
  }

  const text = await upstream.text();

  if (upstream.status === 402) {
    const outHeaders: Record<string, string> = { ...NO_STORE };
    const payReq = upstream.headers.get("payment-required");
    if (payReq) outHeaders["PAYMENT-REQUIRED"] = payReq;
    const wwwAuth = upstream.headers.get("www-authenticate");
    if (wwwAuth) outHeaders["WWW-Authenticate"] = wwwAuth;

    let parsedBody: unknown = { error: "Payment required" };
    if (text) {
      try {
        parsedBody = parseGatewayJson<unknown>(text);
      } catch {
        parsedBody = { error: extractErrorMessage(text, 402) };
      }
    }
    return NextResponse.json(parsedBody, { status: 402, headers: outHeaders });
  }

  if (!upstream.ok) {
    const code = extractErrorCode(text);
    const message = extractErrorMessage(text, upstream.status);
    const retryAfter = parseRetryAfter(upstream.headers.get("retry-after"));
    if (code === "rpc_unavailable" || upstream.status === 503) {
      return jsonError(KASPA_UNAVAILABLE_MESSAGE, 503, "rpc_unavailable");
    }
    const status = upstream.status >= 500 && upstream.status !== 502 ? 502 : upstream.status;
    if (retryAfter !== undefined) {
      const errBody: Record<string, unknown> = { error: message, retry_after: retryAfter };
      if (code) errBody.code = code;
      return NextResponse.json(errBody, {
        status,
        headers: { ...NO_STORE, "Retry-After": String(retryAfter) },
      });
    }
    return jsonError(message, status, code);
  }

  try {
    const data = text ? parseGatewayJson<unknown>(text) : {};
    return jsonOk(data, upstream.status === 201 ? 201 : upstream.status);
  } catch {
    return jsonError("The gateway returned an unreadable response.", 502);
  }
}

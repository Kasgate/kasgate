import "server-only";
import type { NextRequest } from "next/server";
import { NextResponse } from "next/server";
import {
  isValidOnboardingAction,
  isValidOnboardingSessionId,
  normalizeOnboardingConfig,
  type GuidedOnboardingAction,
  type GuidedOnboardingConfig,
  type GuidedOnboardingSession,
} from "../guided-onboarding";
import { GATEWAY_INTERNAL_URL, extractErrorCode, extractErrorMessage, gatewayRequest } from "./gateway";
import {
  fromGatewayFailure,
  isAuth,
  jsonError,
  jsonOk,
  requireSession,
  requireStrictSameOrigin,
} from "./route";

const NO_STORE_HEADERS = { "Cache-Control": "no-store" } as const;

export const ONBOARDING_SSE_HEADERS = {
  "Content-Type": "text/event-stream; charset=utf-8",
  "Cache-Control": "no-cache, no-transform",
  Connection: "keep-alive",
  "X-Accel-Buffering": "no",
} as const;

async function readOptionalJsonBody(request: NextRequest): Promise<{ ok: true; body?: string } | { ok: false }> {
  const raw = await request.text();
  if (!raw.trim()) return { ok: true, body: undefined };
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return { ok: false };
    return { ok: true, body: JSON.stringify(parsed) };
  } catch {
    return { ok: false };
  }
}

/** Fetches GET /v1/onboarding/config and fails closed to { enabled: false }. */
export async function fetchOnboardingConfig(): Promise<GuidedOnboardingConfig> {
  const result = await gatewayRequest<unknown>("/v1/onboarding/config", { method: "GET" });
  if (!result.ok || result.status !== 200) {
    return { enabled: false };
  }
  return normalizeOnboardingConfig(result.data);
}

/** Fail-closed boolean helper for server components and BFF route gates. */
export async function isGuidedOnboardingEnabled(): Promise<boolean> {
  const config = await fetchOnboardingConfig();
  return config.enabled === true;
}

function onboardingDisabledResponse(): NextResponse {
  return jsonError("Guided Store Setup is not enabled on this network", 404, "onboarding_disabled");
}

/**
 * Proxies GET /v1/onboarding/config with a fail-closed fallback.
 * If the gateway is unreachable or returns a non-200 status, returns 200 { enabled: false }.
 */
export async function proxyOnboardingConfig(): Promise<NextResponse<GuidedOnboardingConfig>> {
  const config = await fetchOnboardingConfig();
  return NextResponse.json(config, { status: 200, headers: NO_STORE_HEADERS });
}

export async function proxyCreateOnboardingSession(request: NextRequest): Promise<NextResponse> {
  if (!(await isGuidedOnboardingEnabled())) return onboardingDisabledResponse();
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const parsed = await readOptionalJsonBody(request);
  if (!parsed.ok) return jsonError("Request body must be a JSON object", 400, "invalid_request");

  const result = await gatewayRequest<GuidedOnboardingSession>("/v1/onboarding/sessions", {
    method: "POST",
    bearer: auth.token,
    body: parsed.body ?? "{}",
  });
  return result.ok ? jsonOk(result.data, result.status) : fromGatewayFailure(result);
}

export async function proxyGetOnboardingSession(request: NextRequest, id: string): Promise<NextResponse> {
  if (!(await isGuidedOnboardingEnabled())) return onboardingDisabledResponse();
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const sessionId = id.trim();
  if (!isValidOnboardingSessionId(sessionId)) {
    return jsonError("Invalid session identifier", 400, "invalid_request");
  }

  const result = await gatewayRequest<GuidedOnboardingSession>(`/v1/onboarding/sessions/${encodeURIComponent(sessionId)}`, {
    method: "GET",
    bearer: auth.token,
  });
  return result.ok ? jsonOk(result.data, result.status) : fromGatewayFailure(result);
}

/**
 * Proxies POST /v1/onboarding/sessions/{id}/{action} while preserving HTTP 428 approval JSON payloads intact.
 */
export async function proxyOnboardingSessionAction(
  request: NextRequest,
  id: string,
  action: GuidedOnboardingAction,
): Promise<NextResponse> {
  if (!(await isGuidedOnboardingEnabled())) return onboardingDisabledResponse();
  const blocked = requireStrictSameOrigin(request);
  if (blocked) return blocked;
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const sessionId = id.trim();
  if (!isValidOnboardingSessionId(sessionId)) {
    return jsonError("Invalid session identifier", 400, "invalid_request");
  }
  if (!isValidOnboardingAction(action)) {
    return jsonError("Unsupported session action", 400, "invalid_request");
  }

  const parsed = await readOptionalJsonBody(request);
  if (!parsed.ok) return jsonError("Request body must be a JSON object", 400, "invalid_request");

  let upstream: Response;
  try {
    upstream = await fetch(
      `${GATEWAY_INTERNAL_URL}/v1/onboarding/sessions/${encodeURIComponent(sessionId)}/${action}`,
      {
        method: "POST",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
          Authorization: `Bearer ${auth.token}`,
        },
        body: parsed.body ?? "{}",
        cache: "no-store",
        signal: AbortSignal.timeout(15_000),
      },
    );
  } catch {
    return jsonError("Gateway unavailable", 502, "gateway_unavailable");
  }

  const text = await upstream.text();
  let data: unknown = null;
  if (text.trim()) {
    try {
      data = JSON.parse(text);
    } catch {
      data = null;
    }
  }

  // Preserve HTTP 428 Precondition Required approval payload intact for the client diff modal.
  if (upstream.status === 428 && data && typeof data === "object") {
    return NextResponse.json(data, { status: 428, headers: NO_STORE_HEADERS });
  }

  if (upstream.ok) {
    return jsonOk(data ?? {}, upstream.status);
  }

  return fromGatewayFailure({
    ok: false,
    status: upstream.status,
    message: extractErrorMessage(text, upstream.status),
    code: extractErrorCode(text),
  });
}

export async function proxyOnboardingSessionEvents(request: NextRequest, id: string): Promise<Response> {
  if (!(await isGuidedOnboardingEnabled())) return onboardingDisabledResponse();
  const auth = await requireSession(request);
  if (!isAuth(auth)) return auth;

  const sessionId = id.trim();
  if (!isValidOnboardingSessionId(sessionId)) {
    return jsonError("Invalid session identifier", 400, "invalid_request");
  }

  const upstreamController = new AbortController();
  const onAbort = () => upstreamController.abort();
  if (request.signal.aborted) {
    upstreamController.abort();
  } else {
    request.signal.addEventListener("abort", onAbort, { once: true });
  }

  let upstream: Response;
  try {
    upstream = await fetch(
      `${GATEWAY_INTERNAL_URL}/v1/onboarding/sessions/${encodeURIComponent(sessionId)}/events`,
      {
        method: "GET",
        headers: {
          Accept: "text/event-stream",
          Authorization: `Bearer ${auth.token}`,
        },
        cache: "no-store",
        signal: upstreamController.signal,
      },
    );
  } catch {
    request.signal.removeEventListener("abort", onAbort);
    return jsonError("Event stream unavailable", 502, "gateway_unavailable");
  }

  if (!upstream.ok || !upstream.body) {
    request.signal.removeEventListener("abort", onAbort);
    const status = upstream.status >= 500 && upstream.status !== 502 ? 502 : upstream.status || 502;
    return jsonError("Unable to subscribe to session events", status, "stream_unavailable");
  }

  const body = upstream.body;
  const stream = new ReadableStream<Uint8Array>({
    async start(controller) {
      const reader = body.getReader();
      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          if (value) controller.enqueue(value);
        }
        controller.close();
      } catch {
        try {
          controller.close();
        } catch {
          /* already closed */
        }
      } finally {
        request.signal.removeEventListener("abort", onAbort);
        reader.releaseLock();
      }
    },
    cancel() {
      upstreamController.abort();
      request.signal.removeEventListener("abort", onAbort);
    },
  });

  return new Response(stream, {
    status: 200,
    headers: ONBOARDING_SSE_HEADERS,
  });
}

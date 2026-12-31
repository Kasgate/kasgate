import "server-only";
import {
  checkPaymentSubmit,
  checkQuoteRequest,
  checkSettlementCreate,
  isValidSettlementId,
  parseStablecoinConfig,
  parseStablecoinQuote,
  parseStablecoinSettlement,
} from "../kasgate-pay-stablecoin";
import { opsError, proxyPayOpsJson, readOpsBody, type PayOpsRequest } from "./pay-ops-proxy";

/**
 * Wave 4C stablecoin checkout proxy: /api/pay/stablecoin/* -> gateway /v1/pay/stablecoin/*.
 *
 * The gateway's quote / settlement / payment / sync routes are merchant-authenticated, so these Next.js routes forward
 * the signed-in merchant's httpOnly session (never a key from the browser) and are same-origin only (no CORS; POSTs
 * pass the Origin check in requireSession). Only GET /config is public: it carries no merchant data (rails, fee
 * parameters and stablecoin limits) and answers CORS "*" so auto.js on merchant sites can show the caps.
 *
 * Every upstream call goes through payOpsFetch: no-store, redirects refused, 15 s timeout, streaming 2 MiB byte cap,
 * whitelisted request fields only, and 2xx bodies are re-validated (the 2-output invariants) before they reach the
 * browser. Upstream URLs and 5xx details never leak.
 */

export const STABLECOIN_CONFIG_CORS: Record<string, string> = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, OPTIONS",
  "Access-Control-Allow-Headers": "Accept",
  "Access-Control-Max-Age": "600",
};

type Upstream = Pick<PayOpsRequest, "baseUrl" | "fetchImpl" | "timeoutMs">;

export function stablecoinConfig(upstream: Upstream = {}): Promise<Response> {
  return proxyPayOpsJson("/v1/pay/stablecoin/config", {
    ...upstream,
    validate: (data) => parseStablecoinConfig(data) !== null,
    extraHeaders: STABLECOIN_CONFIG_CORS,
  });
}

export async function stablecoinQuote(request: Request, bearer: string, upstream: Upstream = {}): Promise<Response> {
  const body = await readOpsBody(request);
  if (body === null) return opsError("Request body must be a JSON object (max 8 KB).", 400, "invalid_request");
  const checked = checkQuoteRequest(body);
  if (!checked.ok) return opsError(checked.error, 422, "invalid_request");
  return proxyPayOpsJson("/v1/pay/stablecoin/quote", { ...upstream, method: "POST", bearer, body: checked.value, validate: (d) => parseStablecoinQuote(d) !== null });
}

export async function stablecoinCreateSettlement(request: Request, bearer: string, upstream: Upstream = {}): Promise<Response> {
  const body = await readOpsBody(request);
  if (body === null) return opsError("Request body must be a JSON object (max 8 KB).", 400, "invalid_request");
  const checked = checkSettlementCreate(body);
  if (!checked.ok) return opsError(checked.error, 422, "invalid_request");
  return proxyPayOpsJson("/v1/pay/stablecoin/settlements", {
    ...upstream,
    method: "POST",
    bearer,
    body: checked.value,
    validate: (d) => {
      const s = parseStablecoinSettlement(d);
      return s !== null && s.session_id === checked.value.session_id && s.rail === checked.value.settlement_rail;
    },
  });
}

function settlementPath(id: string, suffix = ""): string {
  return "/v1/pay/stablecoin/settlements/" + encodeURIComponent(id) + suffix;
}

export function stablecoinReadSettlement(id: string, bearer: string, upstream: Upstream = {}): Promise<Response> {
  if (!isValidSettlementId(id)) return Promise.resolve(opsError("Invalid settlement id.", 400, "invalid_settlement_id"));
  return proxyPayOpsJson(settlementPath(id), { ...upstream, bearer, validate: (d) => parseStablecoinSettlement(d)?.id === id });
}

export async function stablecoinSubmitPayment(id: string, request: Request, bearer: string, upstream: Upstream = {}): Promise<Response> {
  if (!isValidSettlementId(id)) return opsError("Invalid settlement id.", 400, "invalid_settlement_id");
  const body = await readOpsBody(request);
  if (body === null) return opsError("Request body must be a JSON object (max 8 KB).", 400, "invalid_request");
  const checked = checkPaymentSubmit(body);
  if (!checked.ok) return opsError(checked.error, 422, "invalid_request");
  return proxyPayOpsJson(settlementPath(id, "/payment"), { ...upstream, method: "POST", bearer, body: checked.value, validate: (d) => parseStablecoinSettlement(d)?.id === id });
}

export function stablecoinSyncSettlement(id: string, bearer: string, upstream: Upstream = {}): Promise<Response> {
  if (!isValidSettlementId(id)) return Promise.resolve(opsError("Invalid settlement id.", 400, "invalid_settlement_id"));
  return proxyPayOpsJson(settlementPath(id, "/sync"), { ...upstream, method: "POST", bearer, validate: (d) => parseStablecoinSettlement(d)?.id === id });
}

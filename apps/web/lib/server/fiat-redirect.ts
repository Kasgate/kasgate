import "server-only";
import { isSafeHttpsUrl, parseSafeHttpsUrl, validateFiatRedirectAmount } from "@/lib/pay-phase-c";

/**
 * Server only helpers for the hosted fiat links. The external targets come only from private server env vars
 * (FIAT_ONRAMP_URL, FIAT_OFFRAMP_URL). Server components pass booleans to the UI; the target URLs are never
 * sent to client JavaScript and only appear as the Location header of the /go/* redirect.
 */

/** True when the card purchase target is configured as a safe public https URL. */
export function isFiatBuyEnabled(): boolean {
  return isSafeHttpsUrl(process.env.FIAT_ONRAMP_URL?.trim());
}

/** True when the cash out target is configured as a safe public https URL. */
export function isFiatSellEnabled(): boolean {
  return isSafeHttpsUrl(process.env.FIAT_OFFRAMP_URL?.trim());
}

export interface FiatRedirectOptions {
  /** Only /go/buy-kas opts in to passing a strictly allowlisted USD amount query param. */
  allowAmountParam?: boolean;
  /** Raw amount query parameter extracted from the incoming request URL. */
  rawAmount?: string | null;
}

/**
 * Builds a 302 redirect to the configured target, or 404 when it is unset or not a safe public https URL.
 * Zero open redirect: arbitrary request query parameters are never read or forwarded. When allowAmountParam
 * is enabled, only a strictly validated USD amount (1 to 25000, up to 2 decimals) is appended without
 * overriding any server configured query parameters (such as from, to, or an existing amount).
 */
export function buildFiatRedirectResponse(
  rawEnvValue: string | undefined,
  options?: FiatRedirectOptions,
): Response {
  const target = parseSafeHttpsUrl(typeof rawEnvValue === "string" ? rawEnvValue.trim() : undefined);
  if (!target) {
    return new Response("Not Found", { status: 404, headers: { "Cache-Control": "no-store" } });
  }
  if (options?.allowAmountParam) {
    const validAmount = validateFiatRedirectAmount(options.rawAmount);
    if (validAmount && !target.searchParams.has("amount")) {
      target.searchParams.set("amount", validAmount);
    }
  }
  return new Response(null, {
    status: 302,
    headers: { Location: target.href, "Cache-Control": "no-store", "Referrer-Policy": "no-referrer" },
  });
}

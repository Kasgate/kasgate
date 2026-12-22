import "server-only";
import { isSafeHttpsUrl, parseSafeHttpsUrl } from "@/lib/pay-phase-c";

/**
 * Server-only helpers for the hosted fiat links. The external targets come only from private server env vars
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

/**
 * Builds a 302 redirect to the configured target, or 404 when it is unset or not a safe public https URL.
 * Request query parameters are never read or appended, so there is no open redirect.
 */
export function buildFiatRedirectResponse(rawEnvValue: string | undefined): Response {
  const target = parseSafeHttpsUrl(typeof rawEnvValue === "string" ? rawEnvValue.trim() : undefined);
  if (!target) {
    return new Response("Not Found", { status: 404, headers: { "Cache-Control": "no-store" } });
  }
  return new Response(null, {
    status: 302,
    headers: { Location: target.href, "Cache-Control": "no-store", "Referrer-Policy": "no-referrer" },
  });
}

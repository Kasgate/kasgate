import { KASPA_NETWORK } from "@/lib/config";
import { kasgatePayAutoJs } from "@/lib/kasgate-pay-auto-js";
import { isFiatBuyEnabled } from "@/lib/server/fiat-redirect";

export const dynamic = "force-dynamic";

const HEADERS = {
  "Content-Type": "application/javascript; charset=utf-8",
  "Access-Control-Allow-Origin": "*",
  "Cache-Control": "public, max-age=300, s-maxage=300, stale-while-revalidate=3600",
  "X-Content-Type-Options": "nosniff",
  "Cross-Origin-Resource-Policy": "cross-origin",
};

/** Pre-rendered variants for this deployment's Kaspa network; only the boolean buyKasEnabled flag varies at runtime. */
const AUTO_JS_BUY_OFF = kasgatePayAutoJs(KASPA_NETWORK, { buyKasEnabled: false });
const AUTO_JS_BUY_ON = kasgatePayAutoJs(KASPA_NETWORK, { buyKasEnabled: true });

/** /pay/v1/auto.js: the one-line KasGate Pay embed (zero dependencies) for this deployment's Kaspa network. */
export function GET(): Response {
  const body = isFiatBuyEnabled() ? AUTO_JS_BUY_ON : AUTO_JS_BUY_OFF;
  return new Response(body, { status: 200, headers: HEADERS });
}

export function HEAD(): Response {
  return new Response(null, { status: 200, headers: HEADERS });
}

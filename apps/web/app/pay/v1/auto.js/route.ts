import { KASPA_NETWORK } from "@/lib/config";
import { kasgatePayAutoJs } from "@/lib/kasgate-pay-auto-js";

export const dynamic = "force-static";

const HEADERS = {
  "Content-Type": "application/javascript; charset=utf-8",
  "Access-Control-Allow-Origin": "*",
  "Cache-Control": "public, max-age=300, stale-while-revalidate=3600",
  "X-Content-Type-Options": "nosniff",
  "Cross-Origin-Resource-Policy": "cross-origin",
};

/** The build's network (NEXT_PUBLIC_KASPA_NETWORK): live-only on kaspa:mainnet, demo / sandbox on testnet-10. */
const AUTO_JS = kasgatePayAutoJs(KASPA_NETWORK);

/** /pay/v1/auto.js: the one-line KasGate Pay embed (zero dependencies) for this deployment's Kaspa network. */
export function GET(): Response {
  return new Response(AUTO_JS, { status: 200, headers: HEADERS });
}

export function HEAD(): Response {
  return new Response(null, { status: 200, headers: HEADERS });
}

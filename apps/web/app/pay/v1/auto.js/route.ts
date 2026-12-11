import { KASGATE_PAY_AUTO_JS } from "@/lib/kasgate-pay-auto-js";

export const dynamic = "force-static";

const HEADERS = {
  "Content-Type": "application/javascript; charset=utf-8",
  "Access-Control-Allow-Origin": "*",
  "Cache-Control": "public, max-age=300, stale-while-revalidate=3600",
  "X-Content-Type-Options": "nosniff",
  "Cross-Origin-Resource-Policy": "cross-origin",
};

/** https://kasgate.dagvault.io/pay/v1/auto.js: the one-line KasGate Pay embed (zero dependencies, testnet-10). */
export function GET(): Response {
  return new Response(KASGATE_PAY_AUTO_JS, { status: 200, headers: HEADERS });
}

export function HEAD(): Response {
  return new Response(null, { status: 200, headers: HEADERS });
}

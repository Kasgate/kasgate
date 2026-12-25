import { proxyCovenantParams } from "@/lib/server/covenants-params-proxy";

/**
 * Evaluated per request (the upstream fetch inside is `no-store`), so nothing is baked in at build time. The response's
 * own `Cache-Control: public, max-age=60` is ordinary HTTP caching for browsers and CDNs, not a server-side cache.
 */
export const dynamic = "force-dynamic";

/**
 * GET /api/covenants/params -> gateway GET /v1/covenants/params (validated testnet-10 covenant parameters).
 * On Mainnet, a gateway 403 covenants_testnet_only is answered with HTTP 200
 * { available: false, network: "kaspa:mainnet", detail: "Covenant features are available on Testnet 10 only." }
 * and Cache-Control: no-store, never a 502.
 */
export async function GET(): Promise<Response> {
  return proxyCovenantParams();
}

const ALLOW = "GET, HEAD, OPTIONS";

/** CORS preflight for the public, read-only document. */
export function OPTIONS(): Response {
  return new Response(null, {
    status: 204,
    headers: { Allow: ALLOW, "Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": ALLOW, "Cache-Control": "no-store" },
  });
}

function methodNotAllowed(): Response {
  return new Response(JSON.stringify({ error: "method_not_allowed", message: "Use GET." }), {
    status: 405,
    headers: { "Content-Type": "application/json; charset=utf-8", Allow: ALLOW, "Cache-Control": "no-store", "Access-Control-Allow-Origin": "*" },
  });
}

export const POST = methodNotAllowed;
export const PUT = methodNotAllowed;
export const PATCH = methodNotAllowed;
export const DELETE = methodNotAllowed;

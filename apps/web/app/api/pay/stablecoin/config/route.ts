import { STABLECOIN_CONFIG_CORS, stablecoinConfig } from "@/lib/server/pay-stablecoin-proxy";

export const dynamic = "force-dynamic";

/** GET /api/pay/stablecoin/config -> gateway GET /v1/pay/stablecoin/config (public: rails, fee parameters, stablecoin limits). */
export function GET(): Promise<Response> {
  return stablecoinConfig();
}

export function OPTIONS(): Response {
  return new Response(null, { status: 204, headers: STABLECOIN_CONFIG_CORS });
}

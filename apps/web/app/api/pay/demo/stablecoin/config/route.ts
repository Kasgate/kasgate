import { demoDisabledResponse, serverDemoFlowsEnabled } from "@/lib/demo-gate";
import { demoStablecoinConfig } from "@/lib/server/pay-stablecoin-demo";
import { STABLECOIN_CONFIG_CORS } from "@/lib/server/pay-stablecoin-proxy";

export const dynamic = "force-dynamic";

export async function GET(): Promise<Response> {
  if (!serverDemoFlowsEnabled()) return demoDisabledResponse();
  return demoStablecoinConfig();
}

export function OPTIONS(): Response {
  return new Response(null, { status: 204, headers: { ...STABLECOIN_CONFIG_CORS, "Cache-Control": "no-store" } });
}

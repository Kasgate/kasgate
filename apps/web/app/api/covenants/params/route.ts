import { proxyCovenantParams } from "@/lib/server/covenants-params-proxy";

export const dynamic = "force-dynamic";

/** GET /api/covenants/params -> gateway GET /v1/covenants/params (testnet-10 covenant parameters, cached 60 seconds). */
export async function GET(): Promise<Response> {
  return proxyCovenantParams();
}

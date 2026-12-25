import { proxyWellKnown } from "@/lib/server/well-known-x402-proxy";

export const dynamic = "force-dynamic";

/** GET /.well-known/kasrelay.json -> gateway GET /.well-known/kasrelay.json (KasRelay discovery manifest). */
export async function GET(): Promise<Response> {
  return proxyWellKnown("kasrelay.json");
}

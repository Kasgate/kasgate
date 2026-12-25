import { proxyWellKnown } from "@/lib/server/well-known-x402-proxy";

export const dynamic = "force-dynamic";

/** GET /.well-known/kasgate-keys.json -> gateway GET /.well-known/kasgate-keys.json (receipt signing keys). */
export async function GET(): Promise<Response> {
  return proxyWellKnown("kasgate-keys.json");
}

import { proxyWellKnownX402 } from "@/lib/server/well-known-x402-proxy";

export const dynamic = "force-dynamic";

/** GET /.well-known/x402 -> gateway GET /.well-known/x402 (x402 discovery catalog). */
export async function GET(): Promise<Response> {
  return proxyWellKnownX402();
}

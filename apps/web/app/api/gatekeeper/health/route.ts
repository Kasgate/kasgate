import { proxyGatekeeperHealth } from "@/lib/server/gatekeeper-health";

export const dynamic = "force-dynamic";

/** Public Gatekeeper canary feed (redirects refused, 64 KB body cap, offline fallback). */
export async function GET(): Promise<Response> {
  return proxyGatekeeperHealth();
}

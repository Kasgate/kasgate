import { forwardPay, payPreflight } from "@/lib/server/pay-proxy";

export const dynamic = "force-dynamic";

/** GET /api/pay/config -> gateway GET /v1/pay/config (testnet-10 rate, rails, simulate flag). */
export async function GET(): Promise<Response> {
  return forwardPay("/v1/pay/config", { notFoundMeansUnavailable: true });
}

export function OPTIONS(): Response {
  return payPreflight();
}

import type { EndpointRead } from "./types";

export type SettlementRouteLabel = "Direct L1";

/** Dashboard label for endpoints with a fixed KAS price. Payments settle directly on Kaspa L1. */
export function settlementRouteLabel(
  endpoint: Pick<EndpointRead, "price_currency" | "price_sompi" | "pricing_mode">,
): SettlementRouteLabel | null {
  if (endpoint.pricing_mode === "metered" || endpoint.price_currency !== "KAS" || endpoint.price_sompi === null) return null;
  try {
    BigInt(endpoint.price_sompi);
  } catch {
    return null;
  }
  return "Direct L1";
}

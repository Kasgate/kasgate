import type { EndpointRead } from "./types";

/** GateKeeper / 402: calls of 20 KAS or more settle directly on L1; smaller calls are routed via the vault. */
export const VAULT_THRESHOLD_SOMPI = 2_000_000_000n;
export type SettlementRouteLabel = "Direct L1" | "Vault-batched";

/**
 * Dashboard label for how an endpoint's paid calls settle. KAS-priced endpoints compare their price with the 20 KAS
 * threshold. USD-priced and metered endpoints are quoted in KAS per call, so the route depends on each quote.
 */
export function settlementRouteLabel(
  endpoint: Pick<EndpointRead, "price_currency" | "price_sompi" | "pricing_mode">,
): SettlementRouteLabel | null {
  if (endpoint.pricing_mode === "metered" || endpoint.price_currency !== "KAS" || endpoint.price_sompi === null) return null;
  let sompi: bigint;
  try {
    sompi = BigInt(endpoint.price_sompi);
  } catch {
    return null;
  }
  return sompi >= VAULT_THRESHOLD_SOMPI ? "Direct L1" : "Vault-batched";
}

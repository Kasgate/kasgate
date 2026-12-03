/** Slugs of the endpoints KasGate itself runs on the demo merchant, labelled "Demo" in the Directory. */
export const DEMO_ENDPOINT_SLUGS: ReadonlySet<string> = new Set(["demo-httpbin", "kas-price", "kaspa-network", "kaspa-address"]);

export const DEMO_TOOLTIP = "Run by KasGate for demonstration; traffic includes KasGate test wallets.";

export function isDemoEndpoint(slug: string): boolean {
  return DEMO_ENDPOINT_SLUGS.has(slug);
}

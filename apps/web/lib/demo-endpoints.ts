/** Slugs of the endpoints KasGate itself runs on the demo merchant, labelled "Demo" in the Directory. */
export const DEMO_ENDPOINT_SLUGS: ReadonlySet<string> = new Set(["demo-httpbin", "kas-price", "kaspa-network", "kaspa-address"]);

/** Payout addresses of the KasGate demo merchant. A demo slug only counts when it also pays to one of these. */
export const DEMO_MERCHANT_PAY_TO: ReadonlySet<string> = new Set([
  "kaspatest:qpp4pfqlztd9phu9smstamuydskst3ahdah7gdl70jqnfpn5glf36wp0u4dzn",
]);

export const DEMO_TOOLTIP = "Run by KasGate for demonstration; traffic includes KasGate test wallets.";

export function isDemoEndpoint(entry: { slug: string; pay_to: string }): boolean {
  return DEMO_ENDPOINT_SLUGS.has(entry.slug) && DEMO_MERCHANT_PAY_TO.has(entry.pay_to);
}

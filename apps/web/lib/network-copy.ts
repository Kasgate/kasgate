import { IS_TESTNET } from "./config";

/**
 * Docs code samples (snippets, JSON examples, curl) are written for Kaspa testnet-10. On a Mainnet Beta build they are
 * shown with the mainnet equivalents: kaspa:mainnet, kaspa: addresses, the kasgate.app host, and no TN10 sandbox notes.
 * Testnet-10 builds return the text unchanged.
 */
const MAINNET_SAMPLE_REPLACEMENTS: readonly (readonly [RegExp, string])[] = [
  [/https:\/\/testnet\.kasgate\.app/g, "https://kasgate.app"],
  [/kaspa:testnet-10/g, "kaspa:mainnet"],
  [/kaspatest:/g, "kaspa:"],
  [/data-mode="testnet"/g, 'data-mode="mainnet"'],
  [/"network": "testnet-10"/g, '"network": "mainnet"'],
  [/(--network |network=")testnet-10/g, "$1mainnet"],
  [/Kaspa testnet-10 payment txid/g, "Kaspa mainnet payment txid"],
  [/ {3}# TN10 stablecoin refunds and demo orders: \{"sandbox_simulate":true\}/g, ""],
  [/\n\s*"router": "tn10-sandbox-bridge",/g, ''],
  [/\n\s*"status": "simulated_settled",/g, ''],
  [/<64 lowercase hex: L1 payment txid, or null for a sandbox settlement>/g, "<64 lowercase hex: L1 payment txid>"],
  [/<64 lowercase hex: L1 txid or 1:1 sandbox settlement reference>/g, "<64 lowercase hex: L1 txid>"],
  [/\n\s*"settlement_mode": "tn10_sandbox",/g, ''],
  [/testnet-10/g, "mainnet"],
  [/keep it secret, testnet only/g, "keep it secret"],
  [/\.to_address\("testnet"\)/g, '.to_address("mainnet")'],
  [/\/path\/to\/testnet-buyer\.key/g, "/path/to/buyer.key"],
  [/\n\n\/\/ With data-demo="true" only:[^\n]*\nwindow\.addEventListener\("kasgate-pay:demo-receipt"[^\n]*\n[^\n]*\n\}\);/g, ""],
];

export function networkSample(text: string, isTestnet: boolean = IS_TESTNET): string {
  if (isTestnet) return text;
  let out = text;
  for (const [pattern, replacement] of MAINNET_SAMPLE_REPLACEMENTS) out = out.replace(pattern, replacement);
  return out;
}

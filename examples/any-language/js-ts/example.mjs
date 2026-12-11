#!/usr/bin/env node
// 3-step KasGate HTTP 402 flow, Node 18+ and no dependencies:
//   KASGATE_PREPAID_TOKEN=<X-KasGate-Prepaid value> node example.mjs
// Optional: KASGATE_GATEWAY_URL, KASGATE_ENDPOINT_PATH, KASGATE_ENCRYPTED=1, KASGATE_REQUEST_TARGET, KASGATE_TIMEOUT_SECONDS.
// Exit codes: 0 ok, 1 request/protocol failure, 2 configuration error (including a missing KASGATE_PREPAID_TOKEN).
import {
  KasGateError,
  challengeSchemes,
  configFromEnv,
  fetchReceipt,
  parseChallenge,
  payWithPrepaid,
  receiptTxid,
  requestChallenge,
} from "./kasgate402.mjs";

async function main() {
  const cfg = configFromEnv();

  // Step 1: unpaid call -> 402 + PAYMENT-REQUIRED
  const first = await requestChallenge(cfg);
  console.log(`[1/3] GET ${cfg.endpointUrl} -> ${first.status}`);
  if (first.status !== 402) throw new KasGateError(`expected 402 Payment Required, got HTTP ${first.status}`);
  const { challenge, source } = parseChallenge(first);
  console.log(`      PAYMENT-REQUIRED (${source}): x402Version=${challenge.x402Version ?? "?"} schemes=${challengeSchemes(challenge).join(",")}`);
  if (!cfg.prepaidToken) throw new KasGateError("set KASGATE_PREPAID_TOKEN (a signed X-KasGate-Prepaid value) to run steps 2-3", 2);

  // Step 2: retry with X-KasGate-Prepaid (+ optional Private 402 headers)
  const paid = await payWithPrepaid(cfg);
  console.log(`[2/3] GET ${cfg.endpointUrl} + X-KasGate-Prepaid -> ${paid.status}`);
  if (paid.status < 200 || paid.status > 299) throw new KasGateError(`paid retry failed with HTTP ${paid.status}`);
  console.log(`      body: ${paid.text.slice(0, 200).trim()}`);
  const txid = receiptTxid(paid);
  console.log(`      txid: ${txid}`);

  // Step 3: fetch + check the signed receipt
  const { receipt, url } = await fetchReceipt(cfg, txid, paid);
  console.log(`[3/3] GET ${url} -> 200`);
  console.log(`      receipt: scheme=${receipt.scheme} txid=${receipt.txid}`);
  console.log("      note: gateway_signature not verified here; see packages/js-client verifyReceipt");
  console.log("OK");
}

main().catch((err) => {
  console.error(`error: ${err instanceof Error ? err.message : "unexpected failure"}`);
  /** @type {any} */ (globalThis).process.exitCode = err instanceof KasGateError ? err.exitCode : 1;
});

# kasgate-client

JavaScript/TypeScript buyer SDK for [KasGate](https://github.com/kasgate/kasgate). It answers HTTP 402 challenges on `kaspa:testnet-10`, enforces your spend cap, signs one Kaspa transaction (98.5% to the merchant on output 0, 1.5% / 0.2 KAS floor to the treasury on output 1) and retries with `PAYMENT-SIGNATURE`.

This package pays **testnet-10 only**. Mainnet and any other network are refused at construction and when a challenge is validated. Keep buyer keys off disk logs and out of source control; the client never prints or persists them.

## Install

This package lives in the KasGate repository (it is not on the public npm registry yet):

```bash
git clone https://github.com/kasgate/kasgate.git
cd kasgate/packages/js-client
npm install
npm run build
```

Node.js 20 or newer. The built package is ESM and CommonJS, with TypeScript types.

## Quickstart

```ts
import { KasGateClient, receiptOf, trialReceiptOf } from "kasgate-client";

const key = process.env.KASGATE_BUYER_KEY; // 64 hex chars: the funded kaspatest: key
if (!key) throw new Error("set KASGATE_BUYER_KEY");
const url = "https://api.kasgate.io/p/demo";

// 1. Free trial call: signs a trial text and never spends KAS (while the endpoint offers one).
const trialClient = new KasGateClient(key, { network: "kaspa:testnet-10" });
const trial = await trialClient.trialRequest("GET", url);
console.log(trial.status, trialReceiptOf(trial));

// 2. Paid call: answers the 402 with one Kaspa transaction, refusing anything above 1 KAS.
const client = new KasGateClient(key, {
  network: "kaspa:testnet-10",
  useFreeTrials: false,
  utxoProvider, // your function: (address) => UTXOs confirmed for this key
});
const paid = await client.get(url, { maxSpendKas: "1" });
console.log(paid.status, receiptOf(paid));
```

Generate a testnet key, fund the printed `kaspatest:` address from the TN10 faucet, then `export KASGATE_BUYER_KEY=$(cat buyer.key)`.

A `utxoProvider` (or a custom `paymentBuilder`) is required to pay: this package does not talk to a Kaspa node by itself. Message signatures (payer proofs, trial calls, signed prepaid reads) use `@noble/curves` Schnorr, the same construction as `apps/web` and `kaspa.sign_message`. A kaspa WASM SDK is not a dependency: it is large and awkward under dual ESM/CJS builds.

## Safety

- `maxPriceSompi` (default 20 KAS) is a hard per-call circuit breaker, checked against the recomputed total before anything is signed. A per-call `maxSpendKas` / `maxPriceKas` can only tighten it, never raise it.
- `sessionBudgetSompi` is an optional session cap (the MCP server's spend budget): a quote is reserved before signing, committed on a settled receipt, and released on failure.
- At most one payment is made per call. A 409 `payment_replayed` becomes `PaymentReplayedError`. A 402 `payment_expired` is re-challenged once.
- Challenges are validated before signing: `kaspa-exact-v1` on `kaspa:testnet-10`, fee `max(ceil(amount * 150 / 10_000), min_output_sompi)`, merchant output at least `2 * min_output_sompi`, unexpired nonce.
- Free trials (`X-KasGate-Trial-Offer`, `X-KasGate-Trial`, `X-KasGate-Trial-Receipt`) move no coins. The signed text is rebuilt locally from this request.
- Prepaid balance and refunds-status reads send `X-KasGate-Balance-Timestamp` and `X-KasGate-Balance-Signature`. The two purposes (`kasgate:v1:prepaid-balance-read` and `kasgate:v1:refunds-status-read`) are not interchangeable.

## What is not ported

This SDK mirrors the public Python `kasgate_client` methods that a TypeScript buyer needs for 402 payment, trials, signed prepaid reads and credit-status confirmation. The following Python surfaces are deliberately not ported:

- `KasGateSyncClient` (this package is async)
- Catalog discovery (`discover`) and directory pagination
- Prepaid deposits (`prepaid_deposit`) and prepaid debit calls (`prepaid_request`)
- Refund request and cancel (`prepaid_refund_request`, `prepaid_refund_cancel`); signed `GET /v1/prepaid/refunds/status` is ported
- Built-in Kaspa node RPC / UTXO provider (pass `utxoProvider`)
- Merchant webhook signature helpers
- The MCP server (`packages/mcp-server`)

## Scripts

```bash
npm run typecheck
npm test
npm run build
```

Tests mock `fetch` and never contact a gateway, kaspad or the network.

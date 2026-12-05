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

Node.js 22 or newer for paying (the RPC client needs a global `WebSocket`; Node 20 works with `npm install ws`). The built package is ESM and CommonJS, with TypeScript types.

Payments are signed with the official Kaspa WASM SDK, which is not on npm in a current build (the npm `kaspa-wasm` and `@kasdk/nodejs` builds are older and the testnet-10 node rejects their signatures). Download `kaspa-wasm32-sdk-v2.1.0.zip` from the [Rusty Kaspa releases](https://github.com/kaspanet/rusty-kaspa/releases), unzip it and set `KASPA_WASM_PATH` to its `nodejs/kaspa` folder, or pass the loaded module as the `kaspa` client option.

## Quickstart

```ts
import { KasGateClient, receiptOf } from "kasgate-client";

const key = process.env.KASGATE_BUYER_KEY; // 64 hex chars: the funded kaspatest: key
if (!key) throw new Error("set KASGATE_BUYER_KEY");
const client = new KasGateClient(key, { network: "kaspa:testnet-10", useFreeTrials: false });

// Answers the 402 with one real Kaspa transaction (0.6 KAS), refusing anything above 1 KAS.
const response = await client.get("https://gw-kasgate.dagvault.io/p/demo-httpbin", { maxSpendKas: "1" });
console.log(response.status, receiptOf(response)?.txId);
```

`receiptOf(response)` includes `responseSha256` (lowercase hex SHA-256 of the raw response body bytes, taken from a single `arrayBuffer` read before JSON/text decoding), `responseHashHeader` (the `X-KasGate-Response-Hash` value, or `null` if the header is absent) and `responseHashMatch` (`true`/`false` when the header is present, compared case-sensitively to the lowercase digest, or `null` when it is absent). Pass `verifyResponseHash: true` to throw `ResponseHashMismatchError` when the header is present and does not match; a header that is not 64 lowercase hex characters is also a mismatch. Prepaid debit receipts are not in this package (that path is not ported), so these fields appear on paid settlement receipts.


Generate a testnet key, fund the printed `kaspatest:` address from the TN10 faucet, then `export KASGATE_BUYER_KEY=$(cat buyer.key)`.

By default the client reads confirmed UTXOs over wRPC (the public testnet-10 Resolver, or `rpcUrl`) and builds ONE transaction with the Kaspa WASM `Generator`: output 0 the merchant, output 1 the treasury, change last, payload `kasgate:v1:<nonce>`, a network-fee cap and no change below 0.3 KAS. Inject `utxoProvider` or `paymentBuilder` to bring your own. Message signatures (payer proofs, trial calls, signed prepaid reads) use `@noble/curves` Schnorr.

Verified live on testnet-10: one paid call to the demo endpoint returned 200 with a receipt, transaction `766e2b6a19a1f2e560380d7547d4bb42cd2bd69c35bf5758155403cfde49b9d9` (accepted on api-tn10.kaspa.org). The free-trial, prepaid and credit paths are covered by mocked tests only.

## Safety

- `maxPriceSompi` (default 20 KAS) is a hard per-call circuit breaker, checked against the recomputed total before anything is signed. A per-call `maxSpendKas` / `maxPriceKas` can only tighten it, never raise it.
- `sessionBudgetSompi` is an optional session cap (the MCP server's spend budget): a quote is reserved before signing, committed on a settled receipt, and released on failure.
- At most one payment is made per call. A 409 `payment_replayed` becomes `PaymentReplayedError`. A 402 `payment_expired` is re-challenged once.
- Challenges are validated before signing: `kaspa-exact-v1` on `kaspa:testnet-10`, fee `max(ceil(amount * 150 / 10_000), min_output_sompi)`, merchant output at least `2 * min_output_sompi`, unexpired nonce.
- Free trials (`X-KasGate-Trial-Offer`, `X-KasGate-Trial`, `X-KasGate-Trial-Receipt`) move no coins. The signed text is rebuilt locally from this request.
- Prepaid balance and refunds-status reads send `X-KasGate-Balance-Timestamp` and `X-KasGate-Balance-Signature`. The two purposes (`kasgate:v1:prepaid-balance-read` and `kasgate:v1:refunds-status-read`) are not interchangeable.

## Catalog discovery

`discover(gatewayUrl, options)` (also `client.discover`) fetches `GET /v1/catalog` (or `GET /.well-known/x402` when `wellKnown` is true). It never pays or signs. Pass `minScore` (0-100) to require a kasgate-reputation-v1 score at or above that threshold; the query param is sent to the gateway and the page is filtered again on the client. A null score means a new seller and is excluded when `minScore` is set; omit it to include them.

```ts
const found = await discover("http://localhost:8000", { query: "weather", minScore: 60, fetch });
for (const item of found.items) {
  console.log(item.slug, item.reputation?.score ?? "new");
}
```

## Channel protocol helpers

`closeFee`, `closable`, `fitsCapacity`, `feeMass`, `networkFee` and `clampFeerate` match the Python channel SDK (PRs #41, #46, #47) using bigint integer math. Types `ChannelParams` (`GET /v1/channels/params`), `ChannelVoucher` and `ClosePlan` follow the gateway / Python schemas. Channels exist on testnet-10 only.

`renderChannelRedeem`, `p2shScriptPublicKeyHex` and `p2shAddress` render the locked `channel.sil` redeem script and its P2SH `kaspatest:` address without a SilverScript compiler (the bytecode template is `scripts/channel-template.json`). They refuse anything but testnet-10 (`network` byte 0x02, `kaspatest:` prefix). The caller must still apply the gateway-pinned treasury script public key, `timeoutDaa` (864000) and `maxMinerFee` (2_000_000) from `ChannelParams`; only buyer and seller keys vary per channel. 

The official Kaspa WASM SDK v2.1.0 (the Node build in `kaspa-wasm32-sdk-v2.1.0.zip`, folder `nodejs/kaspa`) is required for a CI smoke test that loads `covenantId`, `Transaction.populateGenesisCovenants` and `finalize` and checks them against Python-derived open-tx vectors. Set `KASPA_WASM_PATH` to run those tests locally; they skip when the path is unset outside CI.

The feerate clamp takes the mempool **relay** mass (compute mass including 100 grams per budget unit, storage mass excluded) and raises `min(estimate, cap // fee_mass)` to meet the 100 sompi/gram relay floor on `relay + 200` grams. It refuses only when that floor cannot be met under the cap, or when transaction mass exceeds 100,000.

`verifyReceipt` and `KasGateClient.enforceChannelReceipt` bind a channel-paid `kasgate-receipt-v1` to the request the buyer actually sent. Pass the original paid request's method, target (path + query) and body — never the `GET /v1/receipts/channel:<id>:<seq>` lookup URL. A trailing empty `?` is dropped so the fingerprint matches the gateway (`/p/foo?` hashes as `/p/foo`).

## Opening a channel (`ChannelBuyer`, testnet-10 only)

```ts
import { BuyerKey, ChannelBuyer, MemoryChannelStore, createKeySigner, createRpcChannelChain, loadChannelWasm } from "kasgate-client";

const kaspa = await loadChannelWasm(); // official Kaspa WASM SDK v2.1.0+ (KASPA_WASM_PATH)
const buyer = new ChannelBuyer({
  gatewayUrl: "https://gateway.example",
  signer: createKeySigner(kaspa, BuyerKey.fromHex(process.env.BUYER_KEY!)), // or a browser wallet implementing ChannelSigner
  chain: createRpcChannelChain(),
  store: new MemoryChannelStore(), // use a durable ChannelStore in production (see below)
  maxCapacitySompi: 1_000_000_000n, // required circuit breaker: the most one channel may lock
  expectedTreasuryAddress: "kaspatest:q...", // optional exact pin; there is no default (CONTRACTS and the Python SDK define no canonical testnet treasury constant)
});
const record = await buyer.open("my-endpoint", 600_000_000n);
```

`open` fetches `GET /v1/channels/params`, refuses anything but the pinned contract (`source_sha256`, `compiler_version`, `voucher_tag`, network `testnet-10`, `timeout_daa` 864000, `max_miner_fee_sompi` 2_000_000, a `kaspatest:` P2PK treasury, an on-curve merchant key, and mainnet), checks the caller's `maxCapacitySompi`, the gateway minimum and `maxSpendPerCallSompi`, renders the redeem locally, funds a new covenant (`populateGenesisCovenants`; the txid is the `finalize()` result, `tx.id` is stale) and registers it with `POST /v1/channels` (`409 not_found_retry` is retried 4 times, 3 s apart; `409 channel_exists` counts as registered). The funding transaction is byte-for-byte what the Python `ChannelBuyer` builds (every field except the random Schnorr signatures), checked against `tests/integration/channel_open.vector.json`.

**No keys in the library.** Signing goes through the injected `ChannelSigner`; chain access through `ChannelChain`; persistence through `ChannelStore`. `save` must be durable: the signed funding transaction is stored **before** it is broadcast. Two `ChannelBuyer` instances that share one store object are serialized in-process; a file-backed store must be used by only one buyer process (the lock is not cross-process). If the process dies between broadcast and register, a second `open` is refused (`ChannelStateError`) and `buyer.recover(covenantId)` finds the covenant UTXO on chain (or rebroadcasts the stored, identical transaction) and registers it, so it can never fund twice. This rebroadcast of the exact stored bytes is intentional and differs from the Python buyer, whose `register` only looks the covenant UTXO up and does not resubmit. Gateway answers other than success become `ChannelGatewayError` (`status`, `code`, `detail`).

## What is not ported

This SDK mirrors the public Python `kasgate_client` methods that a TypeScript buyer needs for 402 payment, trials, signed prepaid reads and credit-status confirmation. The following Python surfaces are deliberately not ported:

- `KasGateSyncClient` (this package is async)
- Directory pagination
- Prepaid deposits (`prepaid_deposit`) and prepaid debit calls (`prepaid_request`)
- Refund request and cancel (`prepaid_refund_request`, `prepaid_refund_cancel`); signed `GET /v1/prepaid/refunds/status` is ported
- Merchant webhook signature helpers
- Channel voucher/call, refund and close (open, register and recovery, the protocol types and the clamp helpers above are ported)
- The MCP server (`packages/mcp-server`)

## Scripts

```bash
npm run typecheck
npm test
npm run build
```

Tests mock `fetch` and use a fake payment builder: they never contact a gateway, kaspad or the network and do not need the Kaspa SDK.

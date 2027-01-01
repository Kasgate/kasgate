# kasgate-client

JavaScript/TypeScript buyer SDK for [KasGate](https://github.com/kasgate/kasgate). It answers HTTP 402 challenges on `kaspa:testnet-10` (default) or `kaspa:mainnet`, enforces your spend cap, signs one Kaspa transaction (the merchant on output 0, the platform fee on output 1) and retries with `PAYMENT-SIGNATURE`. It sends `X-KasGate-Fee-Version: 2` on the probe and the paid retry, so the fee is 1.0 % with a 0.2 KAS floor; it validates the advertised `extra.feeBps` and refuses a challenge outside 0..150 bps. A legacy challenge without a fee version is checked at 1.5 % on testnet-10 only (that fallback retires on 2026-12-31; mainnet is fee version 2 only).

The client pays on the one network it was constructed for: `network: "kaspa:testnet-10"` (default, `kaspatest:` wallet) or `"kaspa:mainnet"` (`kaspa:` wallet). Any other network is refused at construction; a challenge for the other network, or one whose `payTo` / `feeTo` use the other network's prefix, is refused before anything is signed, and the payment builder refuses recipients that are not on the wallet's network. Signed receipts are verified against the client's network (see *Network binding* below). Keep buyer keys off disk logs and out of source control; the client never prints or persists them.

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
const response = await client.get("https://gw-testnet.kasgate.app/p/demo-httpbin", { maxSpendKas: "1" });
console.log(response.status, receiptOf(response)?.txId);
```

The quickstart calls the Testnet 10 gateway at `https://gw-testnet.kasgate.app`. For Kaspa Mainnet, construct the client with `network: "kaspa:mainnet"` and a `kaspa:` key, and call the mainnet gateway at `https://gw.kasgate.app`.

`receiptOf(response)` includes `responseSha256` (lowercase hex SHA-256 of the raw response body bytes, taken from a single `arrayBuffer` read before JSON/text decoding), `responseHashHeader` (the `X-KasGate-Response-Hash` value, or `null` if the header is absent) and `responseHashMatch` (`true`/`false` when the header is present, compared case-sensitively to the lowercase digest, or `null` when it is absent). Pass `verifyResponseHash: true` to throw `ResponseHashMismatchError` when the header is present and does not match; a header that is not 64 lowercase hex characters is also a mismatch. Prepaid debit receipts are not in this package (that path is not ported), so these fields appear on paid settlement receipts.


Generate a testnet key, fund the printed `kaspatest:` address from the TN10 faucet, then `export KASGATE_BUYER_KEY=$(cat buyer.key)`.

By default the client reads confirmed UTXOs over wRPC (the public testnet-10 Resolver, or `rpcUrl`) and builds ONE transaction with the Kaspa WASM `Generator`: output 0 the merchant, output 1 the treasury, change last, payload `kasgate:v1:<nonce>`, a network-fee cap and no change below 0.3 KAS. Inject `utxoProvider` or `paymentBuilder` to bring your own. Message signatures (payer proofs, trial calls, signed prepaid reads) use `@noble/curves` Schnorr.

Verified live on testnet-10: one paid call to the demo endpoint returned 200 with a receipt, transaction `766e2b6a19a1f2e560380d7547d4bb42cd2bd69c35bf5758155403cfde49b9d9` (accepted on api-tn10.kaspa.org). The free-trial, prepaid and credit paths are covered by mocked tests only.

## Safety

- `maxPriceSompi` (default 20 KAS) is a hard per-call circuit breaker, checked against the recomputed total before anything is signed. A per-call `maxSpendKas` / `maxPriceKas` can only tighten it, never raise it.
- `sessionBudgetSompi` is an optional session cap (the MCP server's spend budget): a quote is reserved before signing, committed on a settled receipt, and released on failure.
- At most one payment is made per call. A 409 `payment_replayed` becomes `PaymentReplayedError`. A 402 `payment_expired` is re-challenged once.
- Challenges are validated before signing: `kaspa-exact-v1` on the client's network (address prefix `kaspatest:` or `kaspa:`), fee `max(ceil(amount * 100 / 10_000), min_output_sompi)` for standard endpoints (legacy fee version 1 on Testnet 10 and Kaspa node endpoints use `150` instead of `100`), merchant output at least `2 * min_output_sompi`, unexpired nonce.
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

`closeFee`, `closable`, `fitsCapacity`, `feeMass`, `networkFee` and `clampFeerate` match the Python channel SDK (PRs #41, #46, #47) using bigint integer math. Types `ChannelParams` (`GET /v1/channels/params`), `ChannelVoucher` and `ClosePlan` follow the gateway / Python schemas. Channels run on testnet-10; mainnet channels need the explicit `allowMainnet: true` opt-in (see *Network binding*).

`renderChannelRedeem`, `p2shScriptPublicKeyHex` and `p2shAddress` render the locked `channel.sil` redeem script and its P2SH `kaspatest:` address without a SilverScript compiler (the bytecode template is `scripts/channel-template.json`). Network byte 0x02 (testnet-10, `kaspatest:`) is the default; the mainnet byte 0x01 (`kaspa:` prefix via `p2shAddress(redeem, "kaspa:")`) is refused unless `renderChannelRedeem(args, { allowMainnet: true })`. The caller must still apply the gateway-pinned treasury script public key, `timeoutDaa` (864000) and `maxMinerFee` (2_000_000) from `ChannelParams`; only buyer and seller keys vary per channel. New channels use the 1.0 % close-fee covenant (`CHANNEL_CLOSE_FEE_BPS = 100n`); a channel opened on the earlier 1.5 % covenant renders with `renderChannelRedeem(args, { sourceSha256: CHANNEL_LEGACY_SOURCE_SHA256_150BPS })` and closes at `CHANNEL_LEGACY_CLOSE_FEE_BPS` (150).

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

`open` fetches `GET /v1/channels/params`, refuses anything but the pinned contract (`source_sha256`, `compiler_version`, `voucher_tag`, network `testnet-10`, `timeout_daa` 864000, `max_miner_fee_sompi` 2_000_000, a `kaspatest:` P2PK treasury, an on-curve merchant key, and mainnet), checks the caller's `maxCapacitySompi`, the gateway minimum and `maxSpendPerCallSompi`, renders the redeem locally, funds a new covenant (`populateGenesisCovenants`; the txid is the `finalize()` result, `tx.id` is stale) and registers it with a signed `POST /v1/channels` (`409 not_found_retry` is retried 4 times, 3 s apart; `409 channel_exists` counts as registered only when it reports the requested slug and price, see below). The funding transaction is byte-for-byte what the Python `ChannelBuyer` builds (every field except the random Schnorr signatures), checked against `tests/integration/channel_open.vector.json`.

**Signed registration.** `POST /v1/channels` carries a required `buyer_sig` (BIP-340 Schnorr, 128 lowercase hex) made with the channel's buyer key over `SHA256(SHA256(tag) || SHA256(tag) || message)` with `tag = "KasGate-Channel-Open-v1"` (the voucher digest construction). `message` is eight lines joined by LF, no extra trailing LF: `kasgate-channel-open-v1`, `testnet-10`, `slug`, `funding_txid`, `output_index` (decimal), `buyer_pubkey`, `capacity_sompi` (decimal) and `merchant_pubkey` (64 lowercase hex exactly as the request sends it, or an empty line when it sends none, so the message then ends with one LF). `open` and `recover` always send the `merchant_pubkey` of the params snapshot stored with the channel record (the key the channel was compiled and funded with; `GET /v1/channels/params` returns it on every endpoint: a per-channel key on a Private 402 endpoint, the static key otherwise) and sign it as the last line; the request helpers (`channelOpenMessage`, `channelOpenDigest`, `signChannelOpenIn`) also support leaving it out. The body also carries `expected_price_sompi`, the `price_sompi` of the params (an integer; unsigned, the gateway rejects a mismatch). The slug must match `^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$` and every hex/integer field is validated before anything is funded or signed. The answer must echo what was asked: a `201` `{channel_id, slug, price_sompi}` and a `409 channel_exists` (which carries the recorded `slug` and `price_sompi`) are accepted only when the slug equals the requested one and `price_sompi` is the integer from the params; otherwise `ChannelProtocolError` is thrown, the funded channel stays recorded locally (status `funded`) and can be refunded after the timeout. This needs a gateway that verifies `buyer_sig` and echoes the recorded channel; an older SDK cannot open channels on it. Shared vectors with the Python SDK (fixed key, with and without `merchant_pubkey`): `tests/vectors/channel_open_v1.json`.

**No keys in the library.** Signing goes through the injected `ChannelSigner` (the funding transaction via `signTransaction`, the registration digest via `signChannelOpenDigest`, a plain BIP-340 signature over the 32-byte digest with the buyer key, which `createKeySigner` implements; the SDK checks the signature against the buyer key before it sends anything); chain access through `ChannelChain`; persistence through `ChannelStore`. `save` must be durable: the signed funding transaction is stored **before** it is broadcast. Two `ChannelBuyer` instances that share one store object are serialized in-process; a file-backed store must be used by only one buyer process (the lock is not cross-process). If the process dies between broadcast and register, a second `open` is refused (`ChannelStateError`) and `buyer.recover(covenantId)` finds the covenant UTXO on chain (or rebroadcasts the stored, identical transaction) and registers it, so it can never fund twice. This rebroadcast of the exact stored bytes is intentional and differs from the Python buyer, whose `register` only looks the covenant UTXO up and does not resubmit. Gateway answers other than success become `ChannelGatewayError` (`status`, `code`, `detail`).

## Network binding (testnet-10 and mainnet)

| Network | `network` option | Address prefix | Channel network byte |
| --- | --- | --- | --- |
| testnet-10 (default) | `kaspa:testnet-10` | `kaspatest:` | `0x02` |
| mainnet | `kaspa:mainnet` | `kaspa:` | `0x01` |

- **402 payments** work on both networks; the challenge network, both recipient prefixes and the wallet address must all match the client's network.
- **Receipts.** `verifyReceipt(receipt, body, pubkey, { network })` (default `kaspa:testnet-10`; the client passes its own network). `kasgate-receipt-v2` (tag `KasGate-Receipt-v2`) signs a `network` and an optional `gateway_origin` (pin it with `gatewayOrigin`); it verifies only for that network. `kasgate-receipt-v1` has no network and verifies only on testnet-10, never on mainnet.
- **Channels** (`ChannelBuyer`, `verifyChannelParams`, `resolveChannelNetwork`, `renderChannelRedeem`, `deriveChannelAddress`, `verifyChannelVoucher`): mainnet needs `allowMainnet: true` (default false; without it every mainnet path throws `ChannelNetworkError` / `ConfigurationError` naming the opt-in). The network byte is inside the covenant and the voucher digest, and the network name is line 2 of the signed channel-open message, so nothing signed on one network verifies on the other. A `ChannelBuyer` only accepts params and stored records for the network it was constructed for. Same switch as the Python SDK's `allow_mainnet=True` / `KASGATE_ALLOW_MAINNET=1`.
- Cross-network replay tests: `tests/cross-network.test.ts` (gateway-signed receipt vectors, Python voucher / open-digest / covenant vectors).

## Private 402 (privateMode, testnet-10 only)

`privateMode: true` encrypts request and response bodies between the buyer and the seller (kasgate-private-402-v1 in [docs/CONTRACTS.md](../../docs/CONTRACTS.md)). The gateway relays ciphertext; payment headers, the 402 challenge, amounts and timing stay in the clear. Testnet-10 only.

```ts
const client = new KasGateClient(key, { network: "kaspa:testnet-10", privateMode: true });
const response = await client.post("https://gateway.example/p/my-endpoint", {
  headers: { "content-type": "application/json" },
  body: JSON.stringify({ q: 1 }),
  private402Pin: { kid: "0123456789abcdef" }, // optional out-of-band pin
});
console.log(response.status, await response.json(), response.private?.contentType);
```

- The seller key (`private402 = {v, pubkey, kid}`) is read from `/v1/catalog/{slug}` and `/v1/directory` (cached per gateway and slug), or taken from a pinned pubkey. There is no probe request. The pubkey must be 32 bytes and `kid` the first 16 hex of its SHA-256. Copies that differ, or a pin (`private402Pin`, `privateKeyPins` by slug) that differs, fail closed with `PrivateKeyMismatch` before anything is paid. No published key and no pinned pubkey is `PrivateModeUnavailable`, and nothing is sent. HEAD and OPTIONS are refused in privateMode. A response carries `upstream-status` only on an outer HTTP 200, as a 3-digit string from 100 to 599; for "402" the body may be non-empty, for any other value it must be empty, and any other combination is a bad envelope (`PrivateResponseInvalid`). A paid send that ends in an error but whose response carries a settlement receipt (`PAYMENT-RESPONSE` or `X-KasGate-Receipt`) keeps its session budget spent instead of releasing it.
- In this phase (4A), free trials are refused in privateMode (`trialRequest` throws, and automatic trials are skipped), and `ChannelBuyer` calls are plaintext: privateMode covers the one-shot paid path of `KasGateClient` only.
- Every send uses a fresh ephemeral key and nonce. A GET still sends an envelope (empty body inside). WHATWG fetch cannot send a GET body, so without a custom `fetch` private GETs go over node:http(s) (`nodeHttpFetch`); a custom `fetch` must support a GET body. Outside Node (no node:http) and without such a `fetch`, a private GET raises `PrivateModeUnavailable` before anything is sent.
- Private requests never follow redirects, for any method: a 3xx raises `PrivateResponseInvalid` with its status, so the payment headers and envelope are never re-sent to another URL.
- A non-402 response must carry `X-KasGate-Encrypted: 1` and decrypt under the AAD of the exact request envelope and the HTTP status; otherwise `PrivateResponseInvalid` (with `status` and the gateway error `code`) is thrown and the body is never returned. The gateway's 402 challenge stays plaintext; a seller handler 402 arrives as a 200 with `response.private.upstreamStatus === "402"`. After a paid send, a 402 that carries `PAYMENT-RESPONSE` (or a receipt) means the payment settled: the client throws `PaymentRejectedError` and never re-challenges or pays again (a `payment_expired` 402 without a receipt keeps the single re-challenge).
- `response.bodyBytes`, `json()` and `text()` are the plaintext. Receipts are over the ciphertext: `receiptOf(response).responseSha256` and `verifyReceipt` use `receiptBodyBytes(response)` (the response envelope as received), and the receipt `request_sha256` is `requestSha256(p.requestMethod, p.requestTarget, p.requestEnvelope)` with `p = response.private`.

Sellers can use `private402Seller({ keyFile, handler })`: it reads the X25519 private key from a local file (64 hex or 32 raw bytes), decrypts requests (AAD target only from `X-KasGate-Request-Target`), calls `handler(Request)` with the plaintext, and returns the buffered response encrypted, with only content-type kept (an upstream 1xx, 204, 205 or 304 becomes 200 with an empty body and `upstream-status`; a handler 402 on an opened request is returned as HTTP 200 with an encrypted envelope that keeps the handler body and content-type and sets upstream-status "402", so a buyer never reads it as a payment challenge; only the gateway's own 402 challenge is plaintext). Use `seller.node(req, res)` or `seller.raw(...)` for incoming encrypted GETs, since a WHATWG Request cannot hold a GET body. It never throws: a method that is not an HTTP token or a URL that cannot be parsed is a plaintext 400 `bad_request`; a token method the envelope cannot carry (HEAD, OPTIONS, TRACE, CONNECT, or one that is not letters only, such as M-SEARCH) is a plaintext 400 `private_method_unsupported`; a handler failure is an encrypted 500 `internal_error` once the request was opened (plaintext 500 otherwise), and request bodies over `maxRequestBytes` (default 10 MiB) are a 413 in every entry. It never logs bodies, envelopes, plaintext or keys, and warns (without the key) when the key file is readable by group or others. A 32-byte key file of hex characters is rejected as a truncated hex key. `generatePrivate402Keypair()` makes a keypair on the seller's machine; keep the private key file out of source control.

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

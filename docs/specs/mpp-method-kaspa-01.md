# Kaspa Payment Method for HTTP Payment Authentication (`method="kaspa"`)

- **Document:** `mpp-method-kaspa-01`
- **Status:** Draft (Testnet-10 first, Mainnet compatible)
- **Base Protocol:** IETF `draft-httpauth-payment-01` (HTTP `Payment` Authentication Scheme)
- **Networks:** `kaspa:testnet-10`, `kaspa:mainnet`

## 1. Abstract

This specification defines the `kaspa` payment method (`method="kaspa"`) for the HTTP `Payment` authentication scheme (`WWW-Authenticate: Payment`, `Authorization: Payment`, and `Payment-Receipt`). It specifies two payment intents:

1. `intent="charge"`: one-shot Layer 1 Kaspa UTXO settlement (supporting both an already-broadcast transaction identifier `txid` and a gateway-submitted signed `rawTx`).
2. `intent="session"`: low-latency off-chain prepaid session debits backed by a Kaspa L1 deposit (`sessionType="kasgate-prepaid"`).

Responses to successful `Authorization: Payment` requests include a `Payment-Receipt` header carrying a canonical JSON receipt with an optional BIP-340 Schnorr signature verifiable against `/.well-known/kasgate-keys.json`.

## 2. Terminology & Encoding

- **Sompi:** Smallest indivisible unit of KAS (`1 KAS = 100,000,000 sompi`). All amounts in `request` objects are decimal strings of integer sompi.
- **Canonical JSON (JCS):** UTF-8 JSON serialized with lexicographically sorted object keys, no insignificant whitespace (`separators=(",", ":")`), and non-ASCII characters preserved.
- **Base64url (unpadded):** RFC 4648 Section 5 URL-safe base64 without `=` padding characters (`^[A-Za-z0-9_-]+$`). Decoders MUST reject padding, whitespace, invalid characters, and non-canonical trailing bits.
- **RFC 3339 UTC Timestamps:** Whole-second UTC timestamps ending in `Z` (e.g. `2026-12-23T12:00:00Z`).

## 3. HTTP 402 Challenge (`WWW-Authenticate: Payment`)

When a protected resource requires payment, the server responds with HTTP `402 Payment Required` and one or more `WWW-Authenticate: Payment` headers:

```http
HTTP/1.1 402 Payment Required
WWW-Authenticate: Payment id="<challenge_id>", realm="<gateway_host>", method="kaspa", intent="charge", expires="<rfc3339_utc>", request="<base64url-nopad JCS JSON>"
```

When the incoming HTTP request has a non-empty message body, the server MUST also bind the challenge to the SHA-256 body digest per RFC 9530:

```http
WWW-Authenticate: Payment id="<challenge_id>", realm="<gateway_host>", method="kaspa", intent="charge", expires="<rfc3339_utc>", request="<base64url-nopad JCS JSON>", digest="sha-256=:<base64>:"
```

When prepaid sessions are available on the resource, the server MAY emit a second `WWW-Authenticate: Payment` header with `intent="session"` and its own distinct challenge `id`.

All quoted parameter values MUST be sanitized to strip CR, LF, double quotes, backslashes, and ASCII control characters (`0x00-0x1F`, `0x7F`).

### 3.1 `intent="charge"` Request Object

The `request` parameter decodes to the following canonical JSON object:

```json
{
  "amount": "100000000",
  "currency": "KAS",
  "methodDetails": {
    "feeAddress": "kaspatest:qq...",
    "feeAmountSompi": "20000000",
    "memo": "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4",
    "merchantAddress": "kaspatest:qp...",
    "merchantAmountSompi": "80000000",
    "network": "kaspa:testnet-10",
    "paymentId": "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"
  },
  "recipient": "kaspatest:qp..."
}
```

- `amount`: Total sompi required across payment outputs.
- `currency`: Always `"KAS"`.
- `recipient`: Merchant or derived deposit Kaspa address.
- `methodDetails.network`: `"kaspa:mainnet"` or `"kaspa:testnet-10"`.
- `methodDetails.paymentId`: Server-issued challenge nonce.
- `methodDetails.merchantAddress`: Recipient Kaspa address for the merchant output.
- `methodDetails.merchantAmountSompi`: Exact sompi required for the merchant output.
- `methodDetails.feeAmountSompi`: Exact sompi required for the protocol fee output (`"0"` if none).
- `methodDetails.feeAddress`: Protocol fee Kaspa address. MUST be omitted when `feeAmountSompi` is `"0"`.
- `methodDetails.memo`: Challenge nonce bound to the transaction payload. Both `rawTx` and `txid` submissions MUST carry it in the transaction payload.

### 3.2 `intent="session"` Request Object

The `request` parameter decodes to the following canonical JSON object:

```json
{
  "amount": "100000000",
  "currency": "KAS",
  "methodDetails": {
    "depositUrl": "https://gw-testnet.kasgate.app/v1/prepaid/deposits",
    "network": "kaspa:testnet-10",
    "nonce": "f0e1d2c3b4a5f0e1d2c3b4a5f0e1d2c3",
    "sessionType": "kasgate-prepaid"
  },
  "recipient": "kaspatest:qp..."
}
```

## 4. Payment Credential (`Authorization: Payment`)

To satisfy a challenge, the client retries the HTTP request with:

```http
Authorization: Payment <base64url-nopad JSON>
```

The authentication scheme `Payment` is matched case-insensitively per RFC 9110. Other `Authorization` schemes (such as `Bearer` or `Basic`) are ignored by the payment layer and forwarded untouched.

### 4.1 Single-Rail Enforcement & Size Limit

- The `Authorization: Payment` header MUST NOT exceed 65,536 bytes (64 KB); oversized headers are rejected with HTTP `400 Bad Request`.
- `Authorization: Payment` MUST NOT be combined with any legacy or alternate payment header (`PAYMENT-SIGNATURE`, `X-K402-Payment`, `X-KasGate-Prepaid`, `X-KasGate-Trial`, `X-KasGate-Channel-Voucher`); combinations are rejected with HTTP `400 Bad Request`, regardless of the order in which the `Authorization` headers arrive.
- A request MUST NOT carry more than one `Authorization: Payment` header; multiple such headers are rejected with HTTP `400 Bad Request`. Non-Payment `Authorization` headers (such as `Bearer`) MAY accompany one `Authorization: Payment` header and are forwarded to the upstream unchanged, while every `Authorization: Payment` value is stripped before forwarding.

### 4.2 Credential JSON Schema

```json
{
  "challenge": {
    "digest": "sha-256=:<base64>:",
    "expires": "2026-12-23T12:05:00Z",
    "id": "mpp_0123456789abcdef0123456789abcdef",
    "intent": "charge",
    "method": "kaspa",
    "realm": "gw-testnet.kasgate.app",
    "request": "<base64url-nopad JCS JSON>"
  },
  "payload": {
    "txid": "<64-hex-lowercase>",
    "type": "txid"
  },
  "source": "optional-client-identifier"
}
```

Supported `payload` variants:

1. **`intent="charge"`, `payload.type == "txid"`**:
   - `txid`: 64-character hexadecimal Kaspa L1 transaction ID already broadcast to the network.
   - Verified against the server's L1 output verifier, exact amount/recipient checks, and atomic replay guard.
   - The transaction MUST include the exact UTF-8 transaction payload `kasgate:v1:<memo>`, where `<memo>` is the `methodDetails.memo` of the challenge being paid. This binds the transaction to that one challenge and prevents an unsettled mempool transaction from being redeemed against another challenge or endpoint. A transaction with a missing, empty, or different payload is rejected with HTTP 402 and no `Payment-Receipt`. The payload is part of the transaction id, so it cannot be changed after broadcast.
   - Output 0 MUST pay exactly `methodDetails.merchantAmountSompi` to `methodDetails.merchantAddress`, and output 1 MUST pay exactly `methodDetails.feeAmountSompi` to `methodDetails.feeAddress`.
2. **`intent="charge"`, `payload.type == "rawTx"`**:
   - `rawTx`: JSON-serialized signed Kaspa transaction.
   - `payerAddress`: Kaspa address matching the transaction inputs and network prefix.
   - `payerSignature`: 128-character hex Schnorr proof over the challenge nonce and transaction ID.
   - `txId` (optional): 64-character hex transaction ID (derived from `rawTx` if omitted).
   - Verified and broadcast through the gateway's exact-split submit-and-verify pipeline.
3. **`intent="session"`, `payload.type == "prepaid"`**:
   - `nonce`: Prepaid debit challenge nonce issued by the gateway's prepaid challenge endpoint.
   - `signature`: 128-character hex Schnorr signature by the depositing key over the prepaid debit message.
   - `payerAddress` (optional): Depositing Kaspa address.
   - Atomically debited from the payer's prepaid balance with single-use replay protection.

### 4.3 Challenge Binding Verification

Before executing settlement, the server MUST verify all of the following in constant time (`hmac.compare_digest`):

1. `challenge.method == "kaspa"` and `challenge.intent` is `"charge"` or `"session"`.
2. `challenge.realm` matches the gateway host realm.
3. `challenge.id` resolves to an active, unconsumed, non-expired challenge record in server storage bound to the target endpoint.
4. `challenge.request`, `challenge.expires`, and `challenge.intent` match the persisted challenge record byte-for-byte.
5. If a `digest` was issued on the challenge, provided in the credential, or the live request body is non-empty, all three MUST be present and match the live SHA-256 body digest.

On any verification failure, the server returns HTTP `402 Payment Required` (or `409 Conflict` on transaction/nonce replay) with a fresh `WWW-Authenticate: Payment` challenge and MUST NOT include `Payment-Receipt`.

## 5. Cryptographic Receipt (`Payment-Receipt`)

On successful `Authorization: Payment` responses (2xx / successful upstream relay), the server attaches:

```http
Payment-Receipt: <base64url-nopad JCS JSON>
```

Decoded canonical JSON structure:

```json
{
  "challengeId": "mpp_0123456789abcdef0123456789abcdef",
  "intent": "charge",
  "keysUrl": "https://gw-testnet.kasgate.app/.well-known/kasgate-keys.json",
  "method": "kaspa",
  "network": "kaspa:testnet-10",
  "receipt": {
    "endpoint_slug": "weather",
    "gateway_signature": "<128-hex BIP-340 Schnorr signature>",
    "key_id": "<64-hex x-only public key of the signing key>",
    "request_sha256": "<64-hex>",
    "response_sha256": "<64-hex>",
    "response_status": 200,
    "scheme": "kasgate-receipt-v1",
    "settled_at": "2026-12-23T12:00:01Z",
    "txid": "<64-hex txid or prepaid:<debit_id>>"
  },
  "reference": "<64-hex txid or debit_id>",
  "status": "success",
  "timestamp": "2026-12-23T12:00:01Z"
}
```

The top-level `network` names the gateway's Kaspa network. The inner `receipt` is the gateway's signed receipt object, unchanged:

- On `kaspa:testnet-10` it is `kasgate-receipt-v1` with exactly these fields: `endpoint_slug`, `key_id`, `request_sha256`, `response_sha256`, `response_status`, `scheme` (`"kasgate-receipt-v1"`), `settled_at`, `txid`, and `gateway_signature`. A v1 receipt has no inner `network` field.
- On `kaspa:mainnet` it is `kasgate-receipt-v2` (`scheme` is `"kasgate-receipt-v2"`), which has the same fields plus the signed `network` and, when configured, the signed `gateway_origin`.

`key_id` is the 64-character lowercase hex x-only secp256k1 public key of the key that signed the receipt. `gateway_signature` is the 128-character lowercase hex BIP-340 Schnorr signature.

When receipt signing is disabled on a development server, `receipt` is `null`.

### 5.1 BIP-340 Receipt Verification

The public keys are published at `keysUrl` (`/.well-known/kasgate-keys.json`):

```json
{
  "network": "kaspa:testnet-10",
  "receipt_signing_pubkey": "<64-hex active x-only public key, or null>",
  "receipt_signing_pubkeys": [
    {
      "key_id": "<64-hex, equal to pubkey>",
      "pubkey": "<64-hex>",
      "valid_from": "<RFC 3339 UTC>",
      "valid_until": "<RFC 3339 UTC, present on retired keys only>"
    }
  ]
}
```

`receipt_signing_pubkey` and `receipt_signing_pubkeys` are `null` when the gateway has no receipt signing key configured.

Clients verify `receipt` offline by:

1. Fetching `keysUrl` and selecting the entry of `receipt_signing_pubkeys` whose `key_id` equals `receipt.key_id`, checking that `receipt.settled_at` falls inside that entry's validity window.
2. Removing `gateway_signature` from `receipt` and computing the tagged SHA-256 digest of the canonical JSON of the remaining fields, using the tag `KasGate-Receipt-v1` for `scheme` `"kasgate-receipt-v1"` or `KasGate-Receipt-v2` for `"kasgate-receipt-v2"`. A v1 signature never verifies as v2, or the reverse.
3. Verifying the 64-byte BIP-340 Schnorr `gateway_signature` against that digest and the selected 32-byte x-only public key.
4. Checking `receipt.request_sha256`, `receipt.response_sha256`, and `receipt.response_status` against the request sent and the response received.

The server MUST NOT emit `Payment-Receipt` on any 4xx or 5xx error response.

## 6. Security Considerations

- **Challenge Binding:** Persisting the exact issued `request`, `expires`, `realm`, `intent`, `endpoint_id`, and `digest` server-side prevents clients from substituting cheaper amounts, different endpoints, or modified request bodies.
- **Transaction Payload Binding:** Every MPP `txid` payment must carry the payload `kasgate:v1:<memo>` of the challenge it pays. Because challenges at the same price quote identical outputs, the payload is what ties an unsettled transaction to one challenge and stops it from being redeemed against a fresh challenge on the same or another endpoint.
- **Replay Protection:** Both L1 transactions (`txid`, `rawTx`) and prepaid session nonces are guarded by atomic Redis locks and database unique constraints; consumed MPP challenge IDs are deleted upon successful settlement.
- **Digest Binding:** Non-empty request bodies are bound via RFC 9530 `sha-256=:<base64>:` digests, preventing a paid challenge for one request payload from being reused for a different payload.
- **Header Sanitization & Isolation:** Auth-param values strip CR, LF, quotes, backslashes, and control characters to prevent HTTP header injection. `Authorization: Payment` credentials are stripped before forwarding requests to upstream origins, while non-Payment `Authorization` headers (e.g. `Bearer`) are forwarded unchanged.
- **Cross-Network Domain Separation:** Every challenge and receipt explicitly names `kaspa:testnet-10` or `kaspa:mainnet`, and address prefix validation enforces network isolation so Testnet credentials cannot be replayed on Mainnet.

## 7. Test Vectors

### 7.1 Canonical `intent="charge"` Request Encoding

Input object:

```json
{"amount":"100000000","currency":"KAS","methodDetails":{"feeAddress":"kaspatest:qq000000000000000000000000000000000000000000000000000000000000","feeAmountSompi":"20000000","memo":"0123456789abcdef0123456789abcdef","merchantAddress":"kaspatest:qp000000000000000000000000000000000000000000000000000000000000","merchantAmountSompi":"80000000","network":"kaspa:testnet-10","paymentId":"0123456789abcdef0123456789abcdef"},"recipient":"kaspatest:qp000000000000000000000000000000000000000000000000000000000000"}
```

### 7.2 RFC 9530 Body Digest

- Request body bytes: `{"query":"kaspa"}` (UTF-8, 17 bytes)
- SHA-256 digest header parameter: `digest="sha-256=:$(echo -n '{"query":"kaspa"}' | openssl dgst -sha256 -binary | base64):"`

### 7.3 CORS Exposure

Gateways serving browser clients MUST include `WWW-Authenticate` and `Payment-Receipt` in `Access-Control-Expose-Headers` and allow `Authorization` in `Access-Control-Allow-Headers`.

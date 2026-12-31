# Kaspa x402 Standard Interoperability (`@kaspa-x402/client@1.0.3` & `kaspa-exact-v2`)

This document tracks KasGate's interoperability with the published `@kaspa-x402/client@1.0.3`
(`@kaspa-x402/core@1.0.3`) and the `kaspa-exact-v2` payment scheme used by x402 v2 buyers
(including ClawdMarket).

## What Works Today

- **Headers**:
  - `PAYMENT-REQUIRED`: base64-encoded JSON x402 v2 envelope emitted on `402 Payment Required`.
    Contains both `kaspa-exact-v2` (first, for standard clients) and `kaspa-exact-v1` (for older
    KasGate SDKs). `@kaspa-x402/client@1.0.3` selects the `kaspa-exact-v2` entry and skips
    `kaspa-exact-v1`.
  - `PAYMENT-SIGNATURE` and `X-PAYMENT`: base64-encoded JSON x402 v2 `PaymentPayload`. Sending
    both headers on the same request is rejected with `400 invalid_payment_header`. Both headers
    are stripped before proxying to the merchant upstream and listed in CORS `Access-Control-Allow-Headers`.
  - `PAYMENT-RESPONSE`: base64-encoded JSON x402 v2 `SettlementResponse` accepted by
    `DirectModeClient.applySettlement()`.
- **Networks**: `kaspa:testnet-10` and `kaspa:mainnet` (CAIP-2 format).
- **Scheme & profile**: `scheme: "exact"`, `extra.binding: "kaspa-exact-v2"`,
  `extra.profile: "standard-native"`, `extra.paymentFlow: "upfront"`, `extra.finality: "accepted"`,
  `extra.transactionEncoding: "kaspa-sdk-safe-json-v2.0.0"`.
- **Request binding & hashing**: Canonical URL normalization, `paymentRequirementsHash`,
  `requestHash`, `payment-identifier` extension, and `kaspa-schnorr-message-v1` authorization
  signature match `@kaspa-x402/core@1.0.3` byte-for-byte.

## Gaps Fixed in This PR

1. **Optional `resource` on `PaymentPayload`**: Standard x402 v2 payloads (including ClawdMarket
   `@x402/fetch` clients) may include a top-level `resource` (`ResourceInfo`) object.
   `ExactV2PaymentPayload` now accepts `resource: ResourceInfo | None = None`.
2. **Arbitrary x402 v2 `extensions`**: `PaymentExtensions` previously rejected any extension key
   other than `payment-identifier`. It now allows extra extension keys while still validating
   `payment-identifier` (and requiring it for `kaspa-exact-v2` settlement).
3. **Optional standard fields on `ExactV2Extra`**: Added optional `paymentOutputIndex`,
   `assetKind: "native"`, and `assetDecimals: 8` (omitted from KasGate's emitted 402s when unset,
   accepted when echoed or supplied by clients).
4. **`X-PAYMENT` header compatibility**: `proxy.py` now accepts `X-PAYMENT` as an alias for
   `PAYMENT-SIGNATURE`, rejects combining both with `400 invalid_payment_header`, strips
   `X-PAYMENT` from upstream requests in `security.py`, and exposes it in `public_cors.py`.
5. **Pinned `@kaspa-x402/client@1.0.3` harness**: Upgraded the Node interop harness from `1.0.1` to
   `1.0.3` and added both offline/CI mode and opt-in live Testnet-10 mode.

## Important Client & Gateway Rules

### 1. `allowMainnet: true` (Mainnet Opt-In)

`DirectModeClient` in `@kaspa-x402/client@1.0.3` defaults `allowMainnet` to `false`. If
`fundingProvider.networkId === "kaspa:mainnet"` or `supportedNetworks` includes
`"kaspa:mainnet"`, construction throws `invalid_kaspa_x402_network`
(`DirectModeClient requires allowMainnet for kaspa:mainnet`).

Clients paying a Mainnet KasGate endpoint **must** explicitly pass `allowMainnet: true` when
instantiating `DirectModeClient` (or `paidFetch`).

### 2. No-Redirects Rule

`@kaspa-x402/client@1.0.3` `paidFetch()` enforces strict no-redirect handling:
- Every request sets `redirect: "error"` and `cache: "no-store"`.
- After fetching, it asserts `!response.redirected` and that the effective URL equals the requested
  canonical URL.
- In Node, `paidFetch()` requires canonical HTTPS origins in `FundingPolicy.allowedOrigins` and a
  dial-time bounded transport (`createNodeBoundedFetch` from `@kaspa-x402/client/node`).

On the gateway side:
- `/p/{slug}` and `/p/{slug}/{path:path}` never issue 3xx redirects (including trailing-slash
  paths) on unpaid or payment-bearing requests.
- Upstream proxying uses `follow_redirects=False` so an upstream 3xx is never silently followed
  after payment settlement.
- Deployment reverse proxies / CDNs in front of KasGate must not redirect payment-bearing requests
  (e.g. HTTP -> HTTPS or apex -> www); buyers must call the canonical HTTPS URL directly.

### 3. `batch-settlement` Not Supported Yet

`@kaspa-x402/client@1.0.3` supports `scheme: "batch-settlement"` (`extra.binding: "kaspa-escrow-v3"`,
`template: "kaspa-x402-escrow-v5"`), which requires escrow covenant lineage discovery,
`authorizeBatchPayment`, and `FundingPolicy.batchPayment`.

KasGate does **not** support `batch-settlement` yet, nor does it support `exact` profiles
`additive` or `hash-chain-additive` (`kaspa-hash-chain-exact-v1`). Only `scheme: "exact"` with
`binding: "kaspa-exact-v2"` and `profile: "standard-native"` is supported.

### 4. No Standalone Wallet in `@kaspa-x402/client@1.0.3`

`@kaspa-x402/adapters` is not published on npm. Callers using `@kaspa-x402/client@1.0.3` must
supply their own `ExactFundingProvider` and `AddressCodec` implementations (for example, wrapping
a Kaspa wallet/signer).

## Testnet-10 Interop Harness

Located in `apps/gateway/tests/interop/kaspa-x402/` and driven by
`apps/gateway/tests/test_interop_kaspa_x402.py`:

1. **Offline / CI mode** (`harness.mjs`):
   ```bash
   cd apps/gateway/tests/interop/kaspa-x402 && npm ci
   pytest tests/test_interop_kaspa_x402.py
   ```
   Runs `@kaspa-x402/client@1.0.3` against the FastAPI gateway test app with mocked chain
   verification. Skips automatically if `node` or `node_modules` is not installed.
2. **Live Testnet-10 mode** (`live-testnet10.mjs`, opt-in via env vars only):
   ```bash
   KASPA_X402_LIVE_URL=https://.../p/<slug> \
   KASPA_X402_TESTNET_PRIVATE_KEY=<64-hex-testnet-key> \
   pytest tests/test_interop_kaspa_x402.py -k live_testnet10
   ```
   Refuses any `kaspa:mainnet` challenge (`allowMainnet: false`), enforces `redirect: "error"`,
   and never logs or commits private keys.

## Audit of Public k402 / Kaspa x402 Compatibility Claims

An audit of repository docs and web copy (including claims written around 2026-12-23 and later)
found the following overstatements or inaccuracies:

1. **`README.md:30-34`** ("an unmodified `@kaspa-x402/client` (1.0.1) can pay a KasGate endpoint
   with no KasGate SDK"):
   - Still cites `1.0.1` instead of `1.0.3`.
   - Omits that Mainnet requires `allowMainnet: true`.
   - Omits `paidFetch()`'s strict origin/transport/no-redirect requirements (`FundingPolicy.allowedOrigins`,
     canonical HTTPS origin, `redirect: "error"`, dial-time bounded transport in Node).
   - Omits that `@kaspa-x402/client` ships no standalone wallet (`@kaspa-x402/adapters` is not
     published on npm; callers must still implement `ExactFundingProvider` and `AddressCodec`).
   - Correctly notes that `batch-settlement`, `additive`, and `hash-chain-additive` are not
     supported.
2. **`README.md:22-28`** ("an unmodified k402 client (`k402.Client` with a `kaspa-utxo` payer such
   as `HotWallet`) can pay a KasGate endpoint with no KasGate SDK"):
   - Mostly accurate and already caveats that `HotWallet(..., network="testnet-10")` fails on
     `kaspa==2.1.0` and that `kaspa-session` / `kaspa-channel` are unsupported.
3. **`apps/web/app/docs/mpp/page.tsx:64`** and **`apps/web/lib/seo.ts:266`** (not edited in this PR):
   - Refer to "k402 challenge headers" / "k402 headers" on 402 responses. Inaccurate: k402 offers
     are returned in the 402 JSON body (`{"k402": "0.2", "accepts": [...]}`), not in response
     headers (only the buyer's paid retry uses the `X-K402-Payment` header).
4. **`apps/web/lib/docs-markdown.ts:245, 481`** and **`apps/web/app/docs/any-language/page.tsx:203-205`**
   (not edited in this PR):
   - Describe the `exact` scheme without noting that `batch-settlement`, `additive`, and
     `hash-chain-additive` are unsupported, or that `@kaspa-x402/client` requires
     `allowMainnet: true` on Mainnet.

## OpenAPI Follow-Up (Not Edited in This PR)

Per PR scope, neither copy of `kasgate-402.v1.yaml` was edited here. When updating the OpenAPI
spec in its dedicated PR:
- Document `X-PAYMENT` as an accepted alias for `PAYMENT-SIGNATURE` (mutually exclusive; sending
  both returns `400 invalid_payment_header`).
- Document optional `resource` on `ExactV2PaymentPayload`, additional keys allowed on
  `PaymentExtensions`, and optional `paymentOutputIndex`, `assetKind`, and `assetDecimals` on
  `ExactV2Extra`.

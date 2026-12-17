# Changelog

All notable changes to KasGate. Contract versions refer to [docs/CONTRACTS.md](docs/CONTRACTS.md).

## Unreleased

### Changed: channel close fee 1.0 % (100 bps), channels opened at 1.5 % keep closing at 1.5 %

- `channel.sil` (gateway, Python buyer SDK, research copy) closes at `max(ceil(settled * 1.0 %), 0.2 KAS)`, the GateKeeper
  rate. New source pin `239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338`; bytecode length, dispatch tags and
  `MAX_FEE_BASE` are unchanged. `GET /v1/channels/params` sends `X-KasGate-Channel-Close-Fee-Bps: 100`.
- The earlier covenant is kept as `channel_v1_150bps.sil` (pin `16b3e70a…b221`). The gateway recognises a recorded channel's
  covenant from its stored `script_public_key` (no migration) and applies 150 bps to those channels for voucher reserve,
  closability, close figures, statements and `ChannelRead.close_fee_bps`; new channels report 100.
- Python SDK: `CHANNEL_CLOSE_FEE_BPS` (100), `CHANNEL_LEGACY_CLOSE_FEE_BPS` (150), `close_fee_bps_of(params)`; buyer and
  merchant flows pick the covenant by `source_sha256` / the snapshot script. JS client: `CHANNEL_CLOSE_FEE_BPS`,
  `CHANNEL_LEGACY_CLOSE_FEE_BPS`, `closeFeeBpsForSource`, `renderChannelRedeem(args, { sourceSha256 })`; the channel params
  check accepts an ECDSA (`kaspa:qyp…`) or P2SH treasury address as well as Schnorr P2PK. Earlier SDK releases refuse the
  new `source_sha256` until upgraded.
- Mainnet Beta cutover runbook: 1.0 % channel close fee, the mainnet fee / treasury address (applied only at cutover), and
  the cutover step that shuts down TN10, retires the 1.5 % fee path and redirects the testnet hostnames to `https://kasgate.app`.

### Changed: fee schedule v2 and the dual-rate 402 handshake (gateway, testnet-10; CONTRACT v2.15)

- KasGate Pay: 0 % under 26.67 KAS, 0.75 % (75 bps, exact, no floor) from 26.67 KAS: below the 0.2 KAS minimum the fee is
  waived with no treasury output (Pay orders and stablecoin settlements); direct L1 from 26.67 KAS. The testnet-10 launch tier sets
  `PLATFORM_FEE_BPS=0`, which now means no fee and no treasury output (not the 0.2 KAS floor).
- GateKeeper / HTTP 402: 1.0 % (100 bps) for clients that send `X-KasGate-Fee-Version: 2` on the probe and the paid
  retry. Fee version 2 challenges carry `extra.feeVersion = 2` and `extra.feeBps = 100` and the response header
  `X-KasGate-Fee-Version: 2`. Without the header (or with `1`) the gateway keeps the exact legacy 150 bps shape; any
  other value is 400 `unsupported_fee_version`. Direct L1 from 20 KAS; smaller calls are cheaper through a vault.
- The 1.5 % v1 fallback retires 2 weeks after the new SDKs are published on testnet-10: target **2026-12-31**.
- **Mainnet Beta is fee version 2 only (1.0 %, no 1.5 % fallback)**: on `kaspa:mainnet` the gateway always issues fee
  version 2 and refuses a challenge without it.
- KasRelay: 1.5 % placeholder in the published schedule only (not billed).
- Minimum fee output 0.2 KAS above 0 bps; minimum vault close 0.41 KAS (`closable`, `min_closable_settled_sompi` and the
  `channel_price_sompi` floor). L1 network fees pass through at cost; the stablecoin swap spread is its own line
  (`line_items` on quotes and settlements).
- New `GET /v1/fees`. Migration `0026_stablecoin_fee_launch_tier` allows a zero protocol fee on stablecoin settlements.

### Changed: buyer SDK signs channel registration and checks the registration answer (Python, testnet-10)

- `ChannelBuyer.open` and `register` send `buyer_sig` (BIP-340 over the `KasGate-Channel-Open-v1` digest of the open
  message: domain, network, slug, funding outpoint, buyer key, capacity and `merchant_pubkey` as sent, empty when absent)
  and `expected_price_sompi` (the price from `GET /v1/channels/params`) in `POST /v1/channels`. A `201` must answer
  `{channel_id, slug, price_sompi}` and a `409 channel_exists` must carry the recorded `slug` and `price_sompi`; both
  have to equal the requested slug and the params price, otherwise the SDK raises `ChannelProtocolError` before signing
  any voucher and keeps the funded channel for a refund. Shared vectors: `packages/buyer-sdk/tests/vectors/channel_open_v1.json`.
  The open request also carries the `merchant_pubkey` of the channel params the channel was funded with (a per-channel key on a
  Private 402 endpoint, where the gateway requires it; the static key otherwise), signed as the last line of the message; `register`
  recovery sends the stored one. A malformed params key fails closed before funding. Lands together with the gateway change that
  requires `buyer_sig`; the JS client is not updated yet, so it cannot open channels on a gateway that requires the signature.

### Added: GateKeeper smart router and MCP tools (GateKeeper PR 4, testnet-10)

- `apps/gatekeeper/gatekeeper/router.py`: `SmartRouter` picks the best healthy, cheapest testnet-10 paid 402 endpoint
  or KasRelay node (ranked by cheapest affordable amount, latency, payment-channel availability) and pays by
  sub-cent channel voucher, falling back to prepaid and then on-chain. The per-call cap and a circuit breaker are
  checked before every payment, and every attempt reserves against an injected `SpendGuardProtocol` (the same
  synchronous `reserve` / `commit` / `release` signature as `gatekeeper.spend_guard.SpendGuard`): released when
  nothing was sent, committed on delivery and whenever a payment may have been sent. Returns a strict Pydantic v2
  `RouteResult` (`provider_url`, `payment_mode`, `amount_sompi`, `latency_ms`, `response_sha256`, `data`).
- MCP server: `gatekeeper_network_status`, `gatekeeper_fee_estimate`, `gatekeeper_address_summary`,
  `gatekeeper_tx_summary`, `gatekeeper_health` and `gatekeeper_route`, calling `GATEKEEPER_BASE_URL`. Addresses must
  be checksummed `kaspatest:` addresses and transaction ids 64 lowercase hex characters before anything is sent.
  The tools call the `/v1/gatekeeper/...` paths, and `gatekeeper_route` forwards an optional `purpose`
  (default `gatekeeper_route`, 1..200 characters, not blank) so its payload matches `RouteRequest` field for field.

### Fixed: RPC-channel red-team findings (gateway, testnet-10)

- `POST /v1/channels` requires `buyer_sig`, the buyer's BIP-340 signature over the `kasgate-channel-open-v1` message
  (domain, network, slug, funding outpoint, buyer key, capacity, `merchant_pubkey` as sent or an empty line), checked
  before any derived key is resolved, any chain lookup or any write; missing or invalid is 422
  `channel_open_signature_invalid`. Only the buyer can now bind its funded channel to a slug (finding 1). Verified against
  the shared vectors of the Python SDK change (#83), which lands together with this one.
- The 201 answers `{channel_id, slug, price_sompi}`; an optional strict `expected_price_sompi` that differs from the
  snapshot price is 422 `price_mismatch` before recording; `409 channel_exists` carries the recorded `slug` and
  `price_sompi` (finding 2), only when the caller's signed `buyer_pubkey` is the recorded channel's (otherwise the plain
  409 body, so the recorded slug and price are not disclosed to other keys).
- `channel_price_sompi` must be at least 40,000,000 sompi (0.4 KAS, the closable threshold) and a strict integer on
  endpoint create and update; 422 otherwise (ruling 3, finding 4). Existing rows are untouched.
- Vouchers on a channel whose funding output is already spent on chain are 402 `channel_not_open` before the watcher's
  next pass (one node UTXO read per voucher, concurrent with the DAA read; 503 when the node is down) (finding 5).
- A 402 rejection on an existing channel quotes the channel's snapshot price (finding 6).
- 05's red-team file `apps/gateway/tests/test_redteam_rpc_channels.py` is included with its strict xfails turned into
  passing tests. The JS client does not sign channel opens yet, so it cannot open channels against this gateway.

### Fixed: a Cloudflare challenge or block page after payment is a failed delivery (testnet-10)

- An upstream response with Cloudflare's `cf-mitigated: challenge` header (name case-insensitive, value trimmed) is
  no longer relayed as the seller's answer. It is handled exactly like an unreachable upstream (`connect_error`, no
  status): 502 `upstream_error` with `PAYMENT-RESPONSE`, redeliverable inside the window and, on-chain, the
  existing failed-delivery credit once attempts are exhausted (wherever that path credits today: k402 stays
  uncredited); the debit refunded (prepaid), the trial call given back (trials), the voucher kept accepted (channels).
  Plaintext and encrypted (Private 402) calls alike; the challenge page is never relayed. In the live test the buyer
  paid, got the raw 403 and the settlement was recorded as delivered.
- Cloudflare's own edge **block page** (a WAF, IP or country block, error 1020) has no `cf-mitigated` header, so it is
  recognised only when all of these hold: status 403, `Server: cloudflare`, an HTML content type, a body of at most
  64 KiB, and at least 3 distinct markers of the page the edge itself renders (`id="cf-wrapper"`,
  `id="cf-error-details"`, the "Attention Required! | Cloudflare" title, "Sorry, you have been blocked", a
  `cf-error-code` element, `/cdn-cgi/styles/cf.errors.css`, "Cloudflare Ray ID:"), at least one of them a structural
  id. It is then handled exactly like a challenge (`connect_error`; the warning log carries the status, `cf-ray` and
  size, never the body).
- Nothing else is intercepted: a seller's own 403 (JSON or HTML, even served through Cloudflare, even one that mentions
  Cloudflare or reads "Just a moment...") is still relayed and recorded as delivered. No migration, no new error code.

### Added: Private 402 demo seller example (testnet-10)

- `examples/private402-demo-seller`: a small echo API (`/echo`, `/healthz`) behind the Python `Private402Seller`
  helper, with a compose file that runs it in the gateway image on loopback only and reads the seller key from a
  bind-mounted file. Includes `gen_keys.py` (prints only public values), local tests, a loopback smoke script and a
  read-only SSRF guard check. Not deployed; deployment and endpoint listing happen later and separately.

### Changed: JS buyer SDK signs channel registration and checks the registration answer (testnet-10)

- `packages/js-client` `ChannelBuyer.open` and `recover` register with a signed `POST /v1/channels`: a required
  `buyer_sig` (BIP-340 over the `KasGate-Channel-Open-v1` tagged digest of the 8-line open message: domain, network,
  slug, funding outpoint, buyer key, capacity and `merchant_pubkey`), `expected_price_sompi` (the params price) and the
  `merchant_pubkey` of the params snapshot stored with the channel record (the per-channel key on a Private 402
  endpoint, the static key otherwise; always sent and signed as the last line, so recovery sends the key the channel was
  funded with). A `201` must answer `{channel_id, slug, price_sompi}` and a `409 channel_exists` must carry the
  recorded `slug` and `price_sompi`; both must equal the requested slug and the params price, otherwise the SDK throws
  `ChannelProtocolError` and keeps the funded channel recorded locally (status `funded`) so it can be refunded. The slug
  is validated against the gateway's slug rule before anything is funded.
- New `ChannelSigner.signChannelOpenDigest(digest)` (BIP-340 over the 32-byte digest with the buyer key; `createKeySigner`
  implements it). A custom `ChannelSigner` (browser wallet) must add it: `ChannelBuyer` refuses a signer without it. New
  exports: `channelOpenMessage`, `channelOpenDigest`, `signChannelOpenIn`, `parseChannelOpenAnswer`,
  `parseRecordedChannelEcho`. Same format and vectors as the Python SDK
  (`packages/js-client/tests/vectors/channel_open_v1.json`, a copy of `packages/buyer-sdk/tests/vectors/channel_open_v1.json`).
  Lands together with the Python SDK change and the gateway change that requires `buyer_sig`.

### Changed: Private 402 wording on the web (testnet-10)

- The Private 402 guide, the dashboard endpoint form and the `private_unsupported` message no longer say Private 402 is limited to prepaid-only endpoints. Private 402 can be turned on for any fixed-price KAS endpoint, prepaid only or accepting on-chain payments; USD-priced and metered endpoints are still refused. The guide now shows the on-chain paid private call for Python and JavaScript, next to the Python prepaid example.

### Added: HD private addresses (Phase 4A PR 3, testnet-10)

- Per-session seller receive addresses for private endpoints that are not `prepaid_only`: every gateway 402 and
  `GET /v1/quote/{slug}` atomically allocates `private_hd_next_index` and pays `m/0/i` of the seller's account
  xpub (kaspa 2.1.0); the nonce, k402 and exact-v2 records bind the derived address and settlement refuses any other
  `payTo`; output 1 stays the treasury and the 1.5% fee is unchanged. 503 `private_addresses_exhausted` past `2^31-1`.
- `X-KasGate-Private-Index` (decimal, exactly one copy) forwarded upstream on paid on-chain calls, redeliveries and
  channel-paid calls to private endpoints.
- Per-channel merchant keys: `GET /v1/channels/params` allocates an index and returns the derived x-only key;
  `POST /v1/channels` takes an optional `merchant_pubkey` (required on private endpoints) and stores
  `channels.private_hd_index`, which is never exposed to buyers.
- Migration `0019_private_hd_addresses`: `settlements.private_hd_index` and a unique partial index on
  `channels(slug, private_hd_index)`.
- Removed the PR 2 fail-closed rules (`private_unsupported` for non-`prepaid_only` and 503
  `private_addresses_unavailable`).
- Review fixes (comment 7589511665): index allocation runs and commits on the request session's own connection, with
  PostgreSQL `lock_timeout` and `statement_timeout` of 5 s, and database or timeout errors give 503
  `service_unavailable` with `Retry-After: 5`. Channels stay off on every private endpoint, as on main, until both
  SDKs send `merchant_pubkey`. An unbound k402 payment to the static merchant address, from a challenge minted before
  Private 402 was enabled, is honoured and settled without an index; unbound v1 and exact offers are still refused.
  On private endpoints the exact-v2 offer is consumed on settlement. A duplicate xpub on any endpoint, including
  deleted ones and the kpub or ktub form of the same key, is rejected with 422 `private_hd_xpub_invalid`, and
  changing the xpub restarts `private_hd_next_index` at 0. The envelope extension schemas are strict.
- `PAYMENT-REQUIRED` carries `extensions.kasgate.private402`; only gateway-generated 402s are decorated, a seller's
  own 402 is relayed unchanged (05's LOW).
- CONTRACTS: L-A seller index recovery wording and PR 3 implementation notes.

### Added: KasRelay relay Private 402 (Phase 4A PR 6, testnet-10)

- `examples/kaspa-node-provider/relay` gets a Private 402 hook (`app/private_hook.py`, `app/private402.py`): with
  `RELAY_PRIVATE402_KEY_FILE` set, a request with exactly one `X-KasGate-Encrypted: 1` is opened with the relay's
  X25519 key after the existing auth, path, method and rate-limit gate, the kaspad routes see the plaintext request, and
  the buffered response is sealed back (HPKE Auth-style response key bound to method, gateway request target, kid,
  outer status and request-envelope SHA-256), as the SDK seller helpers do.
- Seller rulings (19:48 and 20:06): missing `X-KasGate-Request-Target`, an unparseable envelope, a bad or low-order
  `epk`, or a kid that is not the relay's get a plaintext 400; unknown envelope fields, AEAD failure, a bad `h` or a
  body on a GET get an encrypted 400 `private_envelope_invalid`; a route exception is an encrypted 500
  `internal_error`; a route 402 is an encrypted 200 with `upstream-status` 402 and its body; 1xx/204/205/304 become
  an encrypted 200 with an empty `b` and `upstream-status`; other response headers (including `Location`) are dropped.
  Without a key, encrypted requests get plaintext 400 `private_not_enabled`.
  Plaintext 400 codes follow the 20:03 ruling: `bad_request` (a method that is not an HTTP token),
  `private_method_unsupported` (HEAD, OPTIONS, TRACE, CONNECT or a method that is not letters only) and
  `private_request_target_missing`. An oversize request envelope gets a plaintext 413 `body_too_large`.
- Key file: 64 hex or 32 raw bytes, refused when group/other-accessible; `python -m app.private402 generate|show`
  prints only `private_pubkey` and `kid`. Mainnet refuses a key file. Compose mounts a `relay-keys` volume; setup.sh
  keeps `RELAY_PRIVATE402_KEY_FILE` on testnet-10. Logs never carry bodies, envelopes, plaintext or keys.
- Tests: round trips through the relay to the fake node, every error case, handler 402, bodyless statuses, redirects,
  log scrubbing, key handling and the SDK's committed `private402_v1.json` vectors. Plaintext behaviour is unchanged.

### Added: web Private 402 toggle, badge and docs (Phase 4A PR 7, testnet-10)

- Dashboard endpoint form (create and edit): "Private 402 (testnet)" toggle plus X25519 public key and watch-only xpub
  inputs (public values only; seed phrases and extended private keys are refused in the form and by the web API routes).
  The web API routes forward `private_402_enabled`, `private_pubkey` and `private_hd_xpub`.
- Gateway 422 codes `private_testnet_only`, `private_unsupported`, `private_keys_required` and `private_hd_xpub_invalid`
  are shown as plain messages in the endpoint form.
- "Private 402" badge on directory cards (when `private402` is published) and on dashboard endpoint cards.
- New guides `/docs/private-402` and `/docs/zk-receipts`, linked from the `/docs` hub. Home page feature cards mention
  both; the directory intro links to the Private 402 guide.
- Review fixes: the Python buyer example deposits prepaid credit and then calls `prepaid_request`; the JS example is labelled as showing the
  call shape, since paid private calls in JS need on-chain private endpoints. The guide says the path, query string and method are visible on the wire, and
  that free trial calls are encrypted in the Python SDK while the JS SDK refuses them in privateMode. Seller steps name the key helpers and seller helpers,
  and the testnet-only section says payments use free testnet KAS. The two new home cards link to their guides. Unit tests cover the Private 402 helpers and
  the private fields of the web API payload builders.

### Added: Private 402 gateway (Phase 4A PR 2, testnet-10)

- Migration `0018_private_402`: `endpoints.private_402_enabled`, `private_pubkey`, `private_hd_xpub`,
  `private_hd_next_index` and `channels.private_hd_index`, with check constraints and no new index.
- Merchant API accepts the Private 402 fields; enable rules on the merged row (422 `private_testnet_only`,
  `private_unsupported`, `private_keys_required`, `private_hd_xpub_invalid` with full kpub/ktub account-level checks).
- `private402 = {v, pubkey, kid}` in `/v1/directory`, `/v1/catalog`, `/.well-known/x402` and the top-level
  `extensions.kasgate` of 402 bodies (cache keys bumped to v4); omitted when disabled.
- `/p/{slug}`: enabled check (400 `private_not_enabled`), HEAD/OPTIONS check (400 `private_method_unsupported`) and
  envelope shape check (400 `private_envelope_invalid`) before any 402 or payment; blind forwarding with exactly one
  gateway `X-KasGate-Request-Target` and `X-KasGate-Encrypted: 1`; every client copy of `X-KasGate-Request-Target`,
  `X-KasGate-Private-Index` and `X-KasGate-Encrypted` stripped case-insensitively.
- Encrypted requests: caller IP hashed (`HMAC-SHA256`, daily rotating process secret) for rate limits and cleared from
  the ASGI scope before logging; no body logging.
- Fail closed until PR 3: Private 402 only on `prepaid_only` endpoints; a private non-`prepaid_only` row gets 503
  `private_addresses_unavailable` and private endpoints take no channels. HD derivation, per-session `payTo` and
  per-channel merchant keys are PR 3.
- CONTRACTS: 05's L-B to L-E wording (check order before 402/payment, one seller-visible request target and the plaintext
  `private_envelope_invalid` when the response key cannot be derived, `upstream-status` validity, `PrivateResponseInvalid`
  for 502 `upstream_response_too_large`, response-key wording, `kid` check is integrity only) and PR 2 implementation notes.
- Review fixes: `upstream-status` is a 3-digit string 100..599 (seller emits it for 1xx/204/205/304; a handler 402 on an opened private request is returned as an encrypted 200 with upstream-status 402); `private402` is also mirrored in the `GET /v1/quote/{slug}` and `/v1/prepaid/challenge` 402 bodies of prepaid_only private endpoints; low-order X25519 `private_pubkey` values are refused on save; seller/SDK rulings and worker/faucet notes in CONTRACTS.

### Added: Python buyer SDK Private 402 (Phase 4A PR 4)

- `packages/buyer-sdk` implements the kasgate-private-402-v1 buyer side: `private_mode` on `KasGateClient` (client
  default or per call) for `request`, `prepaid_request` and `trial_request`. Bodies are sealed with X25519,
  HKDF-SHA256 and ChaCha20-Poly1305 (request KDF, HPKE Auth-style response KDF, all-zero DH rejected, request/response
  AAD with the buyer's normalized target, status and request-envelope SHA-256), with a fresh envelope per send and an
  empty-`b` envelope for no-body calls. The published `private402` key is read from the catalog and directory before
  anything is sent; pubkey/kid checks, copy mismatches (catalog, directory, `PAYMENT-REQUIRED`, 402 body) and optional
  `private_pins`/`private_pin` fail closed (`PrivateKeyMismatch`). No key: `PrivateModeUnavailable`, nothing sent. A
  non-402 response to an encrypted request that is not a valid encrypted response raises `PrivateResponseInvalid` with
  the HTTP status and gateway error code, never returning the body.
- Receipts for private calls are verified over the envelope bytes as received: `verify_receipt` accepts the response
  (new `receipt_body_of`), and `private_call_of(response)` keeps both envelopes. Existing receipts are byte-compatible.
- New `Private402Seller` (`private402Seller`) ASGI middleware and `SellerKey` (key file read locally, 0600 enforced):
  strict `X-KasGate-Encrypted: 1`, AAD target only from `X-KasGate-Request-Target` (plaintext 400
  `private_request_target_missing`), encrypted 400 `private_envelope_invalid` for unknown fields, AEAD failure or bad
  `h`, 204/304 as 200 with `upstream-status`, buffered responses, no body logging.
- Cross-implementation vectors at `packages/buyer-sdk/tests/vectors/private402_v1.json`, generated from the CONTRACTS
  rules with raw primitives (throwaway keys) for the JS SDK (PR 5). New dependency: `cryptography>=42`. Testnet-10 only.
- Review fixes: `Private402Seller` catches everything at its boundary (non-token method or CR/LF target: plaintext 400;
  invalid app status: encrypted 500 `internal_error`), returns a handler 402 as plaintext unchanged (superseded below), maps 205 and 1xx like
  204/304 (`upstream-status`), answers a kid mismatch with a plaintext 400, and rejects a 32-byte all-hex key file as a
  truncated hex key. Private mode refuses `follow_redirects=True` (`ConfigurationError`). README documents
  `allow_group_readable=True` and that `ChannelBuyer` calls are plaintext in 4A. Vectors unchanged.
- Review ruling: in `Private402Seller`, a method that is not an RFC 9110 token gets a plaintext 400 `bad_request`;
  a token method the envelope cannot carry (M-SEARCH, GET1, HEAD, OPTIONS) keeps `private_method_unsupported`.
- Review ruling: the seller also refuses TRACE and CONNECT on an encrypted request with a plaintext 400 `private_method_unsupported`
  (seller-only `SELLER_UNSUPPORTED_METHODS`; the buyer client's HEAD/OPTIONS refusal is unchanged). Matches the JS seller. Vectors unchanged.
- Review ruling (handler 402): `Private402Seller` no longer relays a handler 402 as plaintext (this replaces the earlier "plaintext
  unchanged" rule, because a handler body that said `payment_expired` could make the buyer re-challenge and pay twice). On an
  opened request it answers HTTP 200 with an encrypted envelope that keeps the handler body and content-type and sets
  `h["upstream-status"] = "402"`; other handler headers are dropped. Gateway 402s (before the request is opened) stay plaintext.
  Defense in depth in `KasGateClient`: after a paid send, a 402 that carries `PAYMENT-RESPONSE` means the payment settled and
  raises `PaymentRejectedError` (inputs quarantined) instead of re-challenging; a gateway `payment_expired` without a receipt keeps
  its single re-challenge. The guard is shared with non-private calls. Vectors unchanged.
- Review fixes (full checklist): a 402 that carries `X-KasGate-Receipt` after a paid send now counts as settled like
  `PAYMENT-RESPONSE` (no re-challenge, `PaymentRejectedError`). `PaymentRejectedError.settled` and `PaymentReceiptError.settled`
  (new `carries_settlement_receipt(response)`) tell a caller that reserves budget to commit, not release, a reservation
  when a paid send ended in an error that carries `PAYMENT-RESPONSE`, `X-KasGate-Receipt` or `X-KasGate-Prepaid-Receipt`.
  In private mode, `prepaid_request` raises `PaymentRejectedError` for a 402 that carries `X-KasGate-Prepaid-Receipt` instead
  of returning it as data (outside private mode the answer is unchanged). The buyer enforces the `upstream-status` rule:
  valid only on outer HTTP 200 as a 3-digit string from 100 to 599, a body only with "402", otherwise
  `PrivateResponseInvalid`; `Private402Seller` only emits those combinations. Vectors unchanged.
- Review fixes (budget): `PrivateResponseInvalid` and `ResponseHashMismatchError` now carry a keyword-only `settled` flag
  (default False), set from `PAYMENT-RESPONSE`, `X-KasGate-Receipt` or `X-KasGate-Prepaid-Receipt` on the paid response; the
  response itself is not attached. The MCP server's `call_with_budget` and `prepaid_deposit` now **commit** the reservation
  when the SDK error is settled (a settled 402, a receipt error, a response-hash mismatch, an invalid private response)
  instead of releasing it, and the tool error says the payment settled; errors without a receipt still release.
  New tests: MCP settled 402 (`PAYMENT-RESPONSE` and `X-KasGate-Receipt`), receipt error, hash mismatch, private-invalid flag, unsettled release; a private prepaid handler 402 end to end.
- Review fixes (budget rule, tri-state `settled`): a reservation is committed whenever the payment may have been spent,
  because undercounting the spend cap is the unsafe direction. `settled` is now True (a settlement receipt header is
  present), None (maybe: the SDK quarantined the signed tx without a receipt) or False (nothing was broadcast or debited,
  e.g. `payment_expired`, `insufficient_balance`). `ReceiptInvalid` and `ReceiptMissing` raised by `verify_receipt` on a paid
  call carry `settled` (True, or None without a receipt header). `PaymentStatusUnknownError.settled` is None. `PaymentRejectedError`
  and `PaymentReceiptError` are None for 409 `payment_replayed`, a 503 without a receipt, `tx_rejected`, a 2xx without
  `PAYMENT-RESPONSE`, an undecodable or mismatching deposit/payment receipt, and a deposit 5xx or 409 (prepaid calls: 409,
  503, a 2xx without a debit receipt). A cancellation or an httpx error that is not wrapped into `PaymentStatusUnknownError`,
  raised after a payment was signed and sent (including during the receipt lookup), is marked `payment_in_flight`. The new
  `settlement_of(exc)` returns the tri-state for any exception. The MCP server's `call_with_budget` and `prepaid_deposit`
  commit on True and on None, catch `BaseException` (the cancellation is re-raised unchanged after the reservation is settled,
  shielded from a second cancellation) and keep a post-signature `httpx.HTTPError` a committing error. A reservation is still
  released when nothing was signed or broadcast. New tests: buyer-sdk `test_settled_flag.py` and MCP `test_budget_commit.py`.
- Review fixes (post-payment steps): `KasGateClient.request` marks a cancellation or error raised after a paid send (the
  credit observation / `confirm_credit`) as in flight, and the MCP `call_with_budget` does the same for its own
  `confirm_credit` and response description (errors there become a committing tool error; cancellations are re-raised).
  A signed send answered by a status other than 2xx, 402, 409 or 503 without any receipt header (the tx is quarantined) is
  flagged: new `payment_in_flight_of(response)` (extension `kasgate_payment_in_flight`), reported as `payment_in_flight: true`
  by the paid MCP tools, and `call_with_budget` commits on it instead of releasing. An on-chain 402 after a paid send is
  settled when it carries `X-KasGate-Prepaid-Receipt` too (`carries_settlement_receipt`): no re-challenge, no second payment.

### Added: JS client Private 402 (Phase 4A PR 5)

- `packages/js-client` implements kasgate-private-402-v1 from [docs/CONTRACTS.md](docs/CONTRACTS.md), testnet-10
  only: the `{v, kid, epk, n, ct}` envelope (base64url without padding, strict decode), X25519 + HKDF-SHA256 +
  ChaCha20-Poly1305 (`@noble/ciphers` added), the request KDF and the HPKE Auth-style response KDF, all-zero
  rejection on every DH, request/response AAD (trailing bare `?` dropped, response bound to the status and the
  request envelope SHA-256), and the inner `{h, b}` rules.
- `KasGateClient` `privateMode` (client or per call): the seller key comes from `/v1/catalog/{slug}`,
  `/v1/directory` or a pinned pubkey, with no probe request; pubkey and kid checks, differing copies and optional pins
  (`private402Pin`, `privateKeyPins`) fail closed with `PrivateKeyMismatch`; no key and no pin is
  `PrivateModeUnavailable` with nothing sent. A fresh envelope per send, including bodyless GET/DELETE; private GETs use
  node:http(s) unless a custom fetch is given (outside Node without one: `PrivateModeUnavailable`). Private
  requests never follow redirects (a 3xx is `PrivateResponseInvalid`). Non-402 responses without `X-KasGate-Encrypted: 1` or failing
  decryption raise `PrivateResponseInvalid` (status and gateway code). Receipts are hashed over the envelope
  bytes (`receiptBodyBytes`); existing receipts and verifiers are unchanged. Trials are refused and `ChannelBuyer`
  calls stay plaintext in 4A.
- `private402Seller` seller helper (key from a local file, fetch-style, `node()` and `raw()` entries) with
  plaintext 400 `private_request_target_missing`, encrypted 400 `private_envelope_invalid`, upstream 1xx/204/205/304 as 200 with
  `upstream-status` (3-digit, 100-599, checked on parse and emit; valid only on outer HTTP 200, with an empty b unless "402", enforced by the buyer as PrivateResponseInvalid), a handler 402 on an opened request returned as an encrypted 200 with upstream-status 402 (only the gateway challenge is plaintext),
  buffered responses and no body logging. It never throws or crashes the process: a bad method, URL or Host is a
  plaintext 400, a handler failure an encrypted 500 `internal_error` once the request was opened, and oversized
  bodies a 413 in every entry. Key files that are 32 hex characters (truncated hex) are rejected, and group- or
  world-readable key files draw a warning that never includes the key. Test vectors come from an independent Python
  implementation (`scripts/gen-private402-vectors.py`). No gateway, payment-path or Python SDK change.

### Added: Private 402 contract (Phase 4A PR 1, CONTRACTS only)

- New section "CONTRACT kasgate-private-402-v1" in [docs/CONTRACTS.md](docs/CONTRACTS.md): envelope format and AAD,
  `X-KasGate-Encrypted: 1`, metadata publication, blind routing and the envelope shape check, receipts hashed over
  ciphertext, no-body and no-caller-IP logging, and HD-derived per-session/per-channel seller addresses
  (Private 402 endpoints only in 4A), plus 01's envelope and HD-xpub rulings of 10 Dec 17:45 ICT
  (400 `private_envelope_invalid`, seller response headers, SDK `PrivateResponseInvalid` fail-closed, xpub validation, 503
  `private_addresses_exhausted`, public HD test vector) and 01's rulings on the seven PR 1 open points (422
  `private_testnet_only`, `prepaid_only` fixed-KAS allowed, buffered responses only, raw-byte `kid` and HKDF salt, AAD
  encodings, enabled check first, `private402` omitted when disabled), and 01's rulings on 05's review (HPKE
  Auth-style response KDF, `X-KasGate-Request-Target`, all-zero DH rejection, `private402` placement in the 402,
  inner `h`/`b` rules, `private_hd_xpub_invalid`, HMAC-SHA256 rate-limit key, no trailing LF in the AAD), and 01's follow-up rulings (`private402` placement for `prepaid_only`, buyer target
  normalization, 400 `private_request_target_missing`, no derived addresses for `prepaid_only` private endpoints, scope of
  `private_hd_xpub_invalid`), and 01's rulings on 05's re-QA (4A threat model and buyer key checks, seller-side replay
  non-goal, 400 `private_method_unsupported` for HEAD/OPTIONS, 1xx/204/205/304 via `"upstream-status"`, index allocation for
  failed debits and `GET /v1/quote/{slug}`, `X-KasGate-Private-Index`), and 01's follow-up rulings (buyer never
  resends envelope bytes, no-body list GET/DELETE, enabled check before the HEAD/OPTIONS method check, seller records
  and checks every received index on chain instead of a fixed gap-limit scan). Testnet-10 only. No code and no migration; migration 0018 is PR 2.

### Added: ZK receipts testnet trial (Phase 4A PR 8, research only)

- New `research/zk-receipts/`: a gnark Groth16 (BN254) circuit (591,176 constraints) proving that a public root commits
  to N kasgate-receipt-v1 digests (1 <= N <= 8; digest = SHA-256 of the JCS signed bytes), a trial-only single-party
  setup (VK committed, proving key pinned by hash), vectors from the committed fixture receipts, an offline verifier
  test, and an offline builder/dry-run for the TN10 `OpZkPrecompile` tag 0x20 verification transaction (not broadcast).
  Receipt signatures are still verified off-chain. No gateway, SDK, receipt or payment-path change.

### Added: JS channel buyer p2b and review fixes

- `packages/js-client` `ChannelBuyer` opens a kasgate-channels-v1 funding transaction (params pins, local redeem,
  covenant genesis, write-ahead store, register, recover). The injected signer's output is checked against the built
  transaction before any store write or broadcast (`ChannelSignerError`). `abandon(covenantId)` unblocks `open` when the
  covenant output is absent and a funding input was spent elsewhere. `recover` treats already-in-mempool or already-accepted
  submit errors as success and waits for the covenant UTXO when the node reports a different transaction id. An in-process
  store lock serializes buyers that share a store object (one process per file-backed store). Feerate parsing matches the
  Python `int()` truncate; a non-finite estimate is `RpcError`.
- The Python `ChannelBuyer` register path treats `409 channel_exists` as idempotent success after the funding outpoint
  has been verified, matching the JS client. JS `recover` may rebroadcast the exact stored signed funding transaction
  when the UTXO is not yet visible; Python `register` does not. `docs/CONTRACTS.md` now defines the
  `{error: "channel_exists", message}` body and that recover may rebroadcast the stored transaction only.

### Added: channel_price_sompi params and verifier tests (KasRelay P3 c3)

- New `apps/gateway/tests/test_channel_price_c3.py` (tests only). Pins `close_fee` at the 1,333,333,333 /
  1,333,333,334 crossover and at 2^63-1; min capacity 5 KAS (inclusive); closable at settled >= 0.4 KAS with
  merchant output >= 0.2 KAS, while `check_voucher` still accepts vouchers below that threshold; the
  `channel_price_sompi` bounds on `EndpointCreate`/`EndpointUpdate` (1 .. price_sompi) and params returning the
  effective increment; `check_voucher` enforcing the snapshotted channel increment and sequence + 1; and the
  testnet-10/mainnet guards plus the pinned `channel.sil` sha256. No production code changed.

### Added: JS channel.sil template and kaspa-wasm 2.1.0 genesis-covenant parity

- `packages/js-client` can render the locked `channel.sil` redeem script in TypeScript
  (`src/channel-script.ts`, generated from `scripts/channel-template.json`) without a SilverScript
  compiler, byte-identical to the gateway. P2SH script public keys and `kaspatest:` addresses match
  `covenant.p2sh_address`. `keys.ts` gains `addressFromPayload` (address version is an argument; P2SH
  is version 8). `addressFromPayload` accepts only the known versions with matching payload lengths:
  0 Schnorr pubkey / 32 bytes, 1 ECDSA / 33 bytes, and 8 P2SH / 32 bytes. The renderer and address
  helpers refuse anything but testnet-10 (`network` 0x02, `kaspatest:`); mainnet throws. **Behaviour
  change:** `p2pkAddress` and `decodeP2pkAddress` now also reject a non-`kaspatest` prefix (including
  mainnet `kaspa:`), which they previously accepted when the prefix was well-formed. The JS caller
  must still apply the gateway-pinned treasury, timeout (864000) and `max_miner_fee` (2_000_000)
  from `ChannelParams`. CI regenerates `channel-script.ts` from the JSON and fails on drift
  (`git diff --exit-code`).
- Shared fixtures under `tests/fixtures/channel-script/` (300 gateway redeem/P2SH vectors and 200
  offline open-tx covenant id / finalized txid vectors) are checked by a js-client vitest and a
  gateway pytest, which also asserts `channel.sil` sha256
  `76c21489e2570db2bc0ade5c46e0f6d2e6d62ce0bc3789246b26a612c71a904a`.
- CI downloads the official rusty-kaspa `kaspa-wasm32-sdk-v2.1.0` Node build (sha256-pinned), loads it
  in a smoke test, and checks `covenantId`, `Transaction.populateGenesisCovenants` and `finalize`
  against the Python-derived open-tx vectors. No gateway channel logic, treasury, fee formula or
  mainnet guards changed.

### Added: optional channel_price_sompi (KasRelay P3 c1, CONTRACTS only)

- Optional per-endpoint `channel_price_sompi` is a lower voucher increment for channel payers and may be
  below 0.6 KAS on testnet (Kyle, 2026-12-04). When omitted, the increment is `price_sompi`. `price_sompi`
  stays >= 0.6 KAS. No channel-only mode and no new flag. Schema and payment path are c2 (migration 0017);
  0016 is reserved for statement indexes. Close fee, closable threshold (0.4 KAS), `CHANNELS_ENABLED`
  (testnet-10 only), and mainnet guards are unchanged. RPC channels stay off until 05's red-team PASS.
  See [docs/CONTRACTS.md](docs/CONTRACTS.md).

### Added: channel_price_sompi schema and payment path (KasRelay P3 c2)

- Migration `0017_channel_price_sompi` adds `endpoints.channel_price_sompi BIGINT NULL` with CHECK
  (`channel_price_sompi IS NULL OR channel_price_sompi >= 1`). `1 <= channel_price_sompi <= price_sompi`
  is enforced in the app; USD, metered, and `prepaid_only` writes are 422. `price_sompi` stays >= 0.6 KAS.
  At open, the effective increment is snapshotted into `channels.price_sompi`; later updates (including
  clear-to-null) affect only channels opened afterwards. Exposed on merchant CRUD, the 402
  `kasgate-channel-v1` entry and params, `GET /v1/quote/{slug}`, and catalog/directory (null when not
  channel-eligible). OpenAPI import ignores it. On-chain minimum, close fee, closable threshold, and
  `CHANNELS_ENABLED` (testnet-10 only) are unchanged.

### Added: channel-close payout figures (KasRelay P3 a3)

- `close_figures(settled)` and `check_close_outputs(...)` derive the covenant close split from the
  existing `close_fee` rule (`max(ceil(settled*15/1000), 20_000_000)`): output 0 (merchant) =
  `settled - fee`, output 1 (treasury) = the fee. The fee formula, treasury address, and mainnet
  guards are unchanged. A settled amount below the 0.4 KAS closable threshold, or a 1-sompi
  underpay of either output, is rejected.

### Fixed: buyer SDK paid-request timeout and unknown payment status (PRs #39, #42)

- The Python and JS buyer SDKs no longer apply the short default HTTP timeout (5s in httpx) to the
  signed `PAYMENT-SIGNATURE` request. The paid retry uses a dedicated read timeout defaulting to 210s
  (gateway max settlement 60s + upstream 120s + margin), configurable as `paid_read_timeout_seconds` /
  `paidReadTimeoutMs`. The 402 probe default and the MCP 60s timeout are unchanged.
- After the signed request has started to be sent, a timeout or network failure raises
  `PaymentStatusUnknownError` with the txid and a `GET /v1/receipts/{txid}` / idempotent-retry hint,
  instead of a raw transport error a caller might retry and double-pay. The wording is that the payment
  may have been sent. Errors before signing are unchanged.
- Python `prepaid_deposit` (signed `POST /v1/prepaid/deposits`) gets the same paid read timeout and
  unknown-status mapping; the unsigned quote stays on the short client default. js-client has no
  `prepaidDeposit` method.
- Mapped after the signed send: Python `httpx.TimeoutException`, `ConnectError`, `RemoteProtocolError`,
  `WriteError`, `ReadError`, and `CloseError`; JS abort/timeout and fetch `TypeError`.
- When `AbortSignal.any` is unavailable, the JS client combines the user abort signal with the paid
  budget via a listener-based controller, and removes that listener and clears the timeout on abort or
  completion so a reused user signal does not accumulate listeners.

### Added: Python SDK support for covenant payment channels (kasgate-channels-v1, testnet-10)

- `kasgate_client.ChannelBuyer` (`open`, `call` with auto-incremented, persisted, concurrency-safe vouchers, `refund` after
  the timeout) and `ChannelMerchant.close` plus the `kasgate-channel close` console script (merchant key only from
  `KASGATE_MERCHANT_KEY_FILE`). The pinned `channel.sil` ships with the package. Mainnet is refused.

### Added: Kaspa network and address data feeds

- Secret-gated `GET /internal/feeds/kaspa-network` returns `{network, block_count, daa_score, hashrate_hs,
  circulating_supply_kas, difficulty, fetched_at}` from the Kaspa node (public Resolver or `KASPA_RPC_URL`),
  falling back to the public REST API (`api-tn10.kaspa.org` on testnet-10), cached in Redis for 15s.
- Secret-gated `GET /internal/feeds/kaspa-address?address=` returns `{address, balance_kas, utxo_count, fetched_at}`
  the same way, with strict Kaspa address validation (prefix, bech32 charset, checksum), cached for 10s.
- Both routes require `X-KasGate-Feed-Secret` (404 without a valid `FEED_SECRET`), matching the KAS price feed,
  so they are sold only through the paid proxy. Both sources unavailable is 503.

### Fixed: no-store on paywalled responses

- Every `/p/*` response now sends `Cache-Control: no-store, private` and `Pragma: no-cache`, and strips upstream
  `Cache-Control`, `Expires`, `ETag`, `Last-Modified`, `Age`, `Surrogate-Control`, `CDN-Cache-Control` and
  `Cloudflare-CDN-Cache-Control`. This is defence in depth so a CDN cannot cache a paid body and serve it unpaid.
  The same no-store policy applies to `/v1/quote/*`, `GET /v1/prepaid/balance` and `/v1/prepaid/refunds/status`.

### Added: trial offer on the 402 JSON body

- A 402 from an endpoint with free trial calls already carried `X-KasGate-Trial-Offer`. The same object
  (`scheme`, `freeTrialCalls`, `challengeUrl`, `statusUrl`) is now also present as the additive JSON field `trial`.

### Changed: privacy residuals, in-flight cap, orphan sweeper, single-use refunds-status signatures (PR #6)

- **Unsigned deposit responses no longer carry the balance.** `PrepaidDepositQuote` and `PrepaidDepositReceipt`
  (including the idempotent replay) drop `balance_sompi`. Buyer SDK models keep it optional; the MCP
  `prepaid_deposit` tool no longer returns `balance_kas`/`balance_sompi` (use `prepaid_balance`).
- **`prepaid_cap_exceeded` is generic** (quote and deposit): "deposit would exceed the prepaid balance cap; use a
  signed balance read for details". No balance, headroom, credit or cap value. The quote error is now the standard
  `{error, message}` instead of FastAPI's `{detail}`.
- **The quote counts in-flight debits** (`status='debited' AND upstream_status_code IS NULL`) through the same
  helper as the deposit, and the failed-delivery credit clamp counts them too, so all three agree.
- **`POST /v1/prepaid/refunds/challenge`:** an omitted `amount_sompi` on a request needs the buyer-signed balance-read
  headers (new error `refund_amount_required`, 422); explicit amounts work as before. Errors carry no figures. The
  unsigned challenge checks only the public spendable total; the refundable cap (spendable minus call-only credit)
  is enforced when the signed request is submitted to `POST /v1/prepaid/refunds`. SDK `prepaid_refund_request`
  without an amount now signs the challenge request.
- **Accepted by design (documented):** spendable minus on-chain deposits reveals call-only credit/spent amounts to
  anyone who knows a buyer address; headroom can be probed through quote/challenge status codes.
- **Orphaned in-flight debit sweeper** (`PREPAID_DEBIT_SWEEPER_ENABLED=true`, `..._INTERVAL_SECONDS=60`,
  `PREPAID_DEBIT_ORPHAN_AGE_SECONDS=900`, `..._BATCH_SIZE=100`): refunds debits whose upstream call never recorded a
  status, idempotently and safely across replicas (conditional UPDATE). No migration.
- **`GET /v1/prepaid/refunds/status` signatures are single use** (`kasgate:sigreplay:refunds-status:{sha256}`;
  replay is 401 `invalid_balance_signature`, Redis down is 503). The SDK never reuses a timestamp.

### Added: failed-delivery auto-credit (CONTRACT v2.14, after v2.13 / PR #1)

- When a paid call's last delivery failed for good (upstream 5xx, connection error, or a timeout unless the merchant
  excluded timeouts) and redelivery is closed (the last allowed delivery failed, or the redelivery window plus
  `ceil(UPSTREAM_TIMEOUT_SECONDS)` plus `FAILED_DELIVERY_CREDIT_GRACE_SECONDS` passed, by the database clock), the
  merchant share of the payment is credited to the buyer's prepaid balance at that merchant. Nothing moves on-chain;
  the platform fee is not reversed. Inline credits come with an `X-KasGate-Credit` response header; window credits
  are made by the ledger worker. A credited call can no longer be redelivered.
- Explicit `settlements.delivery_outcome` (`pending` before the upstream call, then `delivered`, `failed` +
  `delivery_failure`, or `credited`). Only `failed` is credited; NULL/`pending` never. A failed outcome write is
  logged at ERROR and dead-lettered to `kasgate:deadletter:delivery-outcomes`.
- A settlement still `pending` after the redelivery window plus grace is logged at ERROR once (ledger-worker
  sweep; deduped by `pending_alerted_at`) and is not credited. Alert on that line in the runbook.
- Never credited: oversized responses, any status below 500, k402 `kaspa-utxo` payments, non-P2PK payers, prepaid
  deposits.
- The merchant policy in force at settle time is stamped on the settlement (`failed_delivery_credit_policy`), so a
  later opt-out or timeout toggle never drops or adds credit for calls already paid.
- Merchant policy: `GET`/`PUT /v1/prepaid/failed-delivery-policy` `{enabled, credit_timeouts}` (on by default,
  timeouts included).
- Failure credit is call-only and non-refundable: tracked in `credit_balance_sompi`, spent before deposited sompi
  (`prepaid_debits.credit_sompi`), excluded from refunds, refund holds and cancel cooldown holds
  (`refundable = max(0, balance - hold - credit_balance)`); a late v2.13 payout re-debits deposited sompi first.
  Spendable for calls follows v2.13: balance minus the hold (open refund or unreleased cooldown, including a
  cooldown that outlasts `hold_until` while a payout attempt is still pending).
- Credits are clamped to `PREPAID_MAX_BALANCE_SOMPI`; the cut part is `shortfall_sompi` on the ledger row and a
  signed `prepaid.credit.failed_delivery_shortfall` webhook.
- Idempotent per `tx_id`: each credit is one `prepaid_ledger_entries` row of the new kind `failed_delivery_credit`
  (unique partial index on `tx_id`, unique `settlement_id`, index on `slug`).
- `GET /v1/prepaid/credits` lists credits (filters `slug`, `payer_address`, `tx_id`); `/v1/prepaid/ledger` shows them.
- Balances report `credited_sompi`, `credit_balance_sompi`, `refundable_sompi`; the balance
  identity is now `balance = deposited + credited - debited - refunded - expired`. Unsigned
  `POST /v1/prepaid/credits/challenge` and `POST /v1/prepaid/refunds/challenge` omit `spendable_sompi` and
  `refundable_sompi` so unspent call-only credit cannot be derived without a signature; the signed status is
  the only source for those values (`amount_sompi` on a refunds request challenge still defaults to refundable).
- Signed `POST /v1/prepaid/credits/challenge` + `POST /v1/prepaid/credits/status` returns the buyer's credit
  totals and a page of credits (action `credits`; same challenge path as refunds/status). Each item includes
  `credit_id` (the ledger entry UUID, the same value as `creditId` on `X-KasGate-Credit`). The status body
  accepts optional `before` (opaque cursor) and `limit` (default 10, max 100) and returns `next_cursor` (null
  when there are no more pages). Each page needs a fresh challenge. The cursor is tamper-evident by binding to
  merchant and key, not a secret. Credit `created_at` uses the database clock. `GET` and signed
  `POST /v1/prepaid/refunds/status` stay bare JSON arrays of refunds.
- Signed webhook events `prepaid.credit.failed_delivery` and `prepaid.credit.failed_delivery_shortfall`.
- A credit extends `expires_at` like a deposit: `max(current expires_at, now + policy at credit time)`, never
  shortens a later expiry, never retroactive.
- Alembic migration `0009_failed_delivery_credits` (down_revision `0008_prepaid_refunds`; its amount CHECK keeps
  0008's 0-sompi refund rows; guarded downgrade; partial index `ix_prepaid_ledger_entries_credit_balance_created`
  on credit rows for the credits/status page).
- Settings: `UPSTREAM_TIMEOUT_SECONDS` (was a constant), `FAILED_DELIVERY_CREDIT_GRACE_SECONDS` (now 30 s on top of
  the upstream timeout), `FAILED_DELIVERY_CREDIT_LOOKBACK_SECONDS`.
- Out of scope: no per-endpoint policy override, no other public credit lookup. SDK/MCP parsing of
  `X-KasGate-Credit` and of `POST /v1/prepaid/credits/status` is a follow-up.
- Docs: [docs/CONTRACTS.md](docs/CONTRACTS.md) v2.14, [docs/FAILED_DELIVERY_CREDITS.md](docs/FAILED_DELIVERY_CREDITS.md),
  runbook.

### Added: prepaid refunds and credit expiry (CONTRACT v2.13)

- Buyers can ask for unused prepaid credit back: `POST /v1/prepaid/refunds/challenge`, `POST /v1/prepaid/refunds`,
  `POST /v1/prepaid/refunds/{id}/cancel`, `GET /v1/prepaid/refunds/status`. Requests are signed by the depositing key
  (purpose `kasgate:v1:prepaid-refund`), hold the amount at once and debit nothing yet.
- Merchants pay refunds on-chain from their own wallet (no platform fee, no treasury output) and record them with
  `POST /v1/prepaid/refunds/{id}/payout` (a broadcast `tx_id`, or a signed transaction carrying the refund payload).
  The gateway checks for an output paying the buyer exactly the refund amount and debits the ledger only once the
  payout is seen; otherwise the refund is `payout_submitted` and a background ledger worker re-checks it. Merchants can
  `reject` a request with a reason and list requests (`GET /v1/prepaid/refunds`) and ledger entries
  (`GET /v1/prepaid/ledger`).
- Optional prepaid credit expiry: merchant default via `PATCH /v1/merchants/me {prepaid_expiry_days}`, per-endpoint
  override via `prepaid_expiry_days` on endpoints. Applied at deposit time, never retroactively; expired credit stops
  paying calls and is swept into the ledger.
- Balances report `refunded_sompi`, `expired_sompi`, `refund_hold_sompi`, `spendable_sompi` and `expires_at`.
- Webhook events `prepaid.refund.requested`, `prepaid.refund.paid`, `prepaid.refund.rejected`,
  `prepaid.refund.cancelled`, `prepaid.refund.payout_reverted` and `prepaid.credit.expired`.
- Buyer SDK: `prepaid_refund_request`, `prepaid_refund_cancel`, `prepaid_refunds` (async and sync).
  MCP server: `prepaid_refund_request`, `prepaid_refund_cancel`, `prepaid_refunds`.
- Alembic migration `0008_prepaid_refunds` (tables `prepaid_refunds`, `prepaid_refund_payouts`, `prepaid_ledger_entries`; explicit indexes on
  `tx_id`, guarded downgrade).
- Settings: `LEDGER_WORKER_ENABLED`, `LEDGER_POLL_INTERVAL_SECONDS`, `LEDGER_BATCH_SIZE`,
  `PREPAID_PAYOUT_PENDING_MAX_SECONDS`.

### Security: refund red-team fixes (CONTRACT v2.13, before release)

- Claim/lock: new refund status `paying` (`POST /v1/prepaid/refunds/{id}/claim`, call it before broadcasting). The buyer
  cannot cancel a claimed refund (the claim lapses after `PREPAID_REFUND_CLAIM_TTL_SECONDS`), and every payout is
  recorded (`payout_submitted`) BEFORE the node is asked or the transaction is broadcast, so a cancel can no longer race
  the payout and double-refund.
- Late payout backstop: a payout that confirms after the refund was cancelled or rejected is still recorded (`paid`
  with `late_paid_from`, re-debit, `shortfall_sompi`, ledger row, `prepaid.refund.paid`).
- Payout attempt history: new table `prepaid_refund_payouts` keeps every attempted tx_id (unique index on `tx_id`);
  pending attempts are re-checked even after a revert, so a payout that lands late is still recorded and the merchant is
  not asked to pay twice. Only a definite `invalid_payout` resolves an attempt; node errors back off
  (`PREPAID_PAYOUT_BACKOFF_BASE_SECONDS`, `PREPAID_PAYOUT_BACKOFF_MAX_SECONDS`); unseen attempts are abandoned after
  `PREPAID_PAYOUT_ATTEMPT_MAX_SECONDS`. Cancel and reject are refused while an attempt is pending. A corrected tx_id is
  a new attempt; both are kept (`GET /v1/prepaid/refunds/{id}/payouts`). New webhook `prepaid.refund.payout_reverted`.
- Payload binding: tx_id payouts must carry `kasgate:v1:refund:<id hex>` too (KasWare
  `sendKaspa(payout_address, amount_sompi, {payload})`), so a buyer's self-transfer or another merchant's payout of
  the same amount cannot be claimed. `verify_payout` takes the `refund_id`.
- Payouts are marked paid only after virtual-chain acceptance, also with `SETTLEMENT_MODE=mempool`.
- `GET /v1/prepaid/refunds/status` no longer shows the merchant's reason or payout errors; the buyer reads them with a
  signed `status` challenge and `POST /v1/prepaid/refunds/status` (SDK `prepaid_refunds(..., signed=True)`, MCP
  `prepaid_refunds(include_reasons=true)`).
- A cancel aimed at the wrong refund no longer burns the challenge. `POST /v1/prepaid/refunds`, `/cancel` and
  `/status` are rate limited per IP (`RL_PREPAID_REFUND_PER_MINUTE`, default 30).
- `TRUSTED_PROXY_IPS` (default off): per-IP rate limits honour `X-Forwarded-For` only from those proxies, using the
  right-most untrusted hop. List only your proxy's fixed IP, never a Docker bridge range.
- The refund error codes are now part of the `X402ErrorBody.error` vocabulary; the documented error list also gains
  `price_unavailable`, `invalid_exact_payment`, `payment_expired`, `insufficient_balance` and `trial_exhausted`.
- Migration `0008_prepaid_refunds` was revised in place (it is not on main yet).

### Security: refund red-team fixes, round 2 (CONTRACT v2.13, before release)

- Claim lapse: cancelling a refund the merchant ever claimed first asks the node (mempool and UTXO index of the
  payout address) for a transaction that may be its payout; a new one is recorded as a `scan` attempt and the cancel
  is refused (409), and a node outage refuses it (503) without burning the challenge. Such a cancel keeps the amount
  held until `hold_until` (`PREPAID_REFUND_CANCEL_COOLDOWN_SECONDS`, 1800) before it is spendable; a payout landing in
  that window is debited in full. The public status no longer shows the claim (`paying` reads as `requested`, claim
  times null); the merchant (and the signed buyer status) get `claim_expires_at`.
- Bounded claims: `first_claimed_at`; renewals stop after `PREPAID_REFUND_CLAIM_MAX_SECONDS` (3600).
- Attempt flooding: at most `PREPAID_PAYOUT_MAX_PENDING_ATTEMPTS` (3) pending attempts per refund (409
  `too_many_attempts`); an abandoned attempt is never revived by a bare tx_id (409 `payout_abandoned`), and a
  transaction proof keeps its original age; unseen attempts back off with their age
  (`PREPAID_PAYOUT_UNSEEN_BACKOFF_FRACTION`); `POST /payout` is rate limited per merchant
  (`RL_REFUND_PAYOUT_PER_MERCHANT_PER_MINUTE`, 20).
- A late payout never closes a newer refund that the merchant is paying (an unlapsed claim, a pending attempt or
  `payout_submitted`); the difference is recorded as shortfall.
- Migration guard: `alembic upgrade`/`stamp` and the gateway startup refuse a database migrated with an earlier draft
  of `0008_prepaid_refunds` and say how to fix it (downgrade to 0007, upgrade again); 0008's downgrade now works from
  the first draft too. See RUNBOOK "Migration 0008 revised in place".
- Webhook data of refund events gains `hold_until`. `prepaid_refund_payouts.method` gains `scan`.

### Security: refund red-team fixes, round 3 (CONTRACT v2.13, before release)

- The cooldown hold is not released while any payout attempt for that refund is still pending (it stays until the
  attempt is confirmed — debited in full from the hold — or resolved invalid/abandoned).
- The pending-attempt cap applies only to bare `tx_id` posts. A signed `{transaction}` proof is exempt (it is checked
  locally) and `scan` attempts do not count toward it.
- The pre-cancel UTXO scan ignores outputs with `blockDaaScore` at or below the virtual DAA stored at the first claim
  (`first_claimed_daa_score`).
- CONTRACTS Limits now names the remaining shortfall cases accurately, including a merchant who posts a `tx_id`
  without ever claiming (no scan, no cooldown).

### Security: refund red-team fix, round 4 (CONTRACT v2.13, before release)

- A claim renewal no longer backfills a missing `first_claimed_daa_score`. The score is written only in the same
  write that sets `first_claimed_at` the first time; if the node could not be asked then, it stays null and the
  pre-cancel UTXO filter is skipped (as CONTRACTS already said).
- CONTRACTS Limits adds the shortfall case of a payout accepted at or before `first_claimed_daa_score` (broadcast
  before or at the first claim), and keeps the null-score skip. Merchants should claim before broadcasting.

### Security: earlier-features v2 (CONTRACT v2.12.1 / v2.13, before release)

- SSRF: the SIIT IPv4-translated prefix `0:0:0:0:ffff:0:0:0/96` (`::ffff:0:a.b.c.d`) is refused by `is_forbidden_ip`
  and webhook URL validation, like `::/96` and `fec0::/10`.
- Prepaid cap: the cap is re-read after the balance row lock, so a drop while a deposit is queued is 422 before
  submit, not a settled-then-DLQ 503. In-flight prepaid debits (`prepaid_debits` with `status = 'debited'` and
  `upstream_status_code` IS NULL) are counted under that same lock; a deposit that would pass only by ignoring a
  hanging debit is 422, so a later 5xx refund cannot land the balance past the cap. Refunds are not clamped.
- Unsigned `GET /v1/prepaid/balance` returns only `spendable_sompi` and `expires_at`; `balance_sompi`, `updated_at`,
  identity and ledger totals are null. 402 prepaid offers' `balanceUrl` is this read: use `spendable_sompi`. A
  buyer-signed read (and merchant `GET /balances`) still fills every field.
- `GET /v1/prepaid/refunds/status` is buyer-signed with the same headers as the balance read over Purpose
  `kasgate:v1:refunds-status-read`. Unsigned or invalid -> 401 `invalid_balance_signature`. Reasons and the claim
  stay withheld; `POST /refunds/status` with a `status` challenge is unchanged. The buyer SDK signs the default
  `prepaid_refunds` GET; MCP `prepaid_refunds` follows it.

The on-chain payment rules are unchanged: output 0 merchant, output 1 treasury, fee max(1.5 %, 0.2 KAS), 0.6 KAS
minimum for on-chain payments.

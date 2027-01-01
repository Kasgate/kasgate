# KasGate Protocol Contracts

Source of truth: apps/gateway/app/config.py, models.py, schemas.py. Never rename a field, class, header or route below. Propose any change through an issue or pull request first.

## Monorepo
```
kasgate/
├── infra/                      docker-compose.yml, .env.example
├── docs/                       CONTRACTS.md, RUNBOOK.md
├── apps/gateway/               FastAPI gateway, Python 3.12
│   ├── Dockerfile, requirements.txt
│   ├── alembic.ini, alembic/env.py, alembic/versions/0001_initial.py
│   └── app/
│       ├── config.py, db.py, models.py, schemas.py
│       ├── kaspa_engine.py, oracle.py
│       ├── security.py, proxy.py, api_routes.py, main.py
├── apps/web/                   Next.js 15 App Router + TS + Tailwind, Dockerfile
├── packages/buyer-sdk/         pyproject.toml, kasgate_client/
├── packages/mcp-server/        pyproject.toml, kasgate_mcp/
└── tests/integration/          pytest suite against http://localhost:8000
```

## Protocol constants (app/config.py)
SOMPI_PER_KAS=100_000_000, X402_FEE_BPS_V2=100 (app/fees.py), BPS_DENOMINATOR=10_000, X402_VERSION=2,
X402_SCHEME="kaspa-exact-v1", X402_ASSET="KAS", MIN_OUTPUT_SOMPI default 20_000_000 (0.1 KAS outputs breach the 100,000 standard storage mass).
Network prefixes: kaspa:testnet-10 -> "kaspatest:", kaspa:mainnet -> "kaspa:".

## Fee split (schemas.compute_fee_split)
Platform fee = `max(ceil(total * 100 / 10_000), 0.2 KAS)`, calculated in sompi. The percentage is rounded up to a whole sompi. The 0.2 KAS minimum (20_000_000 sompi) exists because it is the practical minimum size of a separate fee output on L1.

- `kaspa-exact-v1`: the fee is included in `amount`. One transaction pays output 0 to the owner's `payTo` (`amount` minus the fee) and output 1 to the treasury (the fee).
- k402 `kaspa-utxo`: the payer sends `amount_sompi` to the owner plus `facilitator_fee` to the treasury. The offer adds an identifying amount under 0.01 KAS to the owner's output, and both amounts are calculated from that combined total. `facilitator_fee` is only the k402 field name for the KasGate platform fee; KasGate uses no third party facilitator.
- `exact` (x402 v2): no platform fee. The owner receives the full price.
- Example: a 0.6 KAS price on `kaspa-exact-v1` sends 0.4 KAS to the owner and 0.2 KAS to the fee.
- Network fees are passed on at cost, with no markup.
- Direct on-chain payments are available from the minimum price of 0.6 KAS. Payment channels are optional and available only on Testnet 10. Prepaid credit is a separate optional payment method.

Minimum endpoint price = 3 * MIN_OUTPUT_SOMPI = 60000000 sompi (0.6 KAS) at the default floor (merchant output >= 2*floor, see v2.3), per schemas.min_price_sompi(). The platform fee is 0.2 KAS for prices up to and including 20 KAS, and 1% rounded up above that. Testnet 10 and Mainnet charge the same standard fee. See CONTRACT v2.15.
On-chain: outputs[0] = merchant (payTo) EXACT merchant amount, outputs[1] = treasury (feeTo) EXACT fee.
outputs[2+] allowed only as change. Generator/create_transaction keep payment outputs first.

## x402 headers (schemas.py) — Base64(JSON), standard alphabet, padded
PAYMENT-REQUIRED  -> PaymentRequired{x402Version:2, scheme, network, asset:"KAS", amount:str(TOTAL sompi), payTo, platformFee{feeTo, feeAmount:str}}
                     build with PaymentRequired.for_endpoint(price_sompi, pay_to); merchant part = .merchant_amount_sompi
PAYMENT-SIGNATURE -> PaymentSignature{txId: 64 lowercase hex, rawTx: json.dumps(kaspa.Transaction.to_dict()) of SIGNED tx, payerAddress}
PAYMENT-RESPONSE  -> PaymentResponse{txId, settled:true, network, usdValueAtSettlement: decimal string, 8 dp}
Every model has .to_header() and Cls.from_header(value) (raises ValueError).
Error JSON body: X402ErrorBody{error, message, k402: "0.2"|null, accepts: [PaymentRequired, K402UtxoOffer?]|null} (list since CONTRACT v2.9; accepts[0] is always the PAYMENT-REQUIRED terms)
error codes: payment_required, invalid_payment_header, payment_replayed, payment_expired, underpaid, invalid_fee_split,
wrong_network, tx_rejected, rpc_unavailable, service_unavailable, rate_limited, price_unavailable, endpoint_not_found, method_not_allowed, upstream_error, payment_not_found (k402 only), invalid_exact_payment (v2.10), insufficient_balance (v2.11), trial_exhausted (v2.12),
and the v2.13 refund codes: invalid_payer, invalid_signature, invalid_status, challenge_expired, challenge_replayed, refund_too_small, refund_amount_required, refund_already_open, refund_not_found, refund_not_cancellable, refund_not_claimable, refund_not_rejectable, refund_closed, invalid_payout, payout_replayed, payout_abandoned, too_many_attempts.
(price_unavailable, invalid_exact_payment and trial_exhausted were already sent but missing from this list; it now matches X402ErrorBody.error exactly. A code outside it yields a plain {error, message} body.)

## HTTP status mapping
no header -> 402 + PAYMENT-REQUIRED + body error=payment_required
bad header / underpaid / invalid_fee_split / wrong_network / tx_rejected -> 402 + PAYMENT-REQUIRED + body
replayed txId (Redis lock held or tx_id already in settlements) -> 409 error=payment_replayed
unknown/inactive slug -> 404 endpoint_not_found; method not in allowed_methods -> 405 method_not_allowed
rpc_unavailable (RpcUnavailableError) -> 503, release the Redis replay lock
Redis down on /p/* -> 503 service_unavailable (Retry-After: 5); rate limit hit on any limited route (including /v1/* and webhook test-fire) -> 429 rate_limited, X402ErrorBody `{error: "rate_limited", message, k402: null, accepts: null}`, plus Retry-After
/v1/* keeps FastAPI {"detail": "..."} bodies for 503 (limiter down, fail-closed) and other non-x402 errors
header that fails schema validation on network/address prefix -> 402 wrong_network
upstream failure after settlement -> 502 upstream_error, PAYMENT-RESPONSE still set, settlement stays SETTLED
upstream response carrying Cloudflare's `cf-mitigated: challenge` header, or Cloudflare's own edge block page (403 + `Server: cloudflare` + text/html + body <= 64 KiB + >= 3 distinct edge-page markers incl. a `cf-wrapper`/`cf-error-details` id) -> treated as no upstream response (connect_error): 502 upstream_error on every payment path, never relayed; any other 403 is the seller's answer

## Gateway routes
GET  /healthz                         -> HealthStatus
ANY  /p/{slug} and /p/{slug}/{path:path}  paywalled proxy (PROXY_PATH_PREFIX="/p")
POST /v1/merchants                    MerchantCreate{kaspa_address, display_name, email, challenge(purpose=register), public_key, signature} -> 201 MerchantCreated{merchant, api_key (once), session_token kgs_, expires_at}
GET  /v1/merchants/me                 -> MerchantRead            [Bearer]
POST /v1/endpoints                    EndpointCreate -> 201 EndpointRead   [Bearer]
GET  /v1/endpoints                    -> list[EndpointRead]       [Bearer]
GET  /v1/endpoints/{endpoint_id}      -> EndpointRead             [Bearer]
PATCH /v1/endpoints/{endpoint_id}     EndpointUpdate -> EndpointRead [Bearer]
DELETE /v1/endpoints/{endpoint_id}    -> 204 (sets is_active=false) [Bearer]
POST /v1/endpoints/import              OpenApiImportRequest -> 200 preview | 201 created  [Bearer kg_ or kgs_]
GET  /v1/settlements?limit=50&offset=0          -> list[SettlementRead] [Bearer]
GET  /v1/analytics?start=ISO&end=ISO            -> MerchantAnalytics    [Bearer]
GET  /v1/tax-report.csv?start=ISO&end=ISO       -> text/csv, header row = TAX_CSV_COLUMNS [Bearer]
GET  /v1/directory                              -> DirectoryManifest (public, cached 30 s)
GET  /v1/catalog?limit=50&cursor=&q=            -> CatalogPage (public, Cache-Control + ETag, 304 on If-None-Match)
GET  /v1/catalog/{slug}                         -> CatalogEndpoint (public, listed only; 404 endpoint_not_found)
GET  /.well-known/x402                          -> the same CatalogPage as /v1/catalog (same query params)
GET  /llms.txt                                  -> text/plain agent payment guide (public, cached 30 s)
GET  /v1/quote/{slug}                           -> PaymentRequired JSON (public, for agents/SDK)
Auth: "Authorization: Bearer kg_<token_urlsafe(32)>"; DB stores sha256 hex in Merchant.api_key_hash.
Slug auto-generated when omitted: slugify(name)[:55] + "-" + 6 hex chars.

## Engine interface (app/kaspa_engine.py)
class PaymentVerificationError(Exception): code: str (one of the error codes above), message: str
@dataclass(frozen=True) class VerifiedPayment: tx_id, payer_address, total_sompi, merchant_sompi, fee_sompi
class KaspaEngine:
    def __init__(self, settings: Settings)
    async def start() / stop() / is_connected() -> bool
    async def verify_and_submit(signature: PaymentSignature, required: PaymentRequired) -> VerifiedPayment
module singleton: engine = KaspaEngine(get_settings())

## Oracle interface (app/oracle.py)
class KasUsdOracle: __init__(settings, redis: redis.asyncio.Redis); async get_rate() -> Decimal (8 dp)
Redis keys: kasgate:oracle:kas_usd (TTL 60 s), kasgate:oracle:kas_usd:last (no TTL, fallback)
usd_value = (Decimal(total_sompi) / SOMPI_PER_KAS * rate).quantize(Decimal("0.00000001"))

## Redis keys
(Prepaid credit keys: see CONTRACT v2.11.)
kasgate:tx:{txId}  SET NX EX 600 replay lock

## Merchant login / key recovery (wallet-signature, non-custodial) — added after a web-app review
POST /v1/auth/challenge   AuthChallengeRequest{kaspa_address} -> AuthChallenge{kaspa_address, challenge, expires_at}
                          challenge = "KasGate login\nAddress: {addr}\nNonce: {token_hex(16)}\nExpires: {iso}"; Redis kasgate:auth:{addr}:{nonce} EX 300, single use
POST /v1/auth/verify      AuthVerifyRequest{kaspa_address, challenge, public_key, signature} -> 200 SessionIssued{merchant, session_token kgs_, expires_at} (api_key NOT rotated)
                          verify: kaspa.verify_message(challenge, signature, public_key) AND PublicKey(public_key).to_address(network) == kaspa_address
                          challenge ALWAYS 200 (even for unknown addresses, to prevent enumeration); verify -> 401 for unknown address,
                          bad/expired/used challenge or bad signature (one generic message)
                          signature format: 128 lowercase hex Schnorr from kaspa.sign_message (KasWare signMessage(msg,{type:'schnorr'}));
                          server also accepts Base64 of 64 or 65 bytes (65 -> drop the first header byte) and normalises to hex
                          public_key: 66-hex compressed or 64-hex x-only; both verified OK with kaspa==2.1.0
POST /v1/merchants/me/rotate-key  [Bearer] -> MerchantCreated{merchant, api_key, session_token, expires_at} (old api_key invalid immediately; returns a fresh session too)
POST /v1/merchants duplicate kaspa_address or email -> 409 {"detail": "..."}
GET /v1/settlements: limit 1..200 (default 50), offset >= 0
FastAPI validation errors stay as {"detail": [...]}; x402 errors use X402ErrorBody.
Proxy path is /p/{slug} (never /v1/{slug}); quotes /v1/quote/{slug}.
Pricing: fixed sompi only for the MVP (no USD-pegged pricing).

## CONTRACT v2 — security revision after red-team testing (supersedes earlier lines where they conflict)
Payment binding (findings: mempool front-running, TOCTOU between quote and payment):
- PaymentRequired gains `nonce` (32 lowercase hex, schemas.new_payment_nonce()) and `expiresAt` (UTC, now + PAYMENT_MAX_AGE_SECONDS).
  Build: PaymentRequired.for_endpoint(price_sompi, pay_to, nonce, expires_at).
- Gateway stores the exact issued challenge: Redis `kasgate:nonce:{nonce}` = PaymentRequired JSON + endpoint slug, EX payment_max_age_seconds.
- PaymentSignature gains `nonce`. The signed tx `payload` MUST equal schemas.payment_payload(nonce) = b"kasgate:v1:" + nonce.
- On the paid retry the gateway loads `required` FROM THE NONCE (never recomputes), checks slug matches, consumes it atomically (GETDEL) only after
  successful settlement. Missing/expired nonce -> 402 `payment_expired` with a fresh PAYMENT-REQUIRED.
- Settlement.payment_nonce is UNIQUE. "Already in mempool/accepted" is success ONLY when the payload nonce is valid and unconsumed.
Pre-lock verification: run engine.verify() (network-free, finalize()-recomputed id, payload, outputs) BEFORE taking kasgate:tx:{txId}.
Settlement finality: settings.settlement_mode "accepted" (default) = submit, then wait until the tx is accepted by the virtual chain
  (subscribe_virtual_chain_changed or poll), up to settlement_timeout_seconds (8 s); timeout -> 503 rpc_unavailable, lock released, nonce kept.
  "mempool" = old behaviour, testnet demos only. Reject any replacement (submit_transaction_replacement is never used by the gateway).
Inputs (attacker-supplied UTXO values): engine fetches each input's real UTXO entry from the node (get_utxos_by_addresses(payerAddress) + mempool) and uses node values/scripts
  for mass and for payer attribution; mismatch -> invalid_payment_header.
Redelivery: same txId + same nonce + same slug, Settlement exists, upstream_status_code is NULL or >= 500, within redelivery_window_seconds and
  delivery_attempts < redelivery_max_attempts -> re-forward upstream, increment delivery_attempts, return PAYMENT-RESPONSE. Otherwise 409.
Transport: PUBLIC_BASE_URL must be https on mainnet (enforced in Settings). SDK keeps pinned fee_to/expected_pay_to options.
Headers: rawTx max 24_000 chars, MAX_HEADER_BYTES 40_960; uvicorn runs with --h11-max-incomplete-event-size 65536.
SSRF: schema rejects any literal IP that is not ip.is_global (covers 100.64.0.0/10, ::1, ULA) and *.localhost/*.internal.
  Runtime guard resolves DNS at request time, pins the resolved IP for the connection, rejects non-global IPs (nip.io, localtest.me), no redirects.
Addresses: validate_kaspa_address now checks the bech32 checksum via kaspa.Address.validate.
Auth (origin binding, single-use challenges, sessions):
- Challenge text = schemas.build_auth_challenge(purpose, domain=host of PUBLIC_BASE_URL, address, nonce, expires_at); purposes AUTH_PURPOSE / REGISTER_PURPOSE.
- AuthChallengeRequest gains purpose "login" | "register". Redis key kasgate:auth:{purpose}:{addr}:{nonce}.
- POST /v1/merchants now REQUIRES challenge + public_key + signature (purpose=register) -> proves address ownership.
- POST /v1/auth/verify now returns SessionIssued{merchant, session_token "kgs_...", expires_at} and DOES NOT rotate api_key.
  Sessions: Redis kasgate:session:{sha256(token)} -> merchant_id, EX session_ttl_seconds. Bearer accepts kg_ (api key) or kgs_ (session).
  Only POST /v1/merchants/me/rotate-key rotates the api key. Web dashboard cookie holds the session_token.
- Challenge rate limit is per-IP only (per-address limit removed: it allowed victim lockout).
Amounts: SompiStr max 18 digits. /healthz stays public but only returns status+network to unauthenticated callers is NOT required for MVP.
Error codes: + payment_expired (402).

## CONTRACT v2.1 — fee floor (2026-11-20)
- Treasury fee = max(ceil(total*100/10000), MIN_OUTPUT_SOMPI). Merchant = total - fee, must be >= 2*MIN_OUTPUT_SOMPI.
- ~~min price 0.4 KAS~~ SUPERSEDED by v2.3: min_price_sompi(floor) = 3*floor = 60_000_000 sompi (0.6 KAS).
- Up to and including 2_000_000_000 sompi (20 KAS) the fee is the flat floor (0.2 KAS); above that it is 1% rounded up to a whole sompi.
- Engine: exact-value checks against PaymentRequired still apply, and the fee output must be at least max(ceil(1% of total), MIN_OUTPUT_SOMPI).
- Clients (web lib/sompi.ts, buyer SDK) must replicate: fee = max(ceil(amount*100/10000), min_output_sompi) using DirectoryManifest.min_output_sompi.

## CONTRACT v2.2 — web app auth and session details (2026-11-20)
- Registration and rotate-key return MerchantCreated WITH a session (session_token kgs_ + expires_at), so the web app never stores a kg_ key in a cookie.
- Challenge "Domain:" = urlsplit(PUBLIC_BASE_URL).netloc lowercased (host, plus :port only when the URL has one). Exactly one form; clients compare exact string.
  The web app's public URL that users see must therefore equal PUBLIC_BASE_URL's netloc (in local dev: localhost:8000 vs the web on :3000 → web compares with NEXT_PUBLIC_GATEWAY_URL netloc, which must equal PUBLIC_BASE_URL).
- SompiStr 18-digit cap stands (max 999_999_999_999_999_999 sompi ≫ total KAS supply).
- KasWare signature format: script-signed (kaspa sign_message) registration verified live on tn10; real KasWare 0.11.6 (Chrome) schnorr signMessage verified live on tn10 for register + login (Nov 20, 2026); gateway normalisation (hex128 / Base64 64|65 bytes) is the contract.

## CONTRACT v2.3 — storage-mass correction to the minimum price (2026-11-20, from a live testnet finding)
- At 0.4 KAS the two 0.2 KAS outputs use the entire 100_000 standard storage mass; any change output makes the tx non-standard.
- Merchant output must be >= 2*MIN_OUTPUT_SOMPI. min_price_sompi(floor) = 3*floor = 60_000_000 sompi (0.6 KAS). Fee rule unchanged.
- Verified with kaspa.calculate_storage_mass: at >= 0.6 KAS a single-input payment with change >= ~0.3 KAS stays <= 100_000.
- Buyer SDK MUST select inputs so change is 0 or >= 30_000_000 sompi (add another UTXO when needed); never emit small change.
- Payments drawing from more than 16 payer addresses' UTXOs are rejected (invalid_payment_header).

## CONTRACT v2.4 — proxy, nonce and session details (2026-11-20)
- /v1/quote issues a stored, payable nonce and counts against the unpaid per-IP limit. Every /p response that mints a challenge counts as an unpaid hit.
- kasgate:noncelock:{nonce} NX EX 600 is part of the contract (taken before kasgate:tx:{txId}); the unique payment_nonce index is the backstop.
- Slug mismatch on a paid retry -> 402 invalid_payment_header + fresh challenge (no new code).
- Redelivery: not re-verified on-chain (the Settlement row is the proof); bound to payer, method, path. Query string and body are not bound in the MVP.
- Sessions: Redis set kasgate:sessions:{merchant_id} indexes the merchant's session hashes. DELETE /v1/auth/session [Bearer kgs_] logs out the current session.
  rotate-key revokes ALL sessions of that merchant, then issues the new one returned in MerchantCreated.
- Challenge Domain includes :port when PUBLIC_BASE_URL has one (exact netloc.lower()).
- Registration/login require Redis regardless of RATE_LIMIT_ENABLED.

## CONTRACT v2.5
- Sompi int fields (e.g. EndpointCreate/Read.price_sompi) are capped at MAX_SOMPI = 999_999_999_999_999_999 (18 digits), same as SompiStr. 19 digits -> 422.
- Representation is intentional: CRUD int fields (price_sompi) are JSON numbers, so clients must parse them big-int safe; x402 header amounts and SettlementRead/tax sompi fields stay strings.

## CONTRACT v2.6 — payer proof (closes the mempool front-running finding)
- PaymentSignature gains `payerProof`: 128-hex Schnorr kaspa.sign_message(schemas.payer_proof_message(nonce, txId), payer_private_key)
  where payer_proof_message = "kasgate:v1:{nonce}:{txId}" (Base64 64/65-byte forms normalised to hex like auth signatures).
- payerAddress must be a P2PK Schnorr address (script 0x20 <32-byte x-only pubkey> 0xac). Engine verify(): extract the x-only pubkey from
  pay_to_address_script(payerAddress), kaspa.verify_message(msg, payerProof, PublicKey(xonly_hex)) must be True, else invalid_payment_header.
  resolve_inputs() already requires at least one input to be spent from payerAddress's script, so an observer of the tx cannot claim it.
- Verified with kaspa==2.1.0: PublicKey(xonly).to_address() round-trips and verify_message accepts sign_message output.
- Payers MUST spend P2PK Schnorr UTXOs (kaspa:q... addresses); script-hash (P2SH) and ECDSA payers are refused with invalid_payment_header.
- The proof binds nonce and txId (not method/path); the nonce itself is already bound to the endpoint that issued it.

## CONTRACT v2.7 — agent discovery catalog (additive)
GET /v1/catalog and GET /.well-known/x402 return CatalogPage{catalog_version:1, x402_version:2, scheme, asset, network, gateway_base_url, items, next_cursor, limit}.
CatalogEndpoint{slug, name, description, methods, price_currency, price_sompi, price_kas, price_usd_micros, price_usd, network, schemes, paid_url, input_schema, channel_price_sompi}. The catalog does not live-convert USD prices: price_sompi is null for USD-priced endpoints; the payable amount comes from GET /v1/quote/{slug} or the 402. `channel_price_sompi` is the effective channel increment when the endpoint is channel-eligible (KAS-priced, flat, not prepaid_only), otherwise null (KasRelay Phase 3 c1); it does not replace `price_sompi`. Directory entries carry the same field.
`input_schema` is optional and is null today: the endpoints table has no schema column; the field is reserved and omitted-or-null rather than inferred from secrets.
limit 1..200 (default 50); cursor is an opaque base64url token from next_cursor (422 if malformed); q is an optional case-insensitive substring on slug, name, or description (max 120).
Only Endpoint.is_public_listed and is_active of an active Merchant are included. Never email, api keys, upstream URL, upstream headers, or merchant settlement addresses.
Cache-Control: public, max-age=30; Redis kasgate:catalog:v4 holds the snapshot for 30 s. ETag is a strong SHA-256 of the exact JSON body of that page; If-None-Match (including the weak W/ form) yields 304 with the same ETag and Cache-Control.
GET /v1/catalog/{slug} returns one listed CatalogEndpoint (same caching) or 404 X402ErrorBody error=endpoint_not_found.
GET /llms.txt is a public text/plain description of headers, the fee split (platform fee max(ceil(1% of price), 0.2 KAS) to treasury output 1, remainder to merchant output 0, 0.6 KAS min price), the catalog URLs, and SDK/MCP usage.
The existing GET /v1/directory DirectoryManifest is unchanged.

## CONTRACT v2.8 — one-click OpenAPI import (additive)
POST /v1/endpoints/import [Bearer kg_ or kgs_, same dependency as the other endpoint routes] accepts OpenApiImportRequest (extra="forbid").
mode: "preview" | "create". Exactly one of spec_text or spec_url. upstream_base_url and default_price_sompi are required; optional upstream_headers, category, is_public_listed (default true).
selections: list of {method, path, price_sompi?} (1..500, unique method+path) is required for create and rejected for preview. method is GET|POST|PUT|PATCH|DELETE. price_sompi is an optional per-row override; omitted rows use default_price_sompi. Both prices are Sompi integers and must pass compute_fee_split() (>= 0.6 KAS). Imported rows are KAS-priced (EndpointCreate.price_currency defaults to KAS); USD import is not in this version.
mode=preview -> 200 OpenApiImportPreview (Cache-Control: no-store). Nothing is written. Each OpenApiOperationPreview lists key, method, path, operation_id, summary, path_params, importable/skip_reason, slug, upstream_url, proxy_path, proxy_url, price_sompi.
mode=create -> 201 OpenApiImportCreated{created_count, created:[EndpointRead]}. The route is stateless: create re-reads or re-fetches the document and matches selections by method + path. All selected endpoints are created in one transaction or none are.
Errors: 401 missing or bad auth; 409 slug race (everything rolled back); 413 document over 2 MiB or body over 4.25 MiB; 422 per-row error locations or a readable message for a bad document. Bad input never returns 500.
Mapping: one endpoint per operation, allowed_methods=[METHOD]. Path parameters use the existing suffix routing: GET /pets/{petId} has upstream <base>/pets and is called as /p/<slug>/<petId>. The proxy does not check the suffix against the template, the same as every endpoint today. Slugs are deterministic from operationId or method+path, with -2/-3 on collision against the global slug index. Each row is validated by constructing an EndpointCreate. HEAD, OPTIONS and TRACE, plus unsafe paths, are skipped with a reason.
spec_url is fetched through the existing guarded upstream client (DNS pinned to a public IP). Redirects are followed by hand, at most 3, each re-checked, with a 10 s timeout; the 2 MiB cap is enforced while reading. Remote $ref and $dynamicRef are refused anywhere in the document; nothing is ever fetched for a reference. YAML uses safe_load with a nesting depth cap of 100, an alias cap of 1000, and a 2M-node expanded-size cap. Only OpenAPI 3.0.x and 3.1.x are accepted; Swagger 2.0 and OpenAPI 3.2 are rejected. There is no per-merchant endpoint limit in this version.
Source of truth: apps/gateway/app/schemas.py (OpenApiImport*), app/openapi_import.py, app/api_routes.py::import_openapi. Narrative detail: docs/OPENAPI_IMPORT.md.
Additive note (USD import): OpenApiImportRequest gains optional default_price_currency (KAS default) and default_price_usd_micros. A selection may include price_usd_micros. Exactly one price per currency: KAS imports send default_price_sompi and optional per-row price_sompi (each must pass compute_fee_split, >= 0.6 KAS) and omit USD fields; USD imports send default_price_usd_micros and optional per-row price_usd_micros (UsdMicros, 1 USD = 1_000_000 micros) and omit sompi fields. Preview rows and the preview envelope include price_currency, price_sompi (null on USD) and price_usd_micros (null on KAS). Created EndpointRead rows set price_currency and the matching price field, with the other null, satisfying ck_endpoints_price_matches_currency. OpenAPI import ignores `channel_price_sompi` (imported endpoints leave it null; KasRelay Phase 3 c1). Mixed or missing prices are 422 at their field location, e.g. ["body","selections",2,"price_sompi"].

## CONTRACT v2.9 — k402 kaspa-utxo ingest (additive)
Source: kaspa-402/k402 commit 63e1eae (PROTOCOL.md "v0.2", k402/schemes.py, k402/wallet.py HotWallet.pay). Research: K402_DIFF.md.
- Every 402 from /p/{slug} (and every fresh-challenge 402) is ALSO a k402 offer body: `k402: "0.2"`, `accepts: [<kaspa-exact-v1 PaymentRequired, same as the header>, <K402UtxoOffer>]`. k402 clients skip the unknown `kaspa-exact-v1` entry; KasGate clients keep reading PAYMENT-REQUIRED. GET /v1/quote/{slug} stays v1-only.
- K402UtxoOffer{scheme:"kaspa-utxo", network:"testnet-10"|"mainnet" (k402 wire names, never the kaspa: CAIP form; anything else is refused), amount_sompi:str (MERCHANT output only), pay_to (merchant address), payment_id:"p_"+16 hex, expires: unix seconds (= the v1 expiresAt), description (endpoint name), facilitator_fee{sompi:str, to: treasury, by:"kasgate"}}. `finality` is omitted (= 1, accepted).
- Quote: total = locked v1 total + tag, where the locked v1 total is PaymentRequired.amount of the challenge minted in the same 402 (KAS-priced: price_sompi; USD-priced: the same single oracle quote, ceil conversion and 0.6 KAS floor as v1, never re-quoted), tag uniform in [0, 1_000_000) sompi (< 0.01 KAS, paid to the merchant); fee = compute_fee_split(total).fee_sompi (max(ceil(1% of total), 0.2 KAS floor)), amount_sompi = total - fee, total >= 0.6 KAS. The tag exists because k402 txs carry no payload nonce or payerProof: exact amounts are the only on-chain binding, so a bystander's own offer for the same endpoint matches a victim's tx with probability ~ (their open offers) / 1_000_000. The tag is the k402 anti-front-running measure.
- USD-priced endpoints: the k402 offer reuses the v1 challenge's locked quote, so the offer's total minus its tag equals the v1 amount exactly, and the settlement's USD value uses the same locked kasUsdRate. Oracle unavailable -> 503 price_unavailable exactly like v1, with no k402 offer and no kasgate:k402 key written.
- Redis: kasgate:k402:{payment_id} -> JSON{slug, nonce (internal 32 hex, never sent; becomes settlements.payment_nonce), offer, kasUsdRate (the locked rate string for USD-priced endpoints, else null)}, EX payment_max_age_seconds. Paying the v1 challenge and the k402 offer of one 402 are independent payments.
- Retry header: `X-K402-Payment: kaspa-utxo <txid 64 hex> <payment_id>` (exactly three tokens, <= 256 chars). kaspa-session, kaspa-channel and every other scheme are out of scope and get 402 invalid_payment_header. Sending it together with PAYMENT-SIGNATURE is 402 invalid_payment_header. X-K402-Payment is never forwarded upstream.
- Order: parse (bad/empty -> 402 invalid_payment_header + fresh offers) -> load offer -> existing settlement for the txid (either binding) or payment_id -> redelivery (same txid + payment_id + slug + method + path, v1 window and cap) else 409 -> unknown/expired offer -> 402 payment_expired -> other slug -> 402 invalid_payment_header -> `SET kasgate:k402lock:{payment_id} NX EX 600` then the SHARED `SET kasgate:tx:{txId} NX EX 600` (held -> 409 payment_replayed) -> engine.verify_k402 -> settle + deliver exactly as v1, then GETDEL the offer. Only a verification failure releases both locks.
- engine.verify_k402(tx_id, offer): nothing is submitted (the payer already did). accepted mode reads the sink FIRST. Lookup: get_mempool_entries_by_addresses([merchant, treasury]) receiving side (full tx) -> outputs checked, then the virtual chain is polled from that sink until it accepts the txid (timeout -> one UTXO-index check -> else payment_not_found); not in the mempool -> get_utxos_by_addresses([merchant, treasury]) filtered by txid (accepted outputs only). Nothing found -> 402 payment_not_found (k402 clients retry the same header on 402, ~5 times over ~15 s).
- Output rule (check_k402_outputs), by index AND by locking script: outputs[0] = pay_to EXACTLY amount_sompi, outputs[1] = facilitator_fee.to EXACTLY facilitator_fee.sompi, both re-checked against the fee floor and the 2*floor merchant minimum. Treasury output missing, 1 sompi short or over, paying another address, or found at any index other than 1 (swap, reordering) -> invalid_fee_split; merchant short -> underpaid; merchant over, wrong script or at another index -> invalid_fee_split. An output that is no longer visible (spent before the lookup) is refused, never assumed. The kasgate:v1 payload and payerProof are NOT required (official clients send an empty payload); the official k402 server's balance-delta check is not used.
- settlements: payment_scheme "kaspa-exact-v1"|"k402-kaspa-utxo" (server default v1), k402_payment_id (unique index ix_settlements_k402_payment_id, "p_"+16 hex, set iff k402), payer_address NULL only for k402 (no payer proof). Alembic 0004_k402_utxo (down_revision 0003_usd_pricing); its downgrade refuses while k402 rows exist. SettlementRead gains payment_scheme; payer_address and TaxReportRow.payer_address are nullable.
- Residual vs v1: no payer identity, so the payment_id (sent only to the client that asked for the offer) is the bearer secret for a paid k402 call, and front-running protection is the amount tag above rather than payerProof.
- Verified offline with kaspa==2.1.0: create_transactions(outputs=[merchant, treasury]) keeps that order and appends change, also with a larger output 1 and with 68+ inputs; payload is empty. Upstream finding: HotWallet.__init__ calls to_address("testnet-10"), which kaspa 2.1.0 refuses ("Invalid network type"), so an unmodified HotWallet cannot be constructed on testnet-10 (mainnet is fine; create_transactions itself needs "testnet-10"). The unmodified HotWallet.pay + k402.Client flow is covered in tests/test_k402.py with the wallet assembled field by field.

## CONTRACT v2.10 — community kaspa-x402 `exact` / `kaspa-exact-v2` (standard-native) ingest
Source: elldeeone/kaspa-x402 tag v1.0.1 (commit 56221913531bcb8367a900d28ed24c62d50591a1): protocol/spec (http-profile, exact binding), packages/core (envelope narrowing, canonical JSON, request hash, exact-authorization), packages/server (`#verifyStandardNative`). Research: SPEC_DIFF.md. Out of scope: batch-settlement, the additive and hash-chain exact profiles (their entries are never offered; a payload naming them is 402 invalid_payment_header).
- **No platform fee on this binding.** The exact entry pays `payTo` = the merchant the full price; there is no treasury output, `fee_amount_sompi` is 0. kaspa-exact-v1 and k402 are unchanged (output 0 merchant, output 1 treasury; a v1 tx without output 1 is never approved).
- PAYMENT-REQUIRED (every fresh-challenge 402) is ONE x402 v2 envelope, canonical JSON (sorted keys, compact) then standard Base64: `{x402Version: 2, resource: {url, description}, accepts: [<exact entry>, <kaspa-exact-v1 terms>], extensions: {"payment-identifier": {info: {required: true}, schema}}, error}` plus the kaspa-exact-v1 terms mirrored at the top level (`scheme, network, asset, amount, payTo, platformFee, nonce, expiresAt[, extra]`). The `kaspa-exact-v1` entry is the v1 PaymentRequired without `x402Version`. Official clients validate each accepts entry and skip the ones they do not support (core `narrowPaymentRequiredEnvelope`), so they select the exact entry; KasGate SDK >= this release selects the kaspa-exact-v1 entry; the mirror keeps lenient readers of the flat header working. Deviation, documented: the kaspa-x402 HTTP profile says Kaspa servers "must emit only exact and batch-settlement entries"; KasGate also emits its own kaspa-exact-v1 entry, which conforming clients skip. A v1 verification failure on a known nonce still answers with the flat v1 header (same terms, no new offers). Header size stays under MAX_HEADER_BYTES (40,960).
- Exact entry: `{scheme: "exact", network: "kaspa:testnet-10"|"kaspa:mainnet", amount, asset: "KAS", payTo, maxTimeoutSeconds: payment_max_age_seconds, extra: {binding: "kaspa-exact-v2", profile: "standard-native", paymentFlow: "upfront", finality: "accepted", transactionEncoding: "kaspa-sdk-safe-json-v2.0.0", payToScriptPublicKey}}`. `resource.url` = PUBLIC_BASE_URL + the raw request path + raw query (what a WHATWG client has as `href` without fragment). `amount` = the v1 challenge's LOCKED total from the same 402 (KAS-priced: price_sompi; USD-priced: the same single oracle quote, ceil conversion and 0.6 KAS floor). Oracle unavailable -> 503 price_unavailable with no header, no accepts and no kasgate:exact key, exactly like v1 and k402.
- KasGate policy: minimum merchant output 20,000,000 sompi (0.2 KAS; below it no exact entry is offered — unreachable while the v1 minimum price is 0.6 KAS). Signatures must be SIGHASH_ALL (0x01) and the transaction mass standard; miner fee <= 1 KAS (the official MAX_SAFE_TRANSACTION_FEE_SOMPI).
- 402 body (k402 shape kept): `k402: "0.2"`, `accepts: [<v1 PaymentRequired>, <K402UtxoOffer>, <exact entry>]`. The exact entry is appended, nothing is replaced; k402 and KasGate clients skip it.
- Redis: `kasgate:exact:{slug}:{paymentRequirementsHash}` -> canonical JSON{slug, requirement, kasUsdRate (locked rate for USD endpoints, else null)}, EX payment_max_age_seconds. The offer is not consumed on settlement (a KAS-priced offer is shared by every 402 at that price); the unique payment identifier, txId and request hash make each settlement single-use. `kasgate:pid:{payment identifier}` NX EX 600 is the identifier claim.
- Retry: PAYMENT-SIGNATURE = Base64(canonical JSON PaymentPayload) `{x402Version: 2, accepted, payload: {type: "exact-transaction", profile: "standard-native", transaction (safe-JSON artifact), transactionEncoding, paymentOutputIndex, requestHash, payerAddress?, authorization: {version: "kaspa-x402-exact-request-authorization-v2", inputIndex, expiresAt, digest, signature}}, extensions: {"payment-identifier": {info: {required: true, id}}}}`, <= 65,536 chars. Dispatch: a PAYMENT-SIGNATURE whose decoded JSON has `accepted` or `payload` takes the exact path, anything else the v1 path; X-K402-Payment is checked first and combining it with PAYMENT-SIGNATURE stays 402 invalid_payment_header.
- Order: strict parse (bad -> 402 invalid_payment_header + fresh offers) -> prepare the upstream request -> load the stored offer for `accepted` -> requestHash = sha256(stableStringify({method, url: resource URL, body: UTF-8 text or null, paymentRequirementsHash})) -> pure verification without expiry (artifact, txid recomputation, outputs, mass, input Schnorr signatures, authorization digest + signature) -> existing settlement for the txId (any binding) or payment identifier: redelivery when the identifier, txId, requestHash, payer, slug, method and path all match (v1 window and attempt cap, re-verified in full), else 409 payment_replayed (`kaspa_payment_identifier_conflict` when the identifier was used for another request) -> no live offer -> 402 payment_expired (`invalid_kaspa_x402_accepted`) -> authorization expiry (`expiresAt` in the future, <= now + maxTimeoutSeconds) -> `SET kasgate:pid:{id} NX` then the SHARED `SET kasgate:tx:{txId} NX` (one txId can never be claimed through two bindings) -> node lookup of every embedded UTXO (confirmed or mempool, same amount and script) -> submit and wait for ACCEPTANCE regardless of settlement_mode -> settlement row -> forward. Failures before the lock -> 402 with fresh offers; after it the locks are released; node down -> 503 rpc_unavailable + Retry-After 5.
- Error codes: invalid_exact_payment (envelope, signatures, authorization, request hash, unknown UTXOs), underpaid (payment output short), tx_rejected (fee ceiling, outputs > inputs, mass, node rejection), wrong_network, payment_expired, invalid_payment_header, payment_replayed. Messages embed the official reason where one exists (invalid_kaspa_x402_accepted, missing_kaspa_payment_identifier, expired_authorization, authorization_exceeds_max_timeout).
- PAYMENT-RESPONSE: the official SettlementResponse, canonical JSON + Base64: `{success: true, transaction: txId, network, payer, amount, extensions: {kaspa: {exactProfile: "standard-native", paymentOutputIndex, finality: "accepted", requestHash, transactionEncoding}, kasgate: {platformFeeSompi: "0", usdValueAtSettlement}}}`. Redeliveries carry the same receipt.
- settlements: payment_scheme "kaspa-exact-v2" (with v1 and k402 in ck_settlements_payment_scheme_known), payment_identifier (unique index ix_settlements_payment_identifier, `^[A-Za-z0-9_-]{16,128}$`), request_hash (64 lowercase hex); both set iff kaspa-exact-v2. treasury_address and payment_nonce become nullable: NULL exactly on kaspa-exact-v2 rows, which also have fee_amount_sompi = 0, a payer_address and no k402_payment_id (ck_settlements_exact_v2_shape); every other row keeps fee > 0 with a treasury and a nonce (ck_settlements_treasury_split_unless_exact_v2). tx_id and payment_nonce unique indexes unchanged. Alembic 0005_exact_v2 (down_revision 0004_k402_utxo); its downgrade refuses while kaspa-exact-v2 rows exist. SettlementRead: payment_scheme gains "kaspa-exact-v2", treasury_address and payment_nonce nullable, + payment_identifier.
- Interop evidence: the official vectors (tests/fixtures/kaspa-x402, MIT, hashes in its README) and tests/test_interop_kaspa_x402.py, where the npm-published @kaspa-x402/client 1.0.1 parses a real KasGate 402, selects the exact entry, computes the same paymentRequirementsHash and requestHash, pays and accepts the PAYMENT-RESPONSE with `applySettlement`. GET /v1/quote/{slug} and the agent catalog stay kaspa-exact-v1 only.

## CONTRACT v2.11 — prepaid credit (`kasgate-prepaid-v1`, additive)
Design: x402v2/PREPAID_DESIGN.md option (a1). A buyer deposits once on-chain at a merchant, then pays calls with signed, single-use debits. KasGate never holds coins: the deposit pays the merchant (output 0) and the treasury (output 1) on-chain exactly like a v1 payment; the balance is a ledger of what the merchant still owes in calls. Unused credit is a merchant obligation, never a KasGate liability, and there is no withdrawal route.
- **Deposit = a v1 split payment.** `POST /v1/prepaid/deposits/quote` (public, unpaid rate limit; strict body `{slug, payer_address, amount_sompi:int}`, extra fields and string numbers are 422) -> 201 PrepaidDepositQuote `{slug, merchant_id, payer_address, deposit_sompi, fee_sompi, credit_sompi, required: PaymentRequired, deposit_url}` (no `balance_sompi`: this response is unsigned, see v2.12.2). `amount_sompi` is the deposit TOTAL; it must pass `compute_fee_split` (>= 0.6 KAS, fee = max(ceil(1% of deposit total), 0.2 KAS)). credit = merchant share (output 0) only; the treasury fee (output 1) is never credited. `payer_address` must be a P2PK Schnorr address (its x-only key owns the balance), else 400 `invalid_payment_header` (same rule on `/challenge`). A deposit that would take the balance above `PREPAID_MAX_BALANCE_SOMPI` (default 100,000 KAS, >= 0.6 KAS) is 422 `prepaid_cap_exceeded` at quote time, by the same rule `POST /v1/prepaid/deposits` enforces (balance + in-flight debits + credit > cap, one shared helper; see v2.12.1 and v2.12.2).
- `POST /v1/prepaid/deposits` with `PAYMENT-SIGNATURE` (v2.6 payer proof required, `payerAddress` must equal the quoted payer) -> 201 PrepaidDepositReceipt `{deposit_id, tx_id, slug, merchant_id, payer_address, deposit_sompi, fee_sompi, credit_sompi, created_at}` + `PAYMENT-RESPONSE` (no `balance_sompi`: unsigned, see v2.12.2). Order mirrors the v1 proxy: parse -> load `kasgate:prepaid:deposit:{nonce}` (unknown/expired -> 402 `payment_expired`) -> existing settlement for the txId (same tx + nonce + payer -> **200** with the same receipt, idempotent; anything else -> 409 `payment_replayed`) -> merchant payout address unchanged since the quote (else 402 `payment_expired`) -> pure `engine.verify` -> `SET kasgate:noncelock:{nonce} NX` then the SHARED `SET kasgate:tx:{txId} NX` (either held -> 409) -> `resolve_inputs` + `settle` -> ONE DB transaction: settlement row (kaspa-exact-v1, fee > 0, treasury), balance upsert, `prepaid_deposits` row. A deposit challenge lives in its own Redis namespace, so it can never pay a `/p` call, and a `/p` challenge can never fund a deposit; a txId used for one can never be used for the other (shared `kasgate:tx:{txId}` lock + unique `settlements.tx_id` + unique `prepaid_deposits.tx_id`).
- **Running balance.** One row per (merchant, buyer x-only key): `balance = deposited - debited`, `balance >= 0` (DB CHECKs). Deposits by the same key at the same merchant add up; credit is not portable across merchants.
- **Debit challenge.** `POST /v1/prepaid/challenge` (public, unpaid rate limit; strict body `{slug, payer_address, method, path, body_hash}`) -> 201 PrepaidChallenge `{nonce, message, slug, merchant_id, payer_address, method, path, body_hash, amount_sompi, kas_usd_rate, balance_sompi, expires_at}`. `path` is the exact proxy path incl. query (`/p/{slug}`, `/p/{slug}/...` or `/p/{slug}?...`, printable ASCII, no `#`, <= 2048 chars). `body_hash` = SHA-256 hex of the raw body or `-` for none. Method not allowed -> 405; balance < price -> 402 `insufficient_balance` (body = the prepaid-only 402 below; nothing stored). USD-priced endpoints: the price is the unfloored ceil conversion at one oracle quote, locked into the challenge (`kas_usd_rate`). Stored as `kasgate:prepaid:challenge:{nonce}`, EX `payment_max_age_seconds`.
- **Message** (deviation from the design doc: no `Deposit:` line, because the balance is a running balance, not per-deposit buckets):
  ```
  KasGate
  Domain: {netloc of PUBLIC_BASE_URL}
  Purpose: kasgate:v1:prepaid-debit
  Address: {payer_address}
  Merchant: {merchant_id}
  Method: {METHOD}
  Path: {path + ?query, raw}
  Body-Hash: {sha256 hex | -}
  Amount: {sompi}
  Nonce: {32 hex}
  Expires: {expires_at.isoformat(), e.g. 2026-11-26T10:00:00+00:00}
  ```
  Signed with kaspa `sign_message` (Schnorr) by the depositing key. Clients must rebuild this text from their own request and refuse to sign anything else (the Python SDK does).
- **Paying a call.** Send `X-KasGate-Prepaid: Base64(JSON{nonce, signature})` (128-hex or Base64 64-byte signature, header <= 512 chars) on the `/p/{slug}` request. Order: parse (bad -> 402 `invalid_payment_header`) -> request size/shape checks -> nonce already in `prepaid_debits` -> 409 `payment_replayed` -> challenge unknown/expired -> 402 `payment_expired` -> the stored challenge must match the request actually served (endpoint, merchant, method, raw path + query, body hash; never client copies) and the signature must verify under the stored x-only key, else 402 `invalid_payment_header` -> `SET kasgate:prepaid:noncelock:{nonce} NX` (held -> 409) -> ONE transaction: conditional `UPDATE ... SET balance = balance - amount WHERE balance >= amount` + `prepaid_debits` insert (unique nonce) -> 0 rows -> 402 `insufficient_balance`, nothing debited -> consume the challenge -> forward upstream. Concurrent debits can never overdraw and a replay debits at most once.
- **Receipt and refunds.** Every forwarded call carries `X-KasGate-Prepaid-Receipt: Base64(JSON{debitId, nonce, amountSompi, balanceSompi, status: "debited"|"refunded"})`. No upstream response -> 502 `upstream_error` and the debit is refunded; upstream 5xx -> the upstream response, refunded; 2xx-4xx stay debited (`upstream_status_code` is recorded). A refund that cannot be written is pushed to `kasgate:deadletter:prepaid-refunds` and the receipt says `debited`. A debit nonce is single-use: retrying after a refund needs a new challenge (no cached redelivery).
- **Headers.** `X-KasGate-Prepaid` and `X-KasGate-Prepaid-Receipt` are in PAYMENT_HEADERS: stripped from the request before forwarding and from upstream responses. Sending `X-KasGate-Prepaid` together with `PAYMENT-SIGNATURE` (v1 or `exact`) or `X-K402-Payment` -> 402 `invalid_payment_header`. A request carrying a prepaid header is not counted against the unpaid rate limit.
- **Prepaid-only endpoints.** `endpoints.prepaid_only` (default false). When true, a KAS price may be any positive sompi amount below the 0.6 KAS floor; when false the v2.3 floor still applies (create/update -> 422 "set prepaid_only=true"). Their 402 (on `/p`, `/v1/quote/{slug}` and `insufficient_balance`) has `accepts: [PrepaidOffer]` only: no PAYMENT-REQUIRED header, no nonce minted, `k402: null`, no k402 or `exact` offer; on-chain payment headers sent to them -> 402 `invalid_payment_header` without touching the engine. Other endpoints keep their v1 402 unchanged and accept prepaid debits as well.
- **PrepaidOffer** `{scheme:"kasgate-prepaid-v1", network, asset:"KAS", amount (per-call debit, sompi), payTo, merchantId, prepaidOnly, minDepositSompi, depositQuoteUrl, depositUrl, challengeUrl, balanceUrl}`.
- **Discovery.** Catalog `schemes`: `["kasgate-prepaid-v1"]` when prepaid-only, else `["kaspa-exact-v1", "kasgate-prepaid-v1"]`; catalog items and `/v1/directory` entries carry `prepaid_only`.
- **Reads.** `GET /v1/prepaid/balance?slug=&payer_address=` (public for `spendable_sompi` / `expires_at` only; everything else, including `balance_sompi`, only when buyer-signed, see v2.12.1). `GET /v1/prepaid/balances|deposits|debits?limit=&offset=` [Bearer] -> the merchant's own rows, newest first.
- **Storage (Alembic 0006_prepaid).** `endpoints.prepaid_only`; `prepaid_balances` (unique (merchant_id, payer_public_key), index payer_address, CHECKs balance >= 0, totals >= 0, balance = deposited - debited, key = 64 hex); `prepaid_deposits` (unique `ix_prepaid_deposits_tx_id` and settlement_id, FKs to balance/merchant/settlement, CHECK credit + fee = deposit, both > 0); `prepaid_debits` (unique nonce, indexes on balance, (merchant, created_at), (endpoint, created_at); CHECK status in (debited, refunded) and refunded_at iff refunded). Slug lookups use the existing unique `ix_endpoints_slug`. Downgrade below 0006 refuses while any prepaid row or prepaid-only endpoint exists.
- **Errors.** New code `insufficient_balance` (402); v2.12.1 adds `prepaid_cap_exceeded` (422) and `invalid_balance_signature` (401). Redis keys: `kasgate:prepaid:deposit:{nonce}`, `kasgate:prepaid:challenge:{nonce}`, `kasgate:prepaid:noncelock:{nonce}`, `kasgate:deadletter:prepaid-refunds`; deposits also use `kasgate:noncelock:{nonce}` and the shared `kasgate:tx:{txId}`.
- **Policy not built in v2.11:** credit TTL/expiry and merchant refund tooling for unused balances (design doc open question 2); the public balance read reveals a buyer's *spendable* credit at a merchant to anyone who knows the address (by design, v2.12.1; `balance_sompi`, identity, `updated_at` and the ledger totals are hidden).

## CONTRACT v2.12 — free trial calls (`kasgate-trial-v1`) and merchant webhooks (additive)

Design notes: [TRIALS_WEBHOOKS.md](TRIALS_WEBHOOKS.md). Paid calls are unchanged: outputs, the fee `max(ceil(1% of price), 0.2 KAS)` and the 0.6 KAS minimum apply exactly as before; trial calls move no coins and never carry a fee.

### Free trial calls
- **Merchant settings.** `endpoints.free_trial_calls` (strict int 0..100, default 0 = no trial) and `endpoints.trial_daily_cap` (strict int 1..100000, default 100: trial calls served per UTC day across all buyers). Both are on EndpointCreate/Update/Read; on update they may be omitted but not null (422). `POST /v1/endpoints/import` takes `free_trial_calls` for every imported endpoint. Strings, floats and booleans are 422.
- **Offer.** A 402 from an endpoint with `free_trial_calls > 0` (on-chain 402 and the prepaid-only 402) carries `X-KasGate-Trial-Offer: Base64(JSON{scheme:"kasgate-trial-v1", freeTrialCalls, challengeUrl, statusUrl})`. The same object is also present as the additive JSON field `trial` on that 402 body (absent when the endpoint has no trial), so JSON-only clients do not have to read the header. Catalog `schemes` gain `"kasgate-trial-v1"`; catalog items and `/v1/directory` entries carry `free_trial_calls`.
- **Challenge.** `POST /v1/trials/challenge` (public, unpaid rate limit; strict body `{slug, payer_address, method, path, body_hash}`, same field rules as the v2.11 debit challenge) -> 201 TrialChallenge `{nonce, message, slug, merchant_id, payer_address, method, path, body_hash, free_trial_calls, calls_used, remaining, expires_at}`. `payer_address` must be P2PK (its x-only key is the buyer identity), else 400 `invalid_payment_header`. Unknown slug 404; method not allowed 405; no trial, key used up, or daily cap reached -> 402 `trial_exhausted` (no `accepts`: pay the 402 already in hand). Stored as `kasgate:trial:challenge:{nonce}`, EX `payment_max_age_seconds`. The text to sign:
  ```
  KasGate
  Domain: <gateway host>
  Purpose: kasgate:v1:trial-call
  Address: <payer_address>
  Merchant: <merchant uuid>
  Endpoint: <slug>
  Method: <METHOD>
  Path: </p/... incl. query>
  Body-Hash: <sha256 hex | ->
  Nonce: <32 hex>
  Expires: <ISO-8601 UTC>
  ```
  It carries no amount and its Purpose differs from the prepaid debit, payer proof and login texts, so no other signature can stand in for it (and it can never move coins).
- **Using a trial.** Send `X-KasGate-Trial: Base64(JSON{nonce, signature})` on the `/p/{slug}` request. Order: parse (bad -> 402 `invalid_payment_header`) -> request size/shape checks -> per-IP trial limit (`RL_TRIAL_CALLS_PER_IP_PER_HOUR`, default 30; 429) -> nonce already in `trial_calls` -> 409 `payment_replayed` -> challenge unknown/expired -> 402 `payment_expired` -> the stored challenge must match the request actually served (endpoint, merchant, method, raw path + query, body hash) and the signature must verify under the stored x-only key, else 402 `invalid_payment_header` -> `SET kasgate:trial:noncelock:{nonce} NX` (held -> 409) -> ONE transaction: `trial_usages` row (insert-if-absent) + conditional `UPDATE ... calls_used = calls_used + 1 WHERE calls_used < free_trial_calls`, conditional daily upsert `... calls = calls + 1 WHERE calls < trial_daily_cap`, `trial_calls` insert (unique nonce), `trial.used` outbox event -> either conditional write hitting 0 rows rolls everything back -> 402 `trial_exhausted` -> consume the challenge -> forward upstream. Concurrent trial calls can never exceed either limit (row locks in Postgres; Redis only guards the nonce).
- **Failures answer with the normal 402.** Every 402 on a trial call (`invalid_payment_header`, `payment_expired`, `trial_exhausted`) is the endpoint's ordinary 402 (fresh on-chain challenge with `PAYMENT-REQUIRED`, or the prepaid-only offer), so the buyer can pay straight away. `trial_exhausted` adds `X-KasGate-Trial-Remaining: 0` and drops the trial offer.
- **Receipt and refunds.** Every forwarded trial call carries `X-KasGate-Trial-Limit`, `X-KasGate-Trial-Remaining` and `X-KasGate-Trial-Receipt: Base64(JSON{trialCallId, nonce, limit, remaining, status:"used"|"refunded"})`. No upstream response -> 502 `upstream_error`, upstream 5xx -> the upstream response; both give the call back to the key (`status` `refunded`). The endpoint's daily counter is not given back. A refund that cannot be written goes to `kasgate:deadletter:trial-refunds` and the receipt says `used`.
- **Headers.** All five trial headers are in PAYMENT_HEADERS (stripped both ways). `X-KasGate-Trial` together with `PAYMENT-SIGNATURE`, `X-K402-Payment` or `X-KasGate-Prepaid` -> 402 `invalid_payment_header`. A request carrying the trial header is not counted against the unpaid rate limit (it has its own).
- **Reads.** `GET /v1/trials/status?slug=&payer_address=` (public, unpaid rate limit) -> TrialStatusRead `{slug, merchant_id, payer_address, free_trial_calls, calls_used, remaining}` (`remaining` is 0 while the daily cap is reached). `GET /v1/trials/calls?limit=&offset=` [Bearer] -> the merchant's TrialCallRead rows, newest first.
- **Error code.** New `trial_exhausted` (402).

### Merchant webhooks
- **Routes** (all [Bearer], merchant-scoped; another merchant's ids are 404): `GET /v1/webhooks/event-types`; `POST /v1/webhooks` (strict `{url, event_types[1..6], description?<=200}`) -> 201 WebhookCreated `{webhook: WebhookRead, secret}`; `GET /v1/webhooks`; `GET|PATCH|DELETE /v1/webhooks/{id}` (PATCH `{url?, event_types?, description?, is_active?}`, nulls for url/event_types/is_active are 422; DELETE 204 removes its deliveries); `POST /v1/webhooks/{id}/rotate-secret` -> WebhookCreated with a new secret; `POST /v1/webhooks/{id}/test` -> queues a `webhook.test` event for this webhook only, attempts it once immediately and returns the WebhookDeliveryRead (retries then follow the normal schedule); `GET /v1/webhooks/{id}/deliveries?status=&limit=&offset=`; `POST /v1/webhooks/{id}/deliveries/{delivery_id}/redeliver` -> 202, status `pending`, attempts 0, due now, same event id and body (409 while an attempt is in flight). At most `WEBHOOK_MAX_PER_MERCHANT` (10) webhooks per merchant (409).
- **Event types:** `payment.settled` (every settled `/p` payment: kaspa-exact-v1, k402 and `exact`; data: settlement_id, tx_id, payment_scheme, network, endpoint_id/slug, payer/merchant address, amount/merchant_amount/fee in sompi strings, kas_usd_rate, usd_value, request method/path, settled_at), `prepaid.deposit` (deposit_id, settlement_id, tx_id, endpoint_slug, payer_address, deposit/fee/credit/balance sompi), `prepaid.debit` (debit_id, endpoint, payer, amount, balance, kas_usd_rate, request), `trial.used` (trial_call_id, endpoint, payer_address, calls_used, free_trial_calls, remaining, request), `endpoint.created` / `endpoint.updated` (endpoint fields incl. prices, methods, flags, free_trial_calls; updated adds `changed_fields`; deactivation is an `endpoint.updated` with `is_active:false`). `webhook.test` is sent only by the test route. Sompi amounts are decimal strings.
- **URL rules.** HTTPS only, <= 2048 printable ASCII, no credentials or fragment, no `localhost`/`.local`/`.internal`/`.lan`/`.home.arpa`/`.localdomain` names or single-label hosts, no non-global IP literals (422). At delivery time the name is resolved again by the upstream SSRF guard: every resolved address must be global (v4-mapped, 6to4, Teredo, NAT64 and SIIT embeddings included; the whole SIIT `0:0:0:0:ffff:0:0:0/96` prefix is refused) and the socket connects to the validated IP; no redirects (3xx is a failed attempt), no proxy env, 10 s total timeout, request body <= 64 KiB, at most 64 KiB of the response is read.
- **Envelope** (the POST body, compact JSON with sorted keys): `{id: "evt_<32 hex>", type, api_version: "2.12", created_at, merchant_id, data}`. Headers: `Content-Type: application/json`, `User-Agent: KasGate-Webhooks/2.12`, `X-KasGate-Event-Id`, `X-KasGate-Event-Type`, `X-KasGate-Delivery-Id`, `X-KasGate-Timestamp: <unix seconds>`, `X-KasGate-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`. Receivers verify the raw body, refuse timestamps more than 300 s from their clock, and dedupe on the event id (the same id is used for every retry and redelivery; event ids of sourced events are deterministic `sha256(type:source)`, so an event is written once).
- **Secrets.** `whsec_` + 43 url-safe chars, returned only by create and rotate-secret, stored Fernet-encrypted (`ENCRYPTION_KEY`), never logged; reads expose `secret_prefix` (first 10 chars). Rotation keeps the replaced secret signing for 24 h (v2.12.1).
- **Outbox.** Events and their deliveries are written by `enqueue_event` inside a SAVEPOINT of the same transaction as the settlement / deposit / debit / trial / endpoint row, after that row is flushed; any outbox error rolls back only the savepoint and is logged, so webhooks can never fail or block a payment. The dispatcher (app lifespan, `WEBHOOK_DISPATCHER_ENABLED`) polls every 2 s, claims up to 20 due deliveries with `FOR UPDATE SKIP LOCKED` (status `delivering`, attempts + 1, 60 s lease) and sends up to 8 at once. 2xx -> `succeeded`; anything else -> `pending` with `next_attempt_at = now + min(30 s x 2^(attempts-1), 3600 s) x jitter(0.9..1.1)`; after 8 attempts, or when the webhook is disabled or its secret cannot be decrypted -> `dead`. An expired lease is reclaimed by the next pass; a result is written only by the lease holder (same attempts count, still `delivering`).
- **Storage (Alembic 0007_trials_webhooks).** `endpoints.free_trial_calls` / `trial_daily_cap` with CHECKs; `trial_usages` (unique (endpoint_id, payer_public_key), index merchant_id, CHECKs calls_used >= 0, key = 64 hex); `trial_daily_counts` (PK (endpoint_id, day), CHECK calls >= 0); `trial_calls` (unique nonce, indexes usage_id, (endpoint_id, created_at), (merchant_id, created_at); CHECK status in (used, refunded) and refunded_at iff refunded); `webhooks` (index merchant_id, CHECK https URL and non-empty event_types); `webhook_events` (unique `event_id` matching `^evt_[0-9a-f]{32}$`, index (merchant_id, created_at), CHECK known type); `webhook_deliveries` (unique (event_pk, webhook_id), indexes (webhook_id, created_at) and (merchant_id, created_at), partial due-index on next_attempt_at WHERE status in (pending, delivering), CHECKs on status, attempts >= 0 and delivered_at iff succeeded). No new `tx_id` or `slug` columns (existing unique indexes stay). Downgrade below 0007 refuses while any trial call, trial-enabled endpoint or webhook exists.
- **Not built in v2.12:** Sybil resistance beyond the per-IP limit and the daily cap (a fresh key is free to make); retention pruning of `webhook_events` / `trial_calls` (test events excepted, v2.12.1); per-delivery manual payload inspection in the dashboard.

## CONTRACT v2.12.1 — security fixes on prepaid, trials and webhooks (05 red-team pass on 4d39527)
No migration (main stays at 0007). Additive except where marked **behaviour change**.

- **Prepaid balance cap at deposit time (M1, behaviour change).** `prepaid_max_balance_sompi` (setting, default 10_000_000_000_000 sompi = 100 000 KAS) is the most one buyer key may hold at one merchant. It is checked at `POST /v1/prepaid/deposits/quote` as before and now again in `POST /v1/prepaid/deposits`, after the Redis nonce/tx locks and BEFORE `resolve_inputs`/`settle`: the `(merchant_id, payer_public_key)` row of `prepaid_balances` is created if missing (ON CONFLICT DO NOTHING) and locked `SELECT ... FOR UPDATE` for the rest of the deposit transaction, so deposits for one key serialize. The cap setting is read *after* that lock (and after overdue credit is expired), so a cap lowered while a deposit was queued is a 422 rather than a settled-then-DLQ 503. The cap is on `balance_sompi` plus any *in-flight* prepaid debit (a `prepaid_debits` row with `status = 'debited'` and `upstream_status_code` IS NULL: the amount is already subtracted from the balance, but a 5xx or unanswered upstream will refund it). An open refund hold still counts in `balance_sompi`; a paid refund or an expiry lowers it and frees room. Overdue credit is expired under that same row lock *before* the cap is checked (and again just before the credit is applied, so an expiry that matured during settle is not credited on top of). `balance + in-flight + credit > cap` -> **422 `prepaid_cap_exceeded`** (`{error, message}`), the transaction is never submitted and the payment locks are released (the quote's nonce stays unconsumed until it expires, so the same signed payment can be retried after a debit, a paid refund or an expiry lowers the balance). The credit is a conditional `UPDATE ... WHERE balance_sompi + credit + in-flight <= cap` (and applies the v2.13 expiry policy to `expires_at`); if it matches nothing (the cap moved under a deposit already on chain) nothing is credited or recorded, the settlement goes to `kasgate:deadletter:settlements` as `{prepaidDeposit, reason: "prepaid_cap_exceeded", creditSompi}` and the buyer gets 503 `service_unavailable` ("payment was accepted but could not be credited; contact support"). Debits for that key wait on the row lock while a deposit settles.
- **SSRF (L1).** IPv4-compatible `::/96`, site-local `fec0::/10` and SIIT IPv4-translated `0:0:0:0:ffff:0:0:0/96` (`::ffff:0:a.b.c.d`, RFC 2765) are refused outright by the upstream/webhook resolver guard (`is_forbidden_ip`) and by webhook URL validation (422). Webhook URL validation now uses the same rule as the resolver, so v4-mapped, 6to4, Teredo, NAT64 and SIIT literals of non-public IPv4 are refused at create/update too.
- **Webhook test-fire limits (L2, behaviour change).** `POST /v1/webhooks/{id}/test` is limited per merchant (across all its webhooks) by the Redis fixed-window limiter: setting `rl_webhook_test_per_minute` (default 10) -> 429 `rate_limited` (X402ErrorBody, `Retry-After`); 503 when the limiter is down and `rate_limit_fail_closed` (FastAPI `{detail}` body, same as other /v1/* limiter-down 503s). After each fire only the newest `webhook_test_events_kept` (default 20) finished (`succeeded`/`dead`) `webhook.test` events of that webhook are kept; older ones and their deliveries are deleted. Pending or in-flight test deliveries are never pruned.
- **Limiter 429 body (behaviour change).** Every rate-limit 429, including `/v1/*` (merchant create, auth challenge/verify, unpaid public prepaid/trial reads) and webhook test-fire, uses the same X402ErrorBody as `/p/*` (`error` = `rate_limited`). The earlier "/v1/* keeps FastAPI `{detail}` for 429" rule is withdrawn; 503 from a down limiter on `/v1/*` is still `{detail: "service temporarily unavailable"}`.
- **Secret rotation overlap (L3, behaviour change).** `POST /v1/webhooks/{id}/rotate-secret` keeps the replaced secret signing for `webhook_secret_overlap_seconds` (default 86 400; 0 disables). During the window every delivery's `X-KasGate-Signature` is `t=<unix>,v1=<hex new>,v1=<hex old>` (Stripe-style, current first); afterwards back to one `v1=`. Receivers must accept the delivery when ANY `v1=` verifies (the SDK's `verify_webhook_signature` does). Rotating again inside the window keeps only the secret being rotated out now as the previous one. `WebhookCreated` gains `previous_secret_expires_at` (ISO-8601 UTC, null on create or with a 0 overlap). Storage: the existing Fernet-encrypted `webhooks.secret_encrypted` holds either the bare secret or a strict JSON envelope `{v:1, current, previous, previous_until}`; `secret_prefix` is the new secret's.
- **Signature header parsing (L4).** Verifiers (gateway `verify_signature`, SDK `verify_webhook_signature`) accept `t=` only as 1-12 ASCII digits and `v1=` only as ASCII; anything else (e.g. `t=²`) is simply "not verified", never an exception.
- **Balance privacy (L7, behaviour change).** `GET /v1/prepaid/balance` is public for **`spendable_sompi` and `expires_at` only** (the 402 prepaid offer's `balanceUrl` points here: agents use `spendable_sompi`). `merchant_id`, `payer_address`, `balance_sompi`, `updated_at`, `deposited_sompi`, `debited_sompi`, `refunded_sompi`, `expired_sompi` and `refund_hold_sompi` are **null** unless the request carries both `X-KasGate-Balance-Timestamp: <unix seconds>` and `X-KasGate-Balance-Signature: <128 hex>`, a kaspa `sign_message` (Schnorr) signature by the key behind `payer_address` over
  ```
  KasGate
  Domain: <PUBLIC_BASE_URL netloc, lowercased>
  Purpose: kasgate:v1:prepaid-balance-read
  Address: <payer_address>
  Slug: <slug>
  Timestamp: <unix seconds>
  ```
  with the timestamp within ±300 s. Only one of the headers, a malformed value, a stale timestamp or a signature that does not verify -> **401 `invalid_balance_signature`** (`{error, message}`); no headers -> the public shape. Responses carry `Vary: X-KasGate-Balance-Timestamp, X-KasGate-Balance-Signature` and `Cache-Control: no-store`. The message authorises nothing else (its Purpose differs from every other KasGate text); a replay inside the window only repeats the read.

  **Unsigned `PrepaidBalanceRead` (no signature headers):** every field is present (strict schema); only `spendable_sompi` (string sompi) and `expires_at` (ISO datetime or null) are populated; all of `merchant_id`, `payer_address`, `balance_sompi`, `deposited_sompi`, `debited_sompi`, `updated_at`, `refunded_sompi`, `expired_sompi` and `refund_hold_sompi` are null.

  **Signed `PrepaidBalanceRead` (valid headers) and merchant `GET /v1/prepaid/balances`:** every field is populated: `merchant_id` (uuid), `payer_address`, `balance_sompi`, `deposited_sompi`, `debited_sompi`, `updated_at` (ISO datetime), `refunded_sompi`, `expired_sompi`, `refund_hold_sompi`, `spendable_sompi` (all sompi fields are strings), `expires_at` (ISO datetime or null).

  The buyer SDK signs every `prepaid_balance` read (optional fields still parse an unsigned or older payload) and the MCP `prepaid_balance` tool returns nulls if a gateway omits them. The public `spendable_sompi` plus on-chain deposits can still let an observer estimate leftover credit.

- **Refunds status privacy (behaviour change).** `GET /v1/prepaid/refunds/status` is buyer-signed with the **same headers** as the balance read (`X-KasGate-Balance-Timestamp`, `X-KasGate-Balance-Signature`) over the same message shape with Purpose `kasgate:v1:refunds-status-read` (not the balance Purpose; a signature for one cannot be reused for the other) and the same ±300 s window. Missing, malformed, stale or unverified signatures -> **401 `invalid_balance_signature`** (`{error, message}`). A valid signature returns the existing public `PrepaidRefundRead` list (amounts and statuses visible; `reason`, `last_error` and the claim still withheld). `POST /v1/prepaid/refunds/status` with a signed `status` challenge is unchanged and still returns the full rows. Responses carry `Vary: X-KasGate-Balance-Timestamp, X-KasGate-Balance-Signature` and `Cache-Control: no-store`. The buyer SDK signs every default `prepaid_refunds` GET; `prepaid_refunds(..., signed=True)` still uses the POST challenge. The MCP `prepaid_refunds` tool follows the SDK.
- **By design, not changed.**
  - L5: trial counters are per (endpoint, x-only key) and keys are free, so a key-rotating client can use up an endpoint's `trial_daily_cap` each day. The cap bounds the merchant's cost; the per-IP `rl_trial_calls_per_ip_per_hour` limit is the only Sybil brake.
  - L6: the price in a prepaid debit (or trial) challenge is fixed when it is issued. After a merchant raises a price, challenges minted earlier still debit the old price until they expire (`payment_max_age_seconds`). Merchants who need an instant cut-over should expect up to that window at the old price.
- **New settings:** `rl_webhook_test_per_minute` (10), `webhook_test_events_kept` (20), `webhook_secret_overlap_seconds` (86 400). **New error codes:** `prepaid_cap_exceeded` (422), `invalid_balance_signature` (401). **New headers:** `X-KasGate-Balance-Timestamp`, `X-KasGate-Balance-Signature`.

### v2.12.2 additions (05 privacy residuals, in-flight cap on quotes, orphan sweeper, single-use refunds-status signatures)

- **Unsigned deposit responses carry no balance.** `PrepaidDepositQuote` and `PrepaidDepositReceipt` (including the idempotent 200 replay) no longer have `balance_sompi` or any total that reveals it; the buyer reads it with the signed balance read. Quote: `{slug, merchant_id, payer_address, deposit_sompi, fee_sompi, credit_sompi, required, deposit_url}`. Receipt: `{deposit_id, tx_id, slug, merchant_id, payer_address, deposit_sompi, fee_sompi, credit_sompi, created_at}`. The buyer SDK models keep `balance_sompi` optional so an older gateway still parses.
- **`prepaid_cap_exceeded` is generic.** Quote and deposit alike answer 422 `{error: "prepaid_cap_exceeded", message: "deposit would exceed the prepaid balance cap; use a signed balance read for details"}`: no balance, headroom, credit or cap value (the cap is operator configuration and is not part of the public contract). The quote's cap check now counts in-flight debits like the deposit (one shared rule, `would_exceed_cap`), so a quote's answer matches what the deposit will enforce. The quote error used to be FastAPI's `{detail}`; it is now the standard `{error, message}` shape.
- **Refund challenge.** An omitted `amount_sompi` on a `request` challenge needs the buyer-signed balance-read headers (see Refund challenge in v2.13): omitted and unsigned -> 422 `refund_amount_required` (new code), explicit amounts need no signature. Error texts carry no figures. SDK `prepaid_refund_request(amount=None)` now signs the challenge request; an explicit amount sends no headers.
- **Accepted by design.** `spendable_sompi` is public, and a buyer's on-chain deposits to a merchant are public, so anyone who knows a buyer address can infer (spendable minus the sum of on-chain deposits) the part of the balance that is call-only credit or already spent. Quote and challenge status codes (201 vs 422/409) can also be used to probe headroom or the public spendable total by binary search. Both are accepted: the balance, credit and refundable totals themselves only come from signed reads, and the refundable cap is enforced at the signed refund POST.
- **Orphaned in-flight debits.** A prepaid debit whose upstream call never recorded a status (`status = 'debited'`, `upstream_status_code IS NULL`, e.g. the worker was killed after the debit) holds the buyer's money and, because in-flight debits count against the cap, cap headroom. The debit sweeper (`app/debit_sweeper.py`, started by the app lifespan) refunds each such row older than `PREPAID_DEBIT_ORPHAN_AGE_SECONDS` with the same refund as an upstream 5xx (`refund_prepaid_debit`: row -> `refunded`, amount and its failed-delivery-credit part back on the balance, no clamp). Each refund is ONE conditional `UPDATE ... WHERE status = 'debited' AND upstream_status_code IS NULL AND created_at < now() - age` on the database clock, so it is idempotent, safe on several replicas (a second sweeper matches nothing) and cannot refund a live request that finished or is younger than the age. Settings: `PREPAID_DEBIT_SWEEPER_ENABLED` (true), `PREPAID_DEBIT_SWEEPER_INTERVAL_SECONDS` (60), `PREPAID_DEBIT_ORPHAN_AGE_SECONDS` (900; must be >= 3 x `UPSTREAM_TIMEOUT_SECONDS` + 60, validated at startup), `PREPAID_DEBIT_SWEEPER_BATCH_SIZE` (100). No migration.
- **Refunds-status signatures are single use.** After `GET /v1/prepaid/refunds/status` verifies a signature the gateway does `SET kasgate:sigreplay:refunds-status:{sha256(lower-case signature hex)} NX EX ttl`, `ttl` = the time the signature could still verify (its timestamp + 300 s, at most 601 s). A replay inside that window is **401 `invalid_balance_signature`** (same shape as any bad signature); Redis unavailable -> **503 `service_unavailable`** (fail closed). The message format is unchanged. Clients must sign every call fresh (new timestamp; the SDK never reuses one). An invalid signature stores nothing. The balance-read signature is not single use.

## CONTRACT v2.13 — prepaid refunds and credit expiry (additive; supersedes "there is no withdrawal route" in v2.11)
Buyers can get unused prepaid credit back, and a merchant can make credit expire. KasGate still holds no keys and no coins: the deposit already paid the merchant on-chain, so a refund is an ordinary payment **from the merchant's own wallet to the depositing address**. No platform fee and no treasury output apply to refunds (returned money is never taxed). The on-chain payment rules for calls and deposits are unchanged (output 0 merchant, output 1 treasury, fee max(ceil(1% of amount), 0.2 KAS), 0.6 KAS minimum). Webhook `api_version` stays `2.12` (new event types only, same envelope).
- **Balance identity.** `balance = deposited - debited - refunded - expired` (DB CHECK, all totals >= 0). `refund_hold_sompi` is the part of the balance set aside by an open refund request (`0 <= hold <= balance`, DB CHECK). **Spendable** = `balance - hold`, and 0 once `expires_at` has passed. Debit challenges, debits (`/p` with `X-KasGate-Prepaid`) and refund requests use spendable credit only (the conditional debit UPDATE checks both the hold and `expires_at > now()`). `GET /v1/prepaid/balance` and `GET /v1/prepaid/balances` add `refunded_sompi, expired_sompi, refund_hold_sompi, spendable_sompi, expires_at` (unsigned public read: only `spendable_sompi` and `expires_at` are populated, everything else including `balance_sompi` and `updated_at` is null; signed public read and merchant `GET /v1/prepaid/balances` fill every field).
- **Refund challenge.** `POST /v1/prepaid/refunds/challenge` (public, unpaid rate limit; strict body `{slug, payer_address, action: "request"|"cancel"|"status" = "request", amount_sompi?: int, refund_id?: uuid}`). `request`: `amount_sompi` omitted = all *refundable* credit, derived **only for a request that carries the buyer-signed balance-read headers** (`X-KasGate-Balance-Timestamp`, `X-KasGate-Balance-Signature`, Purpose `kasgate:v1:prepaid-balance-read`, see v2.12.1; a bad signature is 401 `invalid_balance_signature`); omitted and unsigned -> 422 `refund_amount_required`; the amount must be >= `MIN_OUTPUT_SOMPI` (0.2 KAS: a smaller payout output is not standard under storage mass) -> else 422 `refund_too_small`; more than the public `spendable_sompi` -> 409 `insufficient_balance`; (the refundable cap itself, which excludes call-only credit, is enforced when the signed request is submitted to `POST /v1/prepaid/refunds`: 409 `insufficient_balance`; the unsigned challenge never reveals or probes it); these error texts are generic and carry no balance, credit or refundable figure; an open refund already exists for this balance -> 409 `refund_already_open`. `cancel`: `refund_id` names this key's open refund (else 404 `refund_not_found`); not cancellable (claimed `paying` and the claim has not lapsed, `payout_submitted`, or any attempted payout still `pending`) -> 409 `refund_not_cancellable` with the reason. `status`: neither field (amount in the text is `0`); 404 when the key has no balance there. -> 201 `{nonce, message, action, slug, merchant_id, payer_address, amount_sompi ("0" for status), refund_id, expires_at}`, stored as `kasgate:prepaid:refund:challenge:{nonce}` EX `payment_max_age_seconds`. Message (sign with kaspa `sign_message`, the depositing P2PK key; its Purpose is unique, so no debit, trial, payer proof or login signature can stand in for it):
  ```
  KasGate
  Domain: {netloc of PUBLIC_BASE_URL}
  Purpose: kasgate:v1:prepaid-refund
  Action: {request|cancel|status}
  Address: {payer_address}
  Merchant: {merchant_id}
  Amount: {amount_sompi, 0 for status}
  Refund: {refund_id or -}
  Nonce: {nonce}
  Expires: {expires_at ISO-8601}
  ```
- **Open / cancel.** `POST /v1/prepaid/refunds` `{nonce, signature}` -> 201 PrepaidRefundRead (status `requested`). `POST /v1/prepaid/refunds/{id}/cancel` `{nonce, signature}` -> 200 (status `cancelled`, hold released). Both are rate limited per client IP (`RL_PREPAID_REFUND_PER_MINUTE`, default 30; 429 `rate_limited`). Order: load challenge (unknown/expired -> 410 `challenge_expired`) -> action matches (else 400) -> for cancel, the challenge's refund matches the path (else 400 `invalid_signature`, **checked before the nonce lock, so it does not burn the challenge**) -> Schnorr signature by the stored key over the rebuilt text (else 400 `invalid_signature`) -> `SET kasgate:prepaid:refund:noncelock:{nonce} NX` (held -> 409 `challenge_replayed`) -> ONE transaction: conditional `UPDATE prepaid_balances SET refund_hold += amount WHERE balance - hold >= amount AND not expired` + insert refund (unique `request_nonce`; partial unique index = one open refund per balance, so racing requests yield one 201 and one 409) + `prepaid.refund.requested` event -> consume the challenge. **Nothing is debited at request time.** The cancel UPDATE is conditional: `status = 'requested'` (or `paying` whose claim lapsed: `claimed_at` older than `PREPAID_REFUND_CLAIM_TTL_SECONDS` or `first_claimed_at` older than `PREPAID_REFUND_CLAIM_MAX_SECONDS`) AND NOT EXISTS a `pending` row in `prepaid_refund_payouts`.
  - **Cancel of a refund the merchant ever claimed** (`first_claimed_at` set; it is never cleared). After the signature check and BEFORE the nonce lock, the gateway asks the node (`engine.find_refund_payouts(payout_address, amount_sompi, refund_id, min_daa_score=first_claimed_daa_score)`): mempool entries received by the payout address that carry this refund's payload (any amount; `payload_seen`), and accepted UTXOs to it of exactly `amount_sompi` (not coinbase; payload not readable there) whose `blockDaaScore` is greater than the virtual DAA stored at the first claim (`first_claimed_daa_score`; outputs already accepted then are ignored; if the node could not be asked at claim time the score is null and this filter is skipped). Transactions it already knows (any attempt, any KasGate settlement or deposit) are skipped. Anything new is recorded as a payout attempt with method `scan` (refund -> `payout_submitted`, re-checked by the worker like any attempt; at most `PREPAID_PAYOUT_MAX_PENDING_ATTEMPTS` new `scan` attempts are recorded per cancel, and they do not count toward the merchant's tx_id cap) and the cancel is refused with 409 `refund_not_cancellable` naming the tx ids. If the node cannot be asked -> 503 `service_unavailable`. Neither burns the challenge. A UTXO of exactly the amount accepted after the claim that is not this payout (rare) blocks the cancel until that attempt is confirmed invalid, proven by the merchant, or abandoned after `PREPAID_PAYOUT_ATTEMPT_MAX_SECONDS`.
  - **Cooldown hold.** Such a cancel (ever claimed) does NOT release the hold: the refund is `cancelled` with `hold_until = now + PREPAID_REFUND_CANCEL_COOLDOWN_SECONDS` (1800; 0 = release at once) and the amount stays in `refund_hold_sompi` (not spendable, not expirable) until the ledger worker releases it after `hold_until` **and no attempt for this refund is still pending**. A payout posted inside the cooldown keeps the hold until that attempt is confirmed (debited in full from the hold, `late_paid_from = cancelled`, `shortfall_sompi = 0`) or resolved invalid/abandoned. A cancel of a never-claimed refund releases the hold at once (`hold_until` null): there is no scan and no cooldown.
- **Status.** `GET /v1/prepaid/refunds/status?slug=&payer_address=&limit<=50` -> this key's refunds at that merchant, newest first, **buyer-signed** with `X-KasGate-Balance-Timestamp` + `X-KasGate-Balance-Signature` over Purpose `kasgate:v1:refunds-status-read` (same scheme and ±300 s window as the balance read; unsigned or invalid -> **401 `invalid_balance_signature`**; each signature is single use, see v2.12.2; rate limited). The list still has `reason` and `last_error` **withheld (null)** and **the claim hidden**: `paying` reads as `requested` and `claimed_at`, `first_claimed_at`, `claim_expires_at` are null, so nobody can time a cancel to the moment a claim lapses. `POST /v1/prepaid/refunds/status` `{nonce, signature}` of a `status` challenge (single use, `RL_PREPAID_REFUND_PER_MINUTE`) -> the same rows (up to 50) WITH the merchant's reasons, payout errors and the claim details.
- **PrepaidRefundRead** `{id, merchant_id, payer_address, amount_sompi, status, tx_id, reason, last_error, created_at, updated_at, claimed_at, first_claimed_at, hold_until, claim_expires_at, payout_submitted_at, paid_at, resolved_at, late_paid_from, shortfall_sompi, payout_address, payout_payload_hex, payout_payload}`. States:
  - `requested` -> `paying` (merchant claim) -> `payout_submitted` (attempt recorded) -> `paid`;
  - `requested | paying` -> `rejected` (merchant) or `cancelled` (buyer, see above);
  - `payout_submitted` -> `requested` (**reverted**: every attempt proven invalid, an attempt abandoned, or no attempt confirmed within `PREPAID_PAYOUT_PENDING_MAX_SECONDS`), with `prepaid.refund.payout_reverted`;
  - `cancelled | rejected` -> `paid` with `late_paid_from` set (**late payout backstop**, below).
  `tx_id` is the latest attempt while `payout_submitted` and the confirmed payout once `paid`. `claim_expires_at` (computed, only while `paying`) = min(`claimed_at` + `PREPAID_REFUND_CLAIM_TTL_SECONDS`, `first_claimed_at` + `PREPAID_REFUND_CLAIM_MAX_SECONDS`). `hold_until`: see cooldown hold. `payout_address` = the depositing address; `payout_payload` = `kasgate:v1:refund:<refund id hex>` (text), `payout_payload_hex` = its hex.
- **Merchant [Bearer].**
  - `GET /v1/prepaid/refunds?status=&limit<=200&offset` (newest first; unknown status -> 422 `invalid_status`).
  - `POST /v1/prepaid/refunds/{id}/claim` -> 200 `paying` (`claimed_at` = now, `first_claimed_at` and `first_claimed_daa_score` set only on the first claim — a null score from a node outage stays null forever, `claim_expires_at` returned) from `requested` or `paying` (renews the claim); else 409 `refund_not_claimable`. **Call it before broadcasting** (e.g. right before KasWare `sendKaspa`) and broadcast only well before `claim_expires_at`; renew first if needed. From then on the buyer cannot cancel. A claim lapses after `PREPAID_REFUND_CLAIM_TTL_SECONDS` (900) without a payout, and renewals are refused (409 `refund_not_claimable`, "claim window used up") once `first_claimed_at` is older than `PREPAID_REFUND_CLAIM_MAX_SECONDS` (3600); the merchant can still pay and post the payout, or reject. `first_claimed_at` (and the DAA) survive a payout revert, so after the window a reverted refund cannot be claimed again (pay unclaimed, or reject); the scan and cooldown still apply. A lapsed claim is not a free cancel: see "Cancel of a refund the merchant ever claimed". The gateway-broadcast `{transaction}` mode is the safest flow (recorded before broadcast, no claim needed).
  - `POST /v1/prepaid/refunds/{id}/reject` `{reason: 1..300 chars}` -> 200 `rejected`, hold released, only from `requested`/`paying` with no pending attempt (else 409 `refund_not_rejectable`).
  - `GET /v1/prepaid/refunds/{id}/payouts` -> PrepaidRefundPayoutRead[] oldest first `{id, refund_id, tx_id, method: tx_id|transaction|scan, status: pending|confirmed|invalid|duplicate|abandoned, payload_verified, check_count, last_error, next_check_at, confirmed_at, resolved_at, created_at}`.
  - `GET /v1/prepaid/ledger?limit&offset` -> PrepaidLedgerEntryRead `{id, payer_address, kind: refund|expiry, direction, amount_sompi, balance_after_sompi, tx_id, refund_id, note, created_at}`.
  Another merchant's refund is 404.
- **Payout.** `POST /v1/prepaid/refunds/{id}/payout` with EXACTLY one of `{tx_id}` or `{transaction}`. **Both must carry the payload `kasgate:v1:refund:<refund id hex>`** and an output paying the buyer address **exactly** `amount_sompi` (any position; change back to the merchant is fine). The payload is what binds a transaction to one refund: a buyer's own self-transfer or another merchant's payout of the same amount to the same buyer cannot be claimed.
  - **Recorded first.** The attempt is stored in `prepaid_refund_payouts` (unique `tx_id`) and an open refund is moved to `payout_submitted` (tx_id = this attempt) in ONE transaction **before** the node is asked (tx_id mode) or the transaction is broadcast (transaction mode). A tx_id already attempted for another refund -> 409 `payout_replayed`. Re-posting one of this refund's tx_ids reuses its attempt; a **corrected tx_id is a new attempt and both stay on record and are re-checked**. At most `PREPAID_PAYOUT_MAX_PENDING_ATTEMPTS` (3) pending `{tx_id}` attempts of one refund; a new bare tx_id beyond that -> 409 `too_many_attempts`. A signed `{transaction}` (checked locally) and a `scan` attempt do not count toward this cap and are never refused by it. An `abandoned` attempt is **never revived by `{tx_id}`** (409 `payout_abandoned`); only a `{transaction}` proof may revive an abandoned or invalid attempt, and it keeps its original `created_at` (the abandonment clock never restarts). `POST /payout` is rate limited **per merchant** (`RL_REFUND_PAYOUT_PER_MERCHANT_PER_MINUTE`, 20; 429 `rate_limited`).
  - `{tx_id}`: a payment the merchant broadcast. KasWare: `kasware.sendKaspa(payout_address, amount_sompi, {payload: payout_payload})` (KasWare hex-encodes the UTF-8 string, which gives exactly these payload bytes; it resolves to the signed transaction JSON, whose `id` is the tx_id). A KasGate settlement or prepaid deposit txId -> 422 `invalid_payout`. `engine.verify_payout(tx_id, payout_address, amount_sompi, refund_id, payload_checked=)` reads the sink hash, then the mempool entries received by the buyer address (whole transaction: outputs AND payload), then polls the virtual chain until accepted (UTXO index once as fallback). A transaction seen only in the UTXO index (accepted and out of the mempool) counts only if its payload was seen earlier (`payload_verified`); otherwise it stays pending with `payload_unverified` and the merchant should post the signed transaction JSON as `{transaction}` (KasWare's `sendKaspa` return value), which proves the payload locally. Allowed in tx_id mode for a `cancelled`/`rejected` refund too (late payout, below). Same tx_id on a `paid` refund -> 200 (idempotent); another tx_id -> 409 `refund_closed`.
  - `{transaction}`: a merchant-signed kaspa Transaction JSON (<= MAX_RAW_TX_CHARS) that the gateway broadcasts; only for open refunds (else 409 `refund_closed`). `engine.payout_tx_id(...)` checks payload and outputs locally and computes the id, the attempt is recorded, then `engine.submit_payout(...)` broadcasts. Local check failure -> 422 `invalid_payout`; node refusal -> 422 `tx_rejected` (attempt `invalid`, refund back to `requested` unless another attempt is pending; re-posting the same transaction retries it); node unreachable -> **202** (the broadcast may have happened: kept `pending` and re-checked).
  - **Acceptance in every mode.** A payout is marked paid only once the virtual chain accepts it, also under `settlement_mode=mempool` (a mempool sighting with the right payload is recorded as `payload_verified` and confirmed later).
  - Accepted -> **200 `paid`**: in ONE transaction the attempt becomes `confirmed`, the refund `paid`, `balance` and `refund_hold` drop by the amount, `refunded_sompi` grows, a `prepaid_ledger_entries` row (kind `refund`, the payout `tx_id`, unique `refund_id`) is written and `prepaid.refund.paid` is queued. Not confirmed yet -> **202 `payout_submitted`** (`last_error` says why). Definite wrong payout (wrong amount/address/payload, `wrong_network`) -> 422 `invalid_payout`; the attempt is `invalid` and the refund goes back to `requested` only if no other attempt is pending.
  - **Ledger worker** (`LEDGER_POLL_INTERVAL_SECONDS`, 30): re-checks every `pending` attempt that is due (`next_check_at`), **including attempts of refunds that were reverted, cancelled or rejected meanwhile**. Only `invalid_payout`/`wrong_network` resolves an attempt as `invalid`. Not visible / not accepted / payload not proven: re-checked after an **age-based backoff** = attempt age x `PREPAID_PAYOUT_UNSEEN_BACKOFF_FRACTION` (0.1), capped at `PREPAID_PAYOUT_BACKOFF_MAX_SECONDS` (a fresh attempt at once, a 1 h old one after 6 min, a day-old one every 30 min); when the refund has been `payout_submitted` longer than `PREPAID_PAYOUT_PENDING_MAX_SECONDS` (86400) it reverts to `requested` (hold kept, merchant may pay again) but its attempts stay pending; an attempt older than `PREPAID_PAYOUT_ATTEMPT_MAX_SECONDS` (604800) is `abandoned`. Any other error (node outage, malformed node reply) never reverts: the attempt is retried with backoff `PREPAID_PAYOUT_BACKOFF_BASE_SECONDS * 2^n` capped at `PREPAID_PAYOUT_BACKOFF_MAX_SECONDS` (30 s .. 1800 s). An attempt that confirms after another one already paid the refund is `duplicate` (the merchant paid twice; the ledger moves once).
  - **Late payout backstop.** If an attempt confirms for a refund that is already `cancelled` or `rejected`, the coins reached the buyer anyway: the refund becomes `paid` with `late_paid_from`, the balance is re-debited by up to the amount (a refund still in its cooldown hold is debited in full from that hold; otherwise a newer open refund of the same balance that is **not being paid** is closed as `rejected` with a reason so its hold can be taken; a newer refund that is `payout_submitted`, has any pending attempt, or is `paying` with a claim that has not lapsed is **never** closed: the difference is recorded as shortfall instead and the merchant decides), `shortfall_sompi` records what could not be debited, a ledger row (amount may be 0) and `prepaid.refund.paid` (with `late_paid_from`, `shortfall_sompi`) are written. The credit never stays spendable or refundable twice.
- **Credit expiry.** `PATCH /v1/merchants/me` `{display_name?, prepaid_expiry_days?: 1..3650 | null}` sets the merchant default (null = never; MerchantRead gains `prepaid_expiry_days`). Endpoints gain `prepaid_expiry_days` (create/update/read; null = use the merchant default). The policy is applied **at deposit time** through the endpoint used: `expires_at = max(existing, now + days)` (each deposit extends). Never retroactive: credit deposited while the policy was "never" (`expires_at IS NULL` with spendable credit) stays non-expiring when a later deposit lands under a policy; a "never" policy deposit clears the expiry. Before a deposit is credited, overdue credit on that balance is expired in the same transaction. The ledger worker sweeps due balances (`FOR UPDATE SKIP LOCKED`, `LEDGER_BATCH_SIZE`): the spendable part (balance minus any open refund hold, which stays payable) moves to `expired_sompi`, with a ledger row (kind `expiry`) and `prepaid.credit.expired`. Expired credit stops paying calls immediately, even before the sweep.
- **Webhook events** (data fields): `prepaid.refund.requested|paid|rejected|cancelled` `{refund_id, payer_address, amount_sompi, status, tx_id, reason, late_paid_from, shortfall_sompi, hold_until, balance_sompi}` (+ `endpoint_slug` on requested; `hold_until` set on a cancel with a cooldown hold); `prepaid.refund.payout_reverted` `{refund_id, payer_address, amount_sompi, status: "requested", tx_id: null, reason, late_paid_from, shortfall_sompi, hold_until, pending_tx_ids: comma-separated attempts still re-checked | null, error}` (one event per revert); `prepaid.credit.expired` `{ledger_entry_id, payer_address, expired_sompi, balance_sompi, refund_hold_sompi, expired_at}`. Other event ids are `event_id_for(type, refund id | ledger entry id)`, so each fires once.
- **Error codes** (all in the `X402ErrorBody.error` vocabulary): `invalid_payer`, `invalid_signature`, `invalid_cursor`, `invalid_status`, `challenge_expired`, `challenge_replayed`, `refund_too_small`, `refund_amount_required`, `refund_already_open`, `refund_not_found`, `refund_not_cancellable`, `refund_not_claimable`, `refund_not_rejectable`, `refund_closed`, `invalid_payout`, `payout_replayed`, `payout_abandoned`, `too_many_attempts`, plus the shared `insufficient_balance`, `endpoint_not_found`, `wrong_network`, `tx_rejected`, `rate_limited`, `service_unavailable`.
- **Client IP behind a proxy.** Every per-IP rate limit (auth challenge/verify, merchant create, unpaid `/p`, trial calls, prepaid/refund challenge, status and balance reads, refund writes) uses `client_ip` as follows. The **web app** (server-side calls to the gateway) forwards at most one client IP in `X-Forwarded-For`: the `TRUSTED_PROXY_HOPS`-th entry from the right of the incoming `X-Forwarded-For` chain (`TRUSTED_PROXY_HOPS` is a web-app setting, default `0` = do not forward; entries further left were supplied by the client and are ignored). The **gateway** honours `X-Forwarded-For` only when the TCP peer is in `TRUSTED_PROXY_IPS` (JSON list of IPs/CIDRs, default `[]` = off). When the peer is trusted, it walks the header from the right and skips hops that are themselves in `TRUSTED_PROXY_IPS`, so the client is the right-most hop that is not a trusted proxy (or the left-most hop if every hop is trusted). `X-Forwarded-For` from any other peer is ignored, so a buyer cannot pick their own rate-limit bucket. **List only the fixed IP of your own reverse proxy or of the web app** (e.g. that container's static address); never a whole Docker bridge or host network range: every client whose connection arrives from such a range (with Docker port publishing, often all host traffic) could then choose its own rate-limit bucket. Listing the Next.js server takes effect only when the web app actually forwards an IP (`TRUSTED_PROXY_HOPS` > 0 and a usable hop); with the default `0` the gateway sees the web app's own address.
- **Storage (Alembic 0008_prepaid_refunds).** `merchants.prepaid_expiry_days`, `endpoints.prepaid_expiry_days` (nullable, CHECK 1..3650); `prepaid_balances` + `refunded_sompi, expired_sompi, refund_hold_sompi` (default 0), `expires_at` (partial index WHERE NOT NULL), new identity/hold CHECKs; `prepaid_refunds` (+ `claimed_at`, `first_claimed_at`, `first_claimed_daa_score`, `hold_until`, `late_paid_from`, `shortfall_sompi`; unique index on `tx_id`, partial index on `hold_until` WHERE NOT NULL, unique `request_nonce`, (merchant_id, status, created_at), partial unique balance_id WHERE status IN (requested, paying, payout_submitted); CHECKs: amount > 0, known status, hex tx_id/nonce/key, tx_id iff payout_submitted|paid, payout_submitted_at iff payout_submitted, paid_at iff paid, resolved_at iff closed, paying has claimed_at, claimed_at implies first_claimed_at, first_claimed_daa_score is null or (>= 0 and first_claimed_at is set), hold_until only on cancelled, late_paid_from in (cancelled, rejected) and only on paid, 0 <= shortfall <= amount and only when late); `prepaid_refund_payouts` (unique index on `tx_id`, index on `refund_id`, partial index next_check_at WHERE pending; CHECKs: hex tx_id, known status/method (tx_id, transaction, scan), counts >= 0, resolved_at iff not pending, confirmed_at iff confirmed|duplicate); `prepaid_ledger_entries` (index on `tx_id`, balance_id, (merchant_id, created_at), unique refund_id; CHECKs on kind, direction, amount > 0 except a 0 sompi late-refund row, hex tx_id, refund rows carry refund_id + tx_id); webhook event-type CHECK extended (six v2.13 types). Downgrade below 0008 refuses while any refund, payout attempt, ledger entry, expiry policy, non-zero refund/expiry total or refund/expiry webhook event exists; it also works from the first draft of 0008 (15d7bd4). **0008 was revised in place before reaching main** (same revision id). A database migrated with an earlier draft (15d7bd4, 706855a, or 9c13ae2) is detected (`app/schema_guard.py`: `prepaid_refunds` exists but `prepaid_refund_payouts` or `first_claimed_at`/`first_claimed_daa_score`/`hold_until`/`claimed_at`/`late_paid_from` is missing): `alembic upgrade`/`stamp` to 0008 or later and the gateway's startup both stop with a message telling the operator to `alembic downgrade 0007_trials_webhooks && alembic upgrade head` (see RUNBOOK).
- **SDK / MCP.** `KasGateClient.prepaid_refund_request(gateway, slug, amount_sompi=None)`, `prepaid_refund_cancel(gateway, slug, refund_id)`, `prepaid_refunds(gateway, slug, *, signed=False)` (+ sync wrappers; `signed=True` signs a `status` challenge and returns reasons); the SDK rebuilds the refund text and refuses to sign another payer, endpoint, action, refund, amount (or more than the reported spendable credit, or a non-zero status amount) or an expired challenge. MCP tools `prepaid_refund_request`, `prepaid_refund_cancel`, `prepaid_refunds(slug, include_reasons=false)` (reports `claim_expires_at` and `hold_until` too); `prepaid_balance` reports the new fields. SDK `PrepaidRefund` gains `first_claimed_at`, `claim_expires_at`, `hold_until`. Refund requests never touch the MCP session budget.
- **Limits.** A payout whose payload was never seen by the gateway (it left the mempool before the merchant posted its tx_id) cannot be confirmed by `tx_id` alone: post the signed transaction JSON as `{transaction}` (kaspa SDK `Transaction.to_dict()` form; KasWare's `sendKaspa` return value works only where it parses as that form, which this branch has not verified against a live wallet; if it does not, the gateway answers 422 `invalid_payout` and the refund stays pending until `PREPAID_PAYOUT_ATTEMPT_MAX_SECONDS`). Re-posting an already-broadcast transaction is safe (the node treats it as a duplicate). A wallet that cannot set a payload cannot pay by `tx_id`; build and sign the transaction with the payload (kaspa SDK) and post it as `{transaction}`. A refund amount below 0.2 KAS cannot be requested (spend it on calls instead). Expiry is per balance, not per deposit bucket. The remaining shortfall risk is a `tx_id` payout the gateway never saw in time to keep the credit held:
  - the merchant **never claimed** (API users who post a tx_id directly get no pre-cancel scan and no cooldown, so a cancel between broadcast and post releases the credit at once); or
  - they claimed, then broadcast **after** both the claim window and the cooldown had ended, and the payout was not visible to the node when the buyer cancelled; or
  - the payout was **accepted at or before `first_claimed_daa_score`** (broadcast before or at the first claim): the pre-cancel UTXO scan ignores it, so after a cancel and the cooldown the credit can be released. If the node could not be asked at the first claim, `first_claimed_daa_score` is null and stays null (a renewal never backfills it), and this UTXO filter is skipped.
  Such a payout is still recorded late with a shortfall, which is between the merchant and the buyer. **Claim before broadcasting** (the dashboard UI flow already does this: claim, then KasWare `sendKaspa`), broadcast well before `claim_expires_at`, or use `{transaction}` mode (recorded before broadcast, no claim needed). A payout posted inside the cooldown no longer has this risk: the hold stays until the attempt is resolved.

## CONTRACT v2.14 — failed-delivery auto-credit (additive, after v2.13)
Depends on CONTRACT v2.13 (PR #1, Alembic `0008_prepaid_refunds`) and must be read with it; this branch merges #1 and must be merged after it. Migration `0009_failed_delivery_credits` follows 0008 and cannot be applied first. The on-chain payment rules are unchanged (output 0 merchant, output 1 treasury, fee max(ceil(1% of amount), 0.2 KAS), 0.6 KAS minimum). Webhook `api_version` stays `2.12` (new event types only, same envelope).

When a settled payment's last upstream delivery **failed** in a creditable way and redelivery is closed, the gateway credits the merchant share (`merchant_amount_sompi`, output 0) to the payer key's prepaid balance with that merchant (`kasgate-prepaid-v1`), clamped to `PREPAID_MAX_BALANCE_SOMPI`. This happens at most once per `tx_id`. The on-chain payment and the platform fee (output 1) are not reversed. Failed-delivery credit is **call-only and non-refundable**. k402 `kaspa-utxo` payments, non-P2PK payers and prepaid deposits are never credited. A credited settlement is no longer redeliverable (409 `payment_replayed`).
- **Delivery outcome (explicit, per settlement).** `settlements.delivery_outcome` is written `pending` in the same transaction as the settlement (and again when a redelivery is claimed), before the upstream call, then set to `delivered` (any upstream status below 500, except a Cloudflare challenge or edge block page: a response with `cf-mitigated: challenge`, or the narrow block-page match above, is recorded as `connect_error` with no status) or `failed` with `delivery_failure` = `upstream_5xx` | `connect_error` | `timeout` | `oversized`; `credited` once credited. Only `failed` is ever credited; NULL (settled before 0009) or `pending` (the outcome write was lost, or the process died mid-call) is **never** a credit. A failed outcome write is logged at ERROR and its JSON pushed to the Redis list `kasgate:deadletter:delivery-outcomes` (alert on it like `kasgate:deadletter:settlements`); the buyer still gets the upstream's answer. If a settlement is still `pending` after `REDELIVERY_WINDOW_SECONDS + ceil(UPSTREAM_TIMEOUT_SECONDS) + FAILED_DELIVERY_CREDIT_GRACE_SECONDS` (same horizon as the credit sweep, compared on the database clock, inside the lookback), the ledger worker logs ERROR once (`delivery outcome still pending after the redelivery window`) and stamps `pending_alerted_at`. That is the alert; the row is not credited. Operators reconcile `delivery_outcome` by hand.
- **What is creditable.** `upstream_5xx` and `connect_error` always (while the policy is on); `timeout` unless the merchant excludes timeouts (`credit_timeouts=false`). Never `oversized` (the upstream answered; the gateway refused to relay it, 502 `upstream_response_too_large`) and never any known status below 500.
- **Policy stamped at settle time.** The merchant policy in force when the call settles is stamped on the settlement (`failed_delivery_credit_policy` = `errors` | `errors_and_timeouts`, NULL = opted out). A later toggle never adds or drops credit for calls already paid.
- **When.** `attempts_exhausted`: `delivery_attempts >= REDELIVERY_MAX_ATTEMPTS`, or `REDELIVERY_WINDOW_SECONDS=0`. Credited inline; the failing response (the relayed 5xx, or 502 `upstream_error`) carries `X-KasGate-Credit: Base64(JSON{creditId, kind, txId, merchantId, creditSompi, balanceSompi, reason, shortfallSompi?})` when `creditSompi > 0`. `creditId` is the `prepaid_ledger_entries.id`, the same value as `credit_id` on each item of signed `POST /v1/prepaid/credits/status`. The header is in `PAYMENT_HEADERS` (stripped both ways, so an upstream cannot forge it) and exposed via CORS. `window_expired`: `settled_at + REDELIVERY_WINDOW_SECONDS + ceil(UPSTREAM_TIMEOUT_SECONDS) + FAILED_DELIVERY_CREDIT_GRACE_SECONDS <= now()` (grace default 30 s; the wait is derived from the configured upstream timeout, so one in-flight attempt always finishes first). Credited by the ledger worker's sweep (`FAILED_DELIVERY_CREDIT_LOOKBACK_SECONDS`, default 7 days, batch `LEDGER_BATCH_SIZE`). The sweep and the redelivery claim both compare against the **database clock** (`now()`).
- **Balance identity** (supersedes v2.13): `balance = deposited + credited - debited - refunded - expired` (DB CHECK; `credited_sompi >= 0`). `credit_balance_sompi` is the unspent call-only credit: `0 <= credit_balance_sompi <= LEAST(credited_sompi, balance - refund_hold)` (DB CHECK).
- **Call-only, non-refundable.** Prepaid debits spend `credit_balance_sompi` **first**, then deposited sompi (`prepaid_debits.credit_sompi` records the split; a restored debit gives the credit part back to `credit_balance_sompi`). `refundable = max(0, balance - refund_hold - credit_balance)` = deposited and unspent only (`refund_hold` includes both an open refund and a v2.13 cancel cooldown until the ledger worker releases it). The result is never negative. A refund request (v2.13) may take at most `refundable` (default amount = `refundable`; above it 409 `insufficient_balance`, below the minimum output 422 `refund_too_small`), so the refund hold never covers credit and credit still pays calls while a refund is open. A late payout of a cancelled/rejected refund (v2.13) re-debits deposited sompi first and only then credit (the coins already reached the buyer). Expiry drops the unspent credit with the rest of the spendable balance. `GET /v1/prepaid/balance(s)` add `credited_sompi`, `credit_balance_sompi` and `refundable_sompi`. The unsigned `POST /v1/prepaid/refunds/challenge` does not: `spendable_sompi` and `refundable_sompi` are omitted so unspent call-only credit cannot be derived from the unauthenticated response (`amount_sompi` is still the amount to sign, defaulting to refundable).
- **Cap.** A credit never lifts the balance above `PREPAID_MAX_BALANCE_SOMPI`, counting in-flight prepaid debits (`status = 'debited' AND upstream_status_code IS NULL`) exactly as a deposit does: `credit = min(share, max(0, cap - balance - in_flight))`, `shortfall = share - credit`. The ledger row keeps `shortfall_sompi` (a fully clamped credit is a row with `amount_sompi = 0`, `shortfall_sompi > 0`, and still closes the settlement as `credited`). Each shortfall fires a signed `prepaid.credit.failed_delivery_shortfall` webhook.
- **Expiry.** A credit extends the balance expiry like a deposit, using the v2.13 policy **in force at credit time**, never retroactively: `expires_at = max(current expires_at, now + policy days)`; a later existing expiry is never shortened; credit promised "never" stays non-expiring; a "never" policy credit clears the expiry. Overdue credit on that balance is expired first, in the same transaction.
- **Merchant policy (opt-out, merchant-level only).** Default on, timeouts included. `GET /v1/prepaid/failed-delivery-policy` [Bearer] -> `{enabled, credit_timeouts, enabled_at, disabled_at}`. `PUT` with `{enabled?, credit_timeouts?}` (at least one) changes it for calls settled from then on. No per-endpoint override (out of scope).
- **Merchant list.** `GET /v1/prepaid/credits?slug=&payer_address=&tx_id=&limit<=200&offset` [Bearer] -> list[PrepaidCreditRead] `{id, kind, tx_id, settlement_id, endpoint_id, slug, payer_address, payment_scheme, amount_sompi, fee_sompi, credit_sompi, shortfall_sompi, balance_after_sompi, reason, delivery_failure, upstream_status_code (>= 500 or null), delivery_attempts, settled_at, created_at}`, newest first. `GET /v1/prepaid/ledger` lists these rows too (with `settlement_id`, `slug`, `credit_reason`, `shortfall_sompi`).
- **Buyer view.** `POST /v1/prepaid/credits/challenge` (public, unpaid rate limit; strict body `{slug, payer_address}`) -> 201 `{nonce, message, action: "credits", slug, merchant_id, payer_address, amount_sompi: "0", refund_id: null, expires_at}`. The challenge is stored in the same Redis key as a refund challenge (`kasgate:prepaid:refund:challenge:{nonce}`, EX `payment_max_age_seconds`) and uses the same message layout and Purpose (`kasgate:v1:prepaid-refund`); `Action: credits`, `Amount: 0`, `Refund: -`. The unsigned challenge does not include `spendable_sompi` or `refundable_sompi`; the signed status body is the only source for those values. A missing balance is still a valid challenge (the status reply is zeros and an empty list). `POST /v1/prepaid/credits/status` `{nonce, signature, before?, limit?}` (single use — **each page needs a fresh challenge**, `RL_PREPAID_REFUND_PER_MINUTE`, same claim/consume path, key binding and action check as refunds/status). `limit` defaults to 10, max 100 (else 422). `before` is the opaque `next_cursor` from a previous page (keyset over `(created_at, id)` newest first, bound to this merchant and depositing key). The cursor is unsigned base64url of `v1|{created_at}|{credit_id}|{merchant_id}|{public_key}`: it is tamper-evident by that binding (a forged cursor only moves the window over this signer's own rows, or is 400 `invalid_cursor`), not a secret — do not treat it as one in logs. `created_at` on each credit row is the database clock (`now()`), not the app clock. -> 200 `BuyerCreditStatus` `{merchant_id, credited_sompi, credit_balance_sompi, refundable_sompi, credit_count, credits: [{credit_id, tx_id, slug, credit_sompi, shortfall_sompi, reason, created_at}], next_cursor}`. `credit_id` is the ledger entry UUID (the same value as `creditId` on `X-KasGate-Credit`). `credit_count` is the total, not the page size. `next_cursor` is a string, or null when there are no more pages. A malformed `before`, or one issued for another buyer or merchant, including a timestamp that overflows UTC conversion, is 400 `invalid_cursor` (the nonce is not burned; the body does not include credits). A `status` challenge cannot be used here, and a `credits` challenge cannot be used on refunds/status (400 `invalid_signature`; the nonce is not burned). Errors: 400 `invalid_payer` / `invalid_signature` / `invalid_cursor`, 404 `endpoint_not_found`, 409 `challenge_replayed`, 410 `challenge_expired`, 422 validation, 503 `service_unavailable`. The v2.13 `GET` and signed `POST /v1/prepaid/refunds/status` replies stay bare JSON arrays of refunds and carry no credit header. No other public credit lookup (out of scope). SDK/MCP parsing of `X-KasGate-Credit` and of this endpoint is a follow-up.
- **Webhooks.** `prepaid.credit.failed_delivery` (when `credit_sompi > 0`) `{ledger_entry_id, kind, settlement_id, tx_id, payment_scheme, endpoint_id, endpoint_slug, payer_address, amount_sompi, fee_sompi, credit_sompi, shortfall_sompi, balance_sompi, reason, delivery_failure, upstream_status_code, delivery_attempts, settled_at}`; `prepaid.credit.failed_delivery_shortfall` (when `shortfall_sompi > 0`) carries the same fields plus `merchant_share_sompi` and `max_balance_sompi`. Event ids are `event_id_for(type, ledger entry id)`, so each fires once. Signing is unchanged (`X-KasGate-Signature`).
- **Storage (Alembic 0009_failed_delivery_credits, down_revision 0008_prepaid_refunds).** `merchants`: `failed_delivery_credit_enabled_at` (NOT NULL, default now()), `failed_delivery_credit_disabled_at`, `failed_delivery_credit_timeouts` (default true). `settlements`: `delivery_outcome`, `delivery_failure` (set iff failed/credited), `failed_delivery_credit_policy`, `pending_alerted_at`, with CHECKs; partial indexes `ix_settlements_undelivered` on `settled_at` WHERE `status='settled' AND delivery_outcome='failed' AND failed_delivery_credit_policy IS NOT NULL` and `ix_settlements_stale_pending` WHERE `status='settled' AND delivery_outcome='pending' AND pending_alerted_at IS NULL`. `prepaid_balances`: `credited_sompi`, `credit_balance_sompi` and the CHECKs above. `prepaid_debits.credit_sompi` (`BETWEEN 0 AND amount_sompi`). `prepaid_ledger_entries`: kind CHECK gains `failed_delivery_credit`; `settlement_id` (FK RESTRICT, unique), `slug` (indexed), `credit_reason`, `shortfall_sompi` (credit rows only); the amount CHECK is 0008's exactly (`amount_sompi > 0 OR (kind = 'refund' AND amount_sompi = 0)`) plus `OR (kind = 'failed_delivery_credit' AND amount_sompi = 0 AND shortfall_sompi > 0)`; credit rows (and only they) carry settlement, slug, reason, `tx_id` and direction `credit`; unique partial index on `tx_id` WHERE kind = 'failed_delivery_credit'; partial index `ix_prepaid_ledger_entries_credit_balance_created` on `(balance_id, created_at DESC, id DESC)` WHERE kind = 'failed_delivery_credit' (credits/status page and count). Webhook event-type CHECK extended by both events. Existing settlements keep NULL outcome and policy (never credited). Downgrade below 0009 refuses while any credit row, credited balance, credit-paid debit, credit webhook event or webhook subscribed to one exists.

## CONTRACT v2.15 — fee schedule v2 and the dual-rate 402 handshake (2026-12-17, supersedes the 1.5 % lines above where they conflict)

The public schedule is served at **GET /v1/fees** (public, no auth) and defined in apps/gateway/app/fees.py.

| Product | Fee | Direct L1 from | Below that |
| --- | --- | --- | --- |
| KasGate Pay | **0 % under 26.67 KAS, 0.75 % from 26.67 KAS** (75 bps, code default `PAY_FEE_BPS_DEFAULT`); testnet-10 launch tier `PLATFORM_FEE_BPS=0` (no fee output at all) | 26.67 KAS (2_667_000_000 sompi) | vault / voucher |
| GateKeeper / HTTP 402 | **max(ceil(1.0 % of price), 0.2 KAS)** for fee version 2; `exact` carries no platform fee | 0.6 KAS | Payment channels on Testnet 10 only; optional prepaid balance on either network |
| KasRelay | **max(ceil(1.5 % of price), 0.2 KAS)** (150 bps, active) | 0.6 KAS | Payment channels on Testnet 10 only; optional prepaid balance on either network |

- **Minimum fee output** 0.2 KAS (20_000_000 sompi) for HTTP 402 whenever the rate is above 0 bps. **KasGate Pay waiver:** when `ceil(gross * bps / 10_000)` is below 0.2 KAS (under 26.67 KAS at 75 bps) the Pay fee (and the stablecoin protocol fee) is waived: 0 sompi, no treasury output, 100 % to the merchant or the swap deposit; from there it is exactly `ceil(gross * bps / 10_000)` (`app.fees.pay_fee_sompi`). At 0 bps there is no fee and no treasury output (not the 0.2 KAS floor): a Pay order has `platform_fee_sompi = 0`, and a stablecoin settlement is a single-output transaction to the swap deposit address (migration **0026** relaxes `ck_stablecoin_settlements_outputs_positive` to `protocol_fee_sompi >= 0`).
- **Minimum vault close** 0.41 KAS (41_000_000 sompi): the gateway reports a channel `closable` (and `min_closable_settled_sompi`) from 0.41 KAS, and `channel_price_sompi` must be at least 0.41 KAS so the first voucher is closable. The deployed channel covenant still closes from 0.4 KAS and its close fee stays as compiled; repricing the covenant needs a new covenant version.
- **L1 network fees** are passed through at cost. **Stablecoin swap spread** (bounded by the 2 % buffer) is its own line: quotes and settlements carry `line_items` (`swap_input`, `swap_spread` within it, `kasgate_fee`, `network_fee`).
- Pay sessions carry `platform_fee_bps` and `settlement_route` (`direct_l1` from 26.67 KAS, else `vault`, advisory). The treasury address is unchanged.

### 402 handshake (`X-KasGate-Fee-Version`)

- **Testnet 10 and Mainnet both charge 1% (100 bps) for standard HTTP 402 endpoints**, rounded up to a whole sompi, with a minimum fee of 0.2 KAS. KasRelay charges 1.5% (150 bps) with the same minimum. Channels already funded on the earlier 1.5% covenant still close under their own script.
- The gateway always issues the fee version 2 challenge, whether `X-KasGate-Fee-Version` is absent, `1` or `2`: `platformFee.feeAmount = max(ceil(total * 100 / 10_000), 0.2 KAS)` for standard endpoints, `extra.feeVersion = 2`, `extra.feeBps = 100` (150 for KasRelay), and the response carries `X-KasGate-Fee-Version: 2`. Any other header value is **400 `unsupported_fee_version`**.
- k402 offers and prepaid deposit quotes use the same rates. The gateway refuses stored challenges and prepaid deposit quotes whose fee differs from the endpoint rate, asking the client to use a fresh challenge.
- SDKs validate `extra.feeBps` and **fail closed** outside 0..150, refuse an unknown `extra.feeVersion`, and refuse `feeBps` without `feeVersion`.
- Receipts (`kasgate-receipt-v1`) do not encode a rate, so receipts from earlier payments and current payments both verify unchanged.
- `GET /v1/fees` reports `v1_fallback_fee_bps` and `v1_fallback_retirement_target` as null on both networks.

## Notes from the funded testnet-10 run
- Node RPC UTXO entries return scriptPublicKey as a hex string "<u16 BE version><script>" (e.g. "0000"+"20<xonly>ac"), not only the dict form; parsers MUST accept both.
- A paid call whose upstream fails (5xx/connection error) is NOT refunded on-chain; buyers retry with the same PAYMENT-SIGNATURE within redelivery_window_seconds (max redelivery_max_attempts).
- Test/dev hosts with synthetic DNS (every name -> 198.18.0.1) are correctly blocked by the SSRF guard; use an IP-literal public upstream such as https://1.1.1.1/cdn-cgi/trace for funded tests.

## Signed delivery receipts (kasgate-receipt-v1)

Signed delivery attestation. Additive to existing x402 `PAYMENT-RESPONSE` (CONTRACTS.md v2.x). Do not break `success`, `transaction`, `network`, `payer`, `amount`, or `extensions.kaspa` / `extensions.kasgate.platformFeeSompi` / `usdValueAtSettlement`.

### Placement
- Issued only after settlement: the paid retry that follows a 402, never on the 402 quote itself.
- On-chain (`PAYMENT-SIGNATURE` / kaspa-exact): nest the receipt at `extensions.kasgate.receipt` inside the existing Base64 JSON `PAYMENT-RESPONSE`.
- Prepaid: add `receipt` to the existing `X-KasGate-Prepaid-Receipt` JSON (keep `debitId`, `nonce`, `amountSompi`, `balanceSompi`, `status`).
- Trial receipts are out of scope for Phase 1.
- Keep `X-KasGate-Response-Hash` (lowercase hex SHA-256 of the exact body bytes the client receives) on buffered settled responses, including non-2xx. On streamed responses the hash lives only in the signed receipt (header and/or trailer).

### Canonical object (signed bytes)
RFC 8785 JCS, UTF-8. `gateway_signature` is a sibling and is NOT part of the JCS input.

```json
{
  "endpoint_slug": "kas-price",
  "key_id": "<32-byte x-only secp256k1 pubkey, lowercase hex>",
  "request_sha256": "<64 lowercase hex>",
  "response_sha256": "<64 lowercase hex>",
  "response_status": 200,
  "scheme": "kasgate-receipt-v1",
  "settled_at": "2026-12-03T09:15:00.000Z",
  "txid": "<64 lowercase hex tx id, or prepaid:<debitId>>"
}
```

- `txid`: Kaspa payment tx id for on-chain settlement; for a prepaid debit, the literal prefix `prepaid:` plus that debit's `debitId`.
- `settled_at`: RFC 3339 UTC with milliseconds, always `Z`.
- `response_status`: JSON number, the status sent to the client.
- `response_sha256`: SHA-256 of the exact body bytes the client receives (after gateway transforms). Same value as `X-KasGate-Response-Hash`.
- `request_sha256`: SHA-256 of `METHOD + "\n" + target + "\n" + sha256(raw_body).hexdigest()` where `METHOD` is uppercase, `target` is the raw path + query as received by the gateway (e.g. `/p/kaspa-address?address=kaspatest:...`), and an empty body uses SHA-256 of zero bytes. No host header (CDN/proxy host must not break the hash).
- The `target` is the path the gateway sees: a reverse proxy that adds a path prefix will desync the hash. On-chain and prepaid receipts are not request-bound by design.
- Issued for every settled response once the body is complete, including paid 4xx and 502 `upstream_error`. Never on a 402. If a stream aborts before completion, do not emit a partial trailer; the lookup endpoint below is filled only after the gateway has the full body.

### Signature
- Alg: BIP-340 Schnorr, secp256k1 (already in the Kaspa / `@noble` stack).
- `prehash = BIP-340 tagged hash` with tag `KasGate-Receipt-v1` over the JCS bytes; sign that 32-byte digest.
- `gateway_signature`: 64-byte signature, lowercase hex (128 hex chars).
- Domain separation is mandatory so a receipt signature cannot be replayed as a wallet or payment signature.

Header encoding stays Base64(UTF-8 JSON), same as today's `PAYMENT-RESPONSE`. The JSON object includes `gateway_signature` next to the fields above.

### Key management
- Env: `RECEIPT_SIGNING_KEY` (32-byte hex secret). Testnet only in Phase 1. Not in git. Separate from treasury, fee, merchant, and buyer keys. Mainnet key needs Kyle's approval.
- Tests use a committed fixture keypair under `tests/` only. Never use the live testnet key in fixtures.
- Publish on `GET /.well-known/x402` (and `/v1/catalog`): `receipt_signing_pubkey` (current, 32-byte lowercase hex) and `receipt_signing_pubkeys` (array of `{key_id, pubkey, valid_from, valid_until|null}`), current plus previous keys retained for 7 days after rotation. `key_id` equals the pubkey hex.
- Rotate by adding a new current key, keeping the previous in the array until `valid_until`. Verifiers accept any listed, unexpired `key_id`.

### Streaming and trailer fallback
- Buffered body: send the signed receipt in `PAYMENT-RESPONSE` / `X-KasGate-Prepaid-Receipt` as today, plus `X-KasGate-Response-Hash`.
- `StreamingResponse`: hash incrementally; do not put a body hash in the opening headers. Set `Trailer: X-KasGate-Receipt` and send `X-KasGate-Receipt: Base64(JCS({...fields, gateway_signature}))` in the trailer once the stream ends.
- Fallback for clients that drop trailers: `GET /v1/receipts/{txid}` returns `200` with the same JSON object (including `gateway_signature`), `404` if unknown. For prepaid, `{txid}` is the `prepaid:<debitId>` value (URL-encoded). Lookups are public: the id is a 256-bit capability. Retain receipts at least 7 days.

### SDK: `verify_receipt(receipt, raw_body, gateway_pubkey)`
Stateless, in `packages/buyer-sdk` and `packages/js-client`.
1. `scheme` must be `kasgate-receipt-v1`.
2. `sha256(raw_body).hexdigest()` must equal `response_sha256` (lowercase, exact).
3. Re-JCS the object without `gateway_signature`; tagged-hash; BIP-340 verify against `gateway_pubkey` (or the `key_id` entry from `receipt_signing_pubkeys` when the client passed the published set).
4. On any mismatch raise `ReceiptInvalid` (Python) / throw `ReceiptInvalid` (JS). Do not throw on a missing receipt when the caller did not request verification (existing `verify_response_hash` behaviour stays).
5. Optional client flag `verify_receipt=True` on paid/prepaid calls: parse the header or trailer, or `GET /v1/receipts/{txid}` if the trailer is absent, then verify.

### Tests (gateway + both SDKs, offline)
- A saved valid receipt verifies against the fixture pubkey.
- Flipping one byte of `raw_body` fails.
- Flipping one canonical field (e.g. `txid` or `response_status`) fails.
- A signature from the wrong key fails.
- 402 responses have no receipt and no `X-KasGate-Response-Hash`.
- Streamed 2xx: receipt is in the trailer (gateway test); SDK verify uses trailer or the lookup fallback.

### Out of scope
Mainnet signing key, trial receipts, seller reputation. Payment-channel receipts are specified in the following section; this section's on-chain and prepaid receipts are unchanged.

### Gateway implementation notes (Phase 1)
- Unset `RECEIPT_SIGNING_KEY`: no receipt is issued, `receipt_signing_pubkey(s)` are `null`, and `GET /v1/receipts/{txid}` answers `404`. `X-KasGate-Response-Hash` still follows `RESPONSE_HASH_ENABLED`.
- `RECEIPT_PREVIOUS_KEYS` (JSON list of `{pubkey, valid_from, valid_until}`) and `RECEIPT_SIGNING_KEY_VALID_FROM` feed `receipt_signing_pubkeys`; expired previous keys are dropped.
- Receipts are kept in Redis for 8 days (no database table). `X-KasGate-Response-Hash` is also sent on settled non-2xx buffered responses.

## Channel-paid receipts (kasgate-receipt-v1, Phase 3)

Channel-paid `/p/{slug}` calls (including `kaspa-node`) receive a signed delivery receipt that binds `response_sha256` (the SHA-256 of the exact body bytes the client receives; the same value as `X-KasGate-Response-Hash` on a buffered body) to `{channel_id, sequence, settled_sompi}`. Lookup key: `channel:<channel_id>:<sequence>`. No invented `txid`. On-chain and prepaid `kasgate-receipt-v1` receipts (canonical object, headers, Redis keys, lookup, and verification) are unchanged.

This section is the locked contract for implementation PRs **b2** (issuance on the paid response) and **b3** (`GET` lookup). b4/b5 extend SDK `verify_receipt` to the shape below; they do not change on-chain or prepaid verify.

### When a receipt is issued (b2)
- Only after the voucher has been committed and the response body is complete.
- Issued for every such complete response, including paid 4xx and `502 upstream_error`.
- Never on a 402 (including `channel_payment_rejected` and `channels_disabled`).
- Never on an incomplete or aborted stream: do not emit a partial `X-KasGate-Receipt` trailer; do not write the Redis row.
- A failed sign, a missing `RECEIPT_SIGNING_KEY`, or a Redis store failure MUST NOT roll back a committed voucher or change the status or body already produced for the client.

### Canonical object (signed bytes)
RFC 8785 JCS, UTF-8, the same scheme and serialization as Phase 1 (sorted keys, no insignificant whitespace). `gateway_signature` is a sibling and is NOT part of the JCS input. The BIP-340 tag remains `KasGate-Receipt-v1`. The same `RECEIPT_SIGNING_KEY` is used; it stays testnet-only until Kyle approves a mainnet key.

The channel-paid object reuses every Phase 1 field except `txid`, which MUST be absent (never invent a txid, including writing `channel:…` into a `txid` field). It adds `payment_kind`, `channel_id`, `sequence`, and `settled_sompi`. On-chain and prepaid receipts MUST NOT gain these fields.

```json
{
  "channel_id": "<covenant_id, 64 lowercase hex>",
  "endpoint_slug": "kas-price",
  "key_id": "<32-byte x-only secp256k1 pubkey, lowercase hex>",
  "payment_kind": "channel",
  "request_sha256": "<64 lowercase hex>",
  "response_sha256": "<64 lowercase hex>",
  "response_status": 200,
  "scheme": "kasgate-receipt-v1",
  "sequence": 3,
  "settled_at": "2026-12-03T09:15:00.000Z",
  "settled_sompi": 3000000
}
```

- `payment_kind`: the discriminator. Always the lowercase string `channel` on this shape. Not present on on-chain or prepaid receipts.
- `channel_id`: the channel's `covenant_id` (64 lowercase hex). Same value as `ChannelRead.channel_id`.
- `sequence`: JSON number, integer ≥ 1. The accepted voucher's `sequence` (the first voucher of a channel is `1`).
- `settled_sompi`: JSON number, integer ≥ 1. The accepted voucher's cumulative `settled_sompi`, not the per-call increment.
- `endpoint_slug`, `key_id`, `request_sha256`, `response_sha256`, `response_status`, `scheme`, `settled_at`: same meaning, types, and construction as Phase 1. `settled_at` is the RFC 3339 UTC-with-milliseconds `Z` timestamp at issuance (after the body is complete), same clock as Phase 1.
- `scheme` stays `kasgate-receipt-v1`.
- `gateway_signature`: 64-byte BIP-340 Schnorr, lowercase hex, over `tagged_hash("KasGate-Receipt-v1", JCS bytes)`, same as Phase 1.

### Header vs trailer (b2; same rule as Phase 1, kaspa-node included)
Channel calls have no `PAYMENT-RESPONSE` and no `X-KasGate-Prepaid-Receipt`. Do not nest this receipt in either of those headers, and do not alter on-chain or prepaid placement.

- Buffered body: send `X-KasGate-Receipt: Base64(JCS({...fields, gateway_signature}))` as a response header (standard padded Base64 of the canonical JSON, same encoding as Phase 1). Also send `X-KasGate-Response-Hash` on buffered settled responses, including non-2xx, when `RESPONSE_HASH_ENABLED` is on (same rule as Phase 1 receipt finalization).
- `StreamingResponse`: hash incrementally; do not put a body hash in the opening headers. Set `Trailer: X-KasGate-Receipt` and send the same `X-KasGate-Receipt` value in the trailer once the stream ends successfully. `kaspa-node` endpoints follow this same buffered-vs-streamed rule; this contract does not require a new streaming mode.
- Strip planted `X-KasGate-Receipt` from upstream responses (already in `PAYMENT_HEADERS`).

### Redis and failed sign (b2 stores; b3 reads)
- Redis key: `kasgate:receipt:channel:<channel_id>:<sequence>` (the Phase 1 prefix `kasgate:receipt:` plus the lookup key). TTL 8 days, same as txid receipts. `SET NX`: if a row already exists, keep the original.
- Store only after a successful sign and only once the body is complete.
- Unset `RECEIPT_SIGNING_KEY`: no receipt is issued, `GET` answers 404, and `X-KasGate-Response-Hash` still follows `RESPONSE_HASH_ENABLED`. The committed voucher is untouched.
- If signing raises: log, omit the header/trailer, write no Redis row, and still return the paid response (including `502 upstream_error`). The voucher stays committed. Lookup is 404.
- If sign succeeds but Redis store fails: log; the in-band header or trailer copy remains valid; there is no automatic rewrite. Same best-effort store as Phase 1.

### Lookup (b3)
`GET /v1/receipts/channel:<channel_id>:<sequence>` — the existing `GET /v1/receipts/{id}` surface, with `{id}` equal to the lookup key. Public by capability-id (the 256-bit `channel_id` plus `sequence`).

- `channel_id` is 64 lowercase hex; `sequence` is a decimal integer ≥ 1 with no sign and no leading zeros (so `channel:<64 hex>:1`, never `:01` or `:0`). Uppercase hex or any other shape is unknown.
- The path may be sent with literal colons or with URL-encoded colons (`channel%3A…%3A…`), same as Phase 1 `prepaid:<debitId>`.
- `200` returns the same JSON object that was signed and stored (including `gateway_signature`), with the same `Cache-Control` as the txid lookup.
- `404 {"error": "receipt_not_found"}` when the id is malformed, unknown, expired, or never stored (including unset signing key, failed sign, or aborted stream). Do not use 400 for a malformed id.
- Redis errors: `503 {"error": "service_unavailable"}`, same as Phase 1.
- Same IP rate limit as the txid lookup (`receipt_lookup`).
- No new table or migration.

### Buyer verification
Stateless, same `verify_receipt(receipt, raw_body, gateway_pubkey)` entry point that b4 (Python) and b5 (JS) will extend. On-chain and prepaid verification is unchanged: those receipts have no `payment_kind` and still require `txid`.

For a channel-paid receipt:
1. `scheme` must be `kasgate-receipt-v1`.
2. `payment_kind` must be the string `channel`.
3. `txid` must be absent.
4. `channel_id` must be 64 lowercase hex; `sequence` an integer ≥ 1; `settled_sompi` an integer ≥ 1. When the caller has the voucher they just sent, these three MUST equal that voucher's `covenant_id`, `sequence`, and cumulative `settled_sompi`.
5. `sha256(raw_body).hexdigest()` must equal `response_sha256` (lowercase, exact).
6. Re-JCS the object without `gateway_signature`; tagged-hash `KasGate-Receipt-v1`; BIP-340 verify against `gateway_pubkey` (or the `key_id` entry from `receipt_signing_pubkeys` when the client passed the published set).
7. On any mismatch raise/throw `ReceiptInvalid`.
8. When the caller requested verification (`verify_receipt=True`) on a channel-paid call: parse `X-KasGate-Receipt` from the header or the trailer, or `GET /v1/receipts/channel:<channel_id>:<sequence>` if both are absent, then verify. A 402, or a missing or invalid receipt, is a failure.

### Out of scope for this receipt
Fee percentage, treasury address, fee wallets, mainnet settings, `RECEIPT_SIGNING_KEY` policy, trial receipts, and seller reputation. Channel calls still write no `settlements` / `prepaid_debits` row, so reputation v1 still does not count them.


## Seller reputation (kasgate-reputation-v1, Phase 2A)
Testnet. Additive: no existing field changes. Rebuilt by a background job every 15 minutes (`REPUTATION_INTERVAL_SECONDS`, default 900; `REPUTATION_JOB_ENABLED`, default true). Nothing is computed per request.

### Inputs (rolling 30 days, settled paid calls only)
- On-chain settlements (`status = settled`, payer address proven) and prepaid debits (`debited` or `refunded`) that recorded an upstream status. Trials, 402s, unsettled payments and k402 settlements (no payer address) are excluded.
- Failure = upstream status >= 500 (incl. 502 upstream_error / timeout). 2xx-4xx = success.

### Anti-farming
1. Exclude a payment whose payer address equals the seller's payout address, any address the seller has ever had as `merchant_address` or `treasury_address` on a settlement, or the platform treasury.
2. At most 20 counted calls per payer per seller per UTC day (earliest first, across all of the seller's endpoints).
3. `distinct_payers_30d` counts DISTINCT payer addresses with >= 3 counted calls.
4. `score` is null ("new") until >= 5 distinct payers AND >= 20 counted calls.

Fee floor: a settlement counts only if `fee_amount_sompi >= MIN_OUTPUT_SOMPI`, a prepaid debit only if `amount_sompi >= MIN_OUTPUT_SOMPI` (default 0.2 KAS). The platform treasury address is always excluded as a payer.

Known limitation: even with the fee floor, prepaid self-pay pays the platform fee once per deposit, not once per call, so farming through a prepaid balance is cheaper than 20 on-chain calls at the minimum fee each. The locked rules are unchanged.

### Score (integer 0-100, per seller and per endpoint)
- reliability = (successes + 9) / (counted_calls + 10)
- diversity = min(1, log10(1 + distinct_payers) / 2)
- tenure = min(1, days_since_first_counted_call / 90); the first counted call is taken over all history, not only the window.
- score = round(100 * (0.60 * reliability + 0.25 * diversity + 0.15 * tenure))
- `success_rate` = successes / counted_calls (null when there are no counted calls).

### Storage
Table `seller_reputation` (migration `0012_seller_reputation`): `seller_id`, `endpoint_slug` (NULL = seller-level), `score`, `success_rate`, `counted_calls_30d`, `distinct_payers_30d`, `tenure_days`, `updated_at`; indexes `ix_seller_reputation_seller_id`, `ix_seller_reputation_endpoint_slug`, unique `uq_seller_reputation_seller_endpoint` (seller_id, endpoint_slug) and partial unique `uq_seller_reputation_seller_level` (seller_id WHERE endpoint_slug IS NULL). Rows are replaced in one transaction.

### API
- Every `/v1/catalog` item (also `/.well-known/x402` and `/v1/catalog/{slug}`) and every `/v1/directory` entry has `reputation: {score: int|null, success_rate: float|null, paid_calls_30d: int, distinct_payers_30d: int, tenure_days: int, updated_at: RFC3339}` and `seller: {display_name, reputation}` (seller-level, same shape). Before the first recompute, or for an endpoint with no counted calls, the reputation is score null with zero counts and `updated_at` set to the response build time.
- `GET /v1/catalog?min_score=N` (also `/.well-known/x402`): integer 0-100; entries with a null score are excluded when it is set; anything else is `422`.
- Cache keys moved to `kasgate:catalog:v2` and `kasgate:directory:v2` so older cached bodies without these fields are never parsed.
- KasRelay P3 c2 moved them to `kasgate:catalog:v3` and `kasgate:directory:v3` so cached bodies without `channel_price_sompi` are never parsed.
- Phase 4A PR 2 moved them to `kasgate:catalog:v4` and `kasgate:directory:v4` so cached bodies without `private402` are never served.

## Kaspa node health and the `kaspa-node` role (kasrelay-v1, section B)
Testnet. Additive: no existing field changes.

- Role: `kaspa-node` (Kaspa Node / RPC) joins `AGENT_ROLES`. `GET /v1/catalog?role=kaspa-node`, `/.well-known/x402?role=` and `/v1/directory?role=` accept it; any role outside the set is `422`. The `endpoints.agent_roles_known` check constraint is widened in migration `0013_kaspa_node_role` (constraint only, no new table).
- Health job (`NODE_HEALTH_JOB_ENABLED`, default true; `NODE_HEALTH_INTERVAL_SECONDS`, default 60): every interval it probes `GET {upstream_url}/v1/info` of ACTIVE, publicly listed `kaspa-node` endpoints of active merchants, directly at the origin (no paywall, no charge), with the stored `X-KasGate-Origin-Secret` upstream header and a 5 s timeout, through the SSRF-guarded upstream client. At most 10 probes run at once.
- Backoff: after the n-th consecutive failure the next probe is due in `min(600, 60 * 2^(n-1))` seconds (60 s, 2 min, 4 min, ... 10 min cap); a success resets to the interval.
- Success = HTTP 2xx with a JSON object; `isSynced` (bool) gives `is_synced`, `virtualDaaScore` is stored. Anything else (timeout, connect error, non-2xx, bad JSON) is a failure. The origin secret is never logged or returned; failures log only the slug and the exception class.
- Storage: Redis only. `kasgate:node_health:v1:{slug}` (JSON state: is_synced, latency_ms, last_checked_at, virtual_daa_score, failures, next_due_at) and `kasgate:node_health:samples:v1:{slug}` (sorted set of the last 24 h of check results). `uptime_24h` = successful samples / samples in the last 24 h.
- API: `node_health: {is_synced: bool|null, latency_ms: int|null, uptime_24h: float|null, last_checked_at: RFC3339|null}` on every `/v1/catalog` item (also `/v1/catalog/{slug}` and `/.well-known/x402`) and `/v1/directory` entry of a `kaspa-node` endpoint; the key is `null` for every other endpoint. Before the first check all four values are null. After a failed check `is_synced` and `latency_ms` are null (Down), `uptime_24h` and `last_checked_at` are set. Values follow the existing 30 s catalog/directory cache.
- Merchant reads: the same `node_health` object (same semantics, read live from Redis, no cache) is on `EndpointRead` from `GET /v1/endpoints` and `GET /v1/endpoints/{id}`; `null` for every non `kaspa-node` endpoint.

## CONTRACT kasgate-channels-v1 — 02 ↔ 03 interfaces (AGREED by 03; 01 rulings applied)

This section pins the code-level seams; The gateway half (03) is the last subsection below. Testnet-10 only. The gateway holds no
keys and NEVER builds, signs or submits a transaction: the merchant SDK builds, signs and broadcasts the close locally.

### What 02 exposes (package `app.channels`, strict Pydantic v2, async where it touches the chain)

| Symbol | Signature | Used by 03 for |
|---|---|---|
| `ChannelParamsOut` | `{network: "testnet-10", merchant_pubkey: hex32, treasury_address: str, timeout_daa: 864000, min_capacity_sompi: 500000000, max_miner_fee_sompi: 2000000, price_sompi: int>0, source_sha256: hex32, compiler_version: str, voucher_tag: "KasGate-Channel-Voucher-v1"}` | response model of `GET /v1/channels/params` |
| `channel_params(endpoint, payout_address, settings) -> ChannelParamsOut` | `endpoint` has `slug`, `price_sompi`, and optional `channel_price_sompi` (result `price_sompi` is the effective increment; KasRelay Phase 3 c1); `payout_address` = the merchant's `kaspa_address`; `settings` has `kaspa_network`, `kasgate_treasury_address`, `channels_enabled`. Raises `ChannelError` `payout_not_p2pk_schnorr` (422), `unsupported_price` (422, endpoint not fixed-KAS priced), `channels_disabled` (404) | params route |
| `merchant_xonly_pubkey(payout_address) -> bytes` | 32-byte x-only key; `ChannelError` 422 `payout_not_p2pk_schnorr` unless a `kaspatest:` P2PK Schnorr address (ECDSA, P2SH, mainnet, garbage all 422) | params + open |
| `expected_script_public_key(params, buyer_pubkey) -> bytes` / `channel_address(params, buyer_pubkey) -> str` | P2SH script public key (u16 BE version‖script) / `kaspatest:p…` address of the channel compiled from the pinned source with ctor `(buyer, merchant, treasury_spk, network=0x02, timeout_daa, MAX_MINER_FEE_SOMPI)` | open check, watcher |
| `ChannelOpenIn` | `{slug, funding_txid: hex32, output_index: 0..2^32-1, buyer_pubkey: hex32, capacity_sompi: int}` (strict, extra=forbid) | request model of `POST /v1/channels` |
| `verify_open(node, lookup, params, body) -> VerifiedOpen` | polls the node UTXO index of `channel_address` every 2 s for up to 30 s (presence there = accepted in a block = ≥ 1 confirmation). `VerifiedOpen = {covenant_id: hex32, open_daa: int (funding UTXO blockDaaScore), capacity_sompi, script_public_key: hex, merchant_pubkey: hex32}`. Raises `ChannelError`: `below_min_capacity` (422), `script_mismatch` (422; also when not found at the expected address but the public API shows the outpoint with another script), `amount_mismatch` (422), `no_covenant_id` (422), `not_found_retry` (409) | open route: 03 inserts the row only from a `VerifiedOpen` |
| `decode_voucher_header(value) -> VoucherIn` | unpadded base64url of the JCS (sorted keys, no whitespace) JSON `{covenant_id: hex32, sequence: int>=1, settled_sompi: int>=1, sig: hex64}`, ≤ 1024 chars; any deviation → `ChannelError` 402 `bad_voucher_encoding` | payment path |
| `check_voucher(channel: ChannelSnapshot, voucher: VoucherIn, price_sompi, current_daa) -> VoucherAccepted` | pure, no I/O. First failing rule raises `VoucherRejected(code)`: `channel_not_open`, `covenant_mismatch`, `bad_sequence` (≠ last+1), `bad_amount` (≠ last_settled+price), `over_capacity` (settled+close_fee(settled)+20_000_000+MAX_MINER_FEE_SOMPI > capacity), `too_close_to_timeout` (current_daa ≥ open_daa+timeout_daa−36000), `bad_signature`. `VoucherAccepted = {sequence, settled_sompi, sig, fee_at_close_sompi, closable}` | 03 calls it inside `SELECT … FOR UPDATE`, persists `last_sequence/last_settled_sompi/last_voucher_sig`, commits, then calls upstream |
| `ChannelSnapshot` | `{covenant_id, buyer_pubkey, capacity_sompi, open_daa, timeout_daa, last_sequence, last_settled_sompi, status: open|closed|refunded}` built by 03 from the locked row | |
| `close_fee(settled) -> int` | `max(ceil(settled*10/1000), 20_000_000)` | merchant API |
| `closable(settled) -> bool` | `settled − close_fee(settled) ≥ 20_000_000` (the contract's seller-output minimum) | merchant API |
| `close_by(open_daa, timeout_daa, current_daa, now=None) -> CloseBy` | `{close_by_daa: open_daa+timeout_daa−36000, refund_after_daa: open_daa+timeout_daa, approx_close_by: datetime UTC at 10 DAA/s}`; the on-chain refund lock is relative (`ageDaa ≥ timeout_daa` from the funding UTXO) | merchant API |
| `run_channel_watcher(node, lookup, store, hook, interval=60.0)` | lifespan task (cancel to stop). Each pass: for every open channel whose funding UTXO left the node index, find the spending tx via `lookup`, classify by the entrypoint dispatch tag (the push before the redeem script: close `ecabfcc8` → `closed`, refund `17a2027b` → `refunded`), call `store.mark_channel_spent`, and on a real transition emit through `hook`. Node down → skip the pass; lookup failure or unknown tag → leave open and retry next pass. `watch_once(...)` runs one pass | 03 starts it from the lifespan when `CHANNELS_ENABLED` |
| `assert_channels_allowed(settings)` | raises at startup if `channels_enabled` and `kaspa_network ≠ kaspa:testnet-10` or `KASGATE_TREASURY_ADDRESS` isn't a valid `kaspatest:` address | startup |

Injectable seams (typed `Protocol`s, so 03 can name its implementations freely):
- `ChannelNode`: `utxos_for_address(address)`, `virtual_daa_score()` — `KaspaEngine` satisfies it as is.
- `ChainLookup`: `funding_output(tx_id, index) -> FundingOutput | None`, `spending_tx(address, tx_id, index) -> SpendingTx | None`.
  `PublicApiLookup(httpx.AsyncClient)` implements it with read-only GETs on `https://api-tn10.kaspa.org` (the node has no tx index).
- `ChannelStore`: `list_open_channels() -> Sequence[OpenChannelRef{covenant_id, funding_tx_id, output_index, script_public_key, last_settled_sompi}]`,
  `mark_channel_spent(covenant_id, status, close_tx_id) -> bool` (update only while `status='open'`; return whether it changed).
- `ChannelEventHook = Callable[[str, Mapping[str, Any]], Awaitable[None]]` — 03 wires it to `app.webhooks`.

Constants: `NETWORK_BYTE = 0x02`, `MAX_MINER_FEE_SOMPI = 2_000_000`, `MIN_OUTPUT_SOMPI = 20_000_000`, `TIMEOUT_DAA = 864000`,
`SAFETY_MARGIN_DAA = 36000`, `MIN_CAPACITY_SOMPI = 500_000_000`. Pinned source `app/channels/channel.sil`,
`source_sha256 = 239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338`, asserted at import (and the close/refund dispatch
tags with it); `compiler_version` = `kaspa==2.1.0` bundled SilverScript, byte-identical to silverc v1.0.2 @7eb0463 (verified on TN10).

**Close fee 1.0 % (100 bps), legacy 1.5 % channels kept.** `channel.sil` computes the close fee as
`max((settled * 10 + 999) / 1000, 20_000_000)` (ceil of 1.0 %, floor 0.2 KAS), the GateKeeper rate. Every new channel opens on
this covenant (`source_sha256` above; `verify_open` accepts only it). The earlier 1.5 % source stays pinned as
`app/channels/channel_v1_150bps.sil`, `LEGACY_SOURCE_SHA256 = 16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221`, so channels opened on it keep
closing at 150 bps: the gateway recompiles a recorded channel's `script_public_key` against both pinned sources
(`detect_channel_close_fee_bps`, cached) and uses the matching rate for voucher reserve, closability, close figures, statements and
`ChannelRead.close_fee_bps` (100 or 150). No column or migration. A row matching neither falls back to 100 with a warning (the
on-chain covenant enforces its own rate regardless). `GET /v1/channels/params` sends `X-KasGate-Channel-Close-Fee-Bps: 100`.
Buyer SDKs select the source from `ChannelParams.source_sha256` (either pinned hash is accepted); a merchant close picks the source
whose script reproduces the snapshot. Bytecode length, entry signatures, dispatch tags (`ecabfcc8` / `17a2027b`) and
`MAX_FEE_BASE` (kept at `(2**63 - 1 - 999) // 15` so both covenants share one voucher bound) are unchanged.

**Wave 3 hardening (TN10 only; pin above supersedes `76c21489…`).** `channel.sil` now (1) requires `tx.inputs.length == 1` in BOTH
`close` and `refund` (no output aliasing across covenant inputs), (2) rejects an all-zero covenant id in `close`
(`require(cov_id != byte[32](0x00…00))`; `refund` is deliberately not gated so it can never be locked) and (3) caps `settled` at
`MAX_FEE_BASE = 614891469123651653 = (2**63 - 1 - 999) // 15` before `settled * 15 + 999` so the fee cannot overflow int64. The entry
signatures are unchanged, so the dispatch tags are unchanged (`close` `ecabfcc8`, `refund` `17a2027b`). The Python/JS/buyer-SDK
helpers enforce the same bounds (`MAX_FEE_BASE_SOMPI`, all-zero covenant id refused, `settled_sompi` above the cap is a protocol error or
`over_capacity`). Channels funded under the previous script (`76c21489…`) have a different P2SH address and are not recognised.

### Migration 0014_channels (03 owns it; `down_revision = 0013_kaspa_node_role`)
`covenant_id CHAR(64) UNIQUE`, `slug` indexed, `merchant_id` FK, `buyer_pubkey CHAR(64)`, `capacity_sompi BIGINT`,
`funding_tx_id CHAR(64)` + `output_index INTEGER` (UNIQUE together), `open_daa BIGINT`, `timeout_daa BIGINT`,
`last_sequence BIGINT NOT NULL DEFAULT 0`, `last_settled_sompi BIGINT NOT NULL DEFAULT 0`, `last_voucher_sig CHAR(128) NULL`,
`status` enum `open|closed|refunded`, `close_tx_id CHAR(64) NULL` indexed, `created_at/updated_at`, plus the snapshot columns
`script_public_key TEXT NOT NULL`, `merchant_pubkey CHAR(64) NOT NULL`, `price_sompi BIGINT NOT NULL`. Index
`ix_channels_merchant_id` on `merchant_id`. CHECKs: `last_settled_sompi <= capacity_sompi`, `last_sequence >= 0`.
03 adds `channels_enabled` (`CHANNELS_ENABLED`, default false) to `Settings`, and `endpoints.channels_enabled BOOLEAN
NOT NULL DEFAULT false` (explicit per-endpoint opt-in).

### Events (through `app.webhooks`)
03 emits `channel.opened {channel_id, slug, capacity_sompi, open_daa}` on insert. `channel.closed {channel_id, close_tx_id,
last_settled_sompi}` and `channel.refunded {channel_id, close_tx_id}` are written transactionally by 03's `SqlChannelStore.mark_channel_spent`
(same payload 02's watcher would pass to the hook, built from the locked row plus `status` and `close_tx_id`) in the same
commit as the status change, and only on a real `open` → closed/refunded transition. The injected hook ignores
`channel.closed` and `channel.refunded` so a later hook call cannot duplicate them. No key material and no voucher
signatures in events.

### 01 rulings (resolved)
1. `artifact_sha256` → `source_sha256` (sha256 of the pinned `channel.sil`) + `compiler_version`; exact script match on open kept.
2. `MAX_MINER_FEE_SOMPI = 2_000_000`, exposed as `max_miner_fee_sompi`.
3. Capacity rule kept as specified (stricter than the contract; safe). 4. Vouchers below the closable threshold are accepted;
   the merchant API surfaces `closable` and `min_closable_settled_sompi`. 5. Snapshot columns adopted in 0014 (approved).
   6. `ix_channels_merchant_id` added. 7. Channels are an explicit per-endpoint opt-in (`endpoints.channels_enabled`,
   default false); both this and `CHANNELS_ENABLED` must be true. 8. No USD field in v1 (KAS only).
Timeout: `open_daa` = funding UTXO `blockDaaScore`; the contract lock is relative (`ageDaa`); voucher cutoff = `open_daa + timeout_daa − 36000`.
Merge order: **#36 first (now on main), then #35**.

### Gateway half (03): routes, payment path, 402 scheme, merchant API, wiring

#### Hard guards
- `CHANNELS_ENABLED` (bool, default `false`). The settings validator refuses to start when it is `true` and `KASPA_NETWORK` is not
  `kaspa:testnet-10` ("CHANNELS_ENABLED is testnet-10 only"). There is no mainnet code path and no private key anywhere.
- Per-endpoint opt-in: `endpoints.channels_enabled` (bool, not null, default `false`; on `EndpointCreate` default false, optional
  on `EndpointUpdate`, present on `EndpointRead`). Params, open and the 402 channel scheme require BOTH the global flag and this
  column to be true. A voucher against an endpoint that is not opted in is `402` `reason=channels_disabled`. Optional
  `channel_price_sompi` on the same CRUD models is specified in "Channel price (KasRelay Phase 3 c1)" below.
- Output 1 of a close pays the treasury PUBLIC address `KASGATE_TREASURY_ADDRESS` (already validated as `kaspatest:` on testnet-10).
- Fee per close = `max(ceil(settled * 10 / 1000), 20_000_000)` sompi to output 1 (`* 15` for channels opened on the earlier
  1.5 % covenant, see the pin above); output 0 = merchant (`settled - fee`). Integer
  sompi only, no floats. Testnet only; mainnet fee is Kyle's decision.
- Channel calls are EXCLUDED from reputation v1 (they write no `settlements` / `prepaid_debits` row) and never write
  `PAYMENT-RESPONSE`. Channel-paid responses DO issue a `kasgate-receipt-v1` with `payment_kind: "channel"` (header
  `X-KasGate-Receipt` or trailer, plus `X-KasGate-Response-Hash`) as specified in the KasRelay Phase 3 channel receipts section.

#### Channel price (KasRelay Phase 3 c1)

Kyle (2026-12-04): channel-paid RPC calls can go below 0.6 KAS on testnet. This subsection is CONTRACTS only; schema, 402 wiring, and the payment path are c2.

Optional `channel_price_sompi` is a lower per-call price for channel payers only (voucher increments). When it is omitted or null, the voucher increment is `price_sompi`. There is no channel-only mode in Phase 3 and no new flag: channel endpoints keep their `kaspa-exact` offer and today's eligibility (`CHANNELS_ENABLED` and `endpoint.channels_enabled` both true, KAS-priced, flat, and not `prepaid_only`). Channel-only (omitting the on-chain 402 offer) is out of scope.

`price_sompi` stays >= 0.6 KAS always (the on-chain minimum is unchanged). When `channel_price_sompi` is set, `1 <= channel_price_sompi <= price_sompi` (and at most `MAX_SOMPI`); otherwise the write is 422. Superseded for writes by the channel red-team fixes below: `40_000_000 <= channel_price_sompi <= price_sompi`, a strict JSON integer. Setting `channel_price_sompi` on a USD, metered, or `prepaid_only` endpoint is 422.

At open, the effective increment (`channel_price_sompi` if set, else `price_sompi`) is snapshotted into the existing `channels.price_sompi`. No new channel column. `check_voucher` keeps using that snapshotted `channel.price_sompi`. `EndpointUpdate` may set or clear (`null`) `channel_price_sompi`; that affects only channels opened afterwards. Already-open channels keep their snapshot.

Exposure (c2): merchant CRUD (`EndpointCreate` / `EndpointUpdate` / `EndpointRead`) carries the stored field (null = omitted). The 402 `kasgate-channel-v1` entry's `price_sompi` and `ChannelParamsOut.price_sompi` are the effective increment. `GET /v1/quote/{slug}` keeps the on-chain `PaymentRequired` amount (`price_sompi`, >= 0.6 KAS) and, when the endpoint is channel-eligible, includes `channel_price_sompi` as that effective channel price (null when not eligible). Catalog (`CatalogEndpoint`, including `/.well-known/x402`) and directory entries do the same: add `channel_price_sompi` as the channel price (effective increment when eligible, otherwise null) without replacing `price_sompi`. OpenAPI import ignores `channel_price_sompi` (imported endpoints leave it null).

Unchanged: on-chain minimum 0.6 KAS; close fee `max(ceil(settled × 1.0%), 0.2 KAS)`; closable at settled >= 0.4 KAS; `CHANNELS_ENABLED` is testnet-10 only; RPC channels stay off (`channels_enabled` stays false on kaspa-node endpoints) until the security review passes. c2 adds migration **0017**: `endpoints.channel_price_sompi BIGINT NULL` with CHECK (`channel_price_sompi IS NULL OR channel_price_sompi >= 1`); `channel_price_sompi <= price_sompi` is enforced in the app. Migration **0016** is reserved for operator-statement indexes. This c1 change adds no migration and no code.

#### Routes
1. `GET /v1/channels/params?slug=` (public, unpaid per-IP limit) -> `ChannelParamsOut` from `channel_params(endpoint,
   merchant.kaspa_address, settings)`. `404 endpoint_not_found` for an unknown/inactive slug; 02's `ChannelError` maps to
   `{error: code, message: detail}` with its `http_status` (`channels_disabled` 404 when the global flag or this
   endpoint's `channels_enabled` is false, `unsupported_price` 422 when the endpoint is opted in but not fixed-KAS priced,
   `payout_not_p2pk_schnorr` 422).
2. `POST /v1/channels` (public, unpaid per-IP limit) body `ChannelOpenIn`. 03 calls `verify_open(engine, lookup, params, body)`
   (`engine` = `KaspaEngine`, `lookup` = `PublicApiLookup` on its own read-only httpx client) and inserts the row ONLY from the
   returned `VerifiedOpen` (`timeout_daa` and `price_sompi` snapshotted from the params; `price_sompi` is the effective channel increment, KasRelay Phase 3 c1), emits `channel.opened` in the same
   transaction, and returns `201 {channel_id}` with `channel_id = covenant_id`. A repeated `(funding_txid, output_index)` or
   covenant is `409 channel_exists`. 409 channel_exists uses the same body as other channel errors: {error: "channel_exists", message: string}. A buyer that has already verified the on-chain funding outpoint against its local record may treat this as idempotent success. 409 not_found_retry remains a retryable wait for the UTXO index. A recover path may rebroadcast the exact stored signed funding transaction if that UTXO is not yet visible; it must not build a new funding transaction. When the global flag or the endpoint opt-in is off: `404 channels_disabled`.
3. Pay: header `X-KasGate-Channel-Voucher` (02's `decode_voucher_header` format). Never forwarded upstream; must be sent alone
   (no other payment header). The gateway reads the node's virtual DAA score, then under `SELECT ... FOR UPDATE` on the channel row
   requires the channel to exist for THIS slug and calls `check_voucher(snapshot, voucher, channel.price_sompi, current_daa)`.
   On success it writes `last_sequence`, `last_settled_sompi`, `last_voucher_sig` and COMMITS (releasing the lock) BEFORE the
   upstream call. An upstream 5xx or a failed upstream call does NOT roll the voucher back (same rule as on-chain pay); a failed
   call is `502 upstream_error`. Concurrent vouchers on one channel are serialized by the row lock: of N vouchers with the same
   sequence exactly one succeeds. The first voucher of a channel is `sequence = 1`.
   Rejection = `402 {error: "channel_payment_rejected", reason: <code>, message, accepts: [<kasgate-channel-v1 entry>]}`;
   `reason` is 02's `VoucherRejected.code`, or `bad_voucher_encoding`, `invalid_payment_header` (combined with another payment
   header), `channel_not_found` (unknown covenant, or a channel of another slug), `channels_disabled`. `503 rpc_unavailable`
   when the DAA score cannot be read (state unchanged). Each rejection counts against the unpaid per-IP rate limit.
4. 402 challenge: when `CHANNELS_ENABLED` and `endpoint.channels_enabled` are both true, and the endpoint is KAS-priced, flat
   and not prepaid-only, `accepts` gets one more entry after the existing ones:
   `{"scheme": "kasgate-channel-v1", "network": "kaspa:testnet-10", "price_sompi": int, "header": "X-KasGate-Channel-Voucher",
   "params_url": "/v1/channels/params?slug=<slug>", "open_url": "/v1/channels"}`. The entry's `price_sompi` is the effective
   channel increment (`channel_price_sompi` if set, else `price_sompi`; KasRelay Phase 3 c1). The `kaspa-exact` offer in the
   same 402 is unchanged and still quotes `price_sompi` (>= 0.6 KAS). Clients skip schemes they do not know.
5. Close: there is NO close or submit route in the gateway. The merchant reads `latest` and the SDK builds, signs and broadcasts.

#### Channel red-team fixes (05's RPC-channel findings at 15d6ffa; 01 rulings; lands with SDK PR #83)

These supersede the lines above where they conflict. No migration.

1. **Signed registration (`kasgate-channel-open-v1`).** `POST /v1/channels` requires `buyer_sig`: 128 lowercase hex, the
   BIP-340 signature by `buyer_pubkey` of
   `digest = SHA256(SHA256(tag) || SHA256(tag) || message)`, `tag = "KasGate-Channel-Open-v1"` (the voucher construction with
   its own tag, so a registration signature is never a valid voucher and vice versa). `message` is eight lines joined by
   `\n` with no extra newline after the eighth line, ASCII:
   `kasgate-channel-open-v1`, `testnet-10`, `slug`, `funding_txid` (64 lowercase hex), `output_index` (decimal, no leading
   zeros), `buyer_pubkey` (64 lowercase hex), `capacity_sompi` (decimal), `merchant_pubkey` exactly as the request sends it
   (64 lowercase hex, or an EMPTY line when the request omits it; then line 7 and line 8 are separated by one `\n`
   and the message ends in that single trailing LF). Shared vectors:
   `packages/buyer-sdk/tests/vectors/channel_open_v1.json` (copied byte-for-byte to
   `apps/gateway/tests/fixtures/channel_open_v1.json`). The gateway checks the signature right after the endpoint lookup and
   the channels opt-in check (`404 endpoint_not_found` / `404 channels_disabled` come first), before the private-key binding
   is resolved or any derived key substituted, before any chain lookup and before anything is recorded. A missing, null,
   malformed (not 128 lowercase hex) or non-verifying `buyer_sig` is `422 {error: "channel_open_signature_invalid",
   message}`; a `buyer_sig` that is not a JSON string is FastAPI's generic 422 (strict body). `merchant_pubkey` stays optional
   on ordinary endpoints (when sent it must be the endpoint's static key, `422 merchant_pubkey_mismatch`) and required on
   Private 402 endpoints.
2. **Price echo and pin.** Optional `expected_price_sompi` (strict integer, 1..2^63-1, not signed): when present and not equal
   to the price the channel would be snapshotted at (the effective increment), the open is `422 {error: "price_mismatch",
   message}` and nothing is recorded (checked before `verify_open`). `201` is `{channel_id, slug, price_sompi}` (the
   recorded slug and snapshot price). `409 channel_exists` is `{error: "channel_exists", message, slug, price_sompi}` with the
   RECORDED channel's slug and snapshot price only, returned only when the caller's signed `buyer_pubkey` is the recorded
   channel's `buyer_pubkey` (both the pre-insert check and the insert race); any other caller gets the plain
   `{error: "channel_exists", message}`, so a probe signed with another key cannot map a funding outpoint to its slug or
   price. It is answered for a validly signed request whose funding outpoint is
   already recorded (checked before the price pin, so a recovery after a price change still gets the 409) and for an insert
   race on the unique indexes. Buyers treat a 409 as success only when `slug` and `price_sompi` equal what they asked for.
3. **Channel price floor (01 ruling).** `channel_price_sompi` on `EndpointCreate` and `EndpointUpdate` must be at least
   `40_000_000` sompi (0.4 KAS, `min_closable_settled_sompi()`), so the first voucher on any channel is closable; below it
   the write is 422 (`channel_price_sompi must be at least 40000000 sompi ...`). The DB check (`>= 1`) is unchanged and rows
   written before the floor keep working; a PATCH that does not send `channel_price_sompi` does not re-check them.
4. **Strict integer.** `channel_price_sompi` is a strict JSON integer on create and update: numeric strings, floats
   (including `1000000.0`) and booleans are 422.
5. **No vouchers after an on-chain close.** Before taking the row lock the voucher path reads the channel's funding outpoint
   and asks the node, concurrently with the virtual DAA read, whether that outpoint is still in the UTXO index
   (`KaspaEngine.channel_funding_unspent`: one `get_utxos_by_addresses` for the covenant's own P2SH address). A spent
   outpoint (close or refund accepted) is `402 channel_not_open` without waiting for the 60 s watcher; the watcher still
   classifies the spend and moves the row. A node failure on either call is `503 rpc_unavailable` with the state unchanged
   (fail closed). A spend that is only in the mempool is not yet seen.
6. **Snapshot price in rejections.** A `402 channel_payment_rejected` on an existing channel quotes that channel's snapshot
   `price_sompi` in its `accepts` entry (the increment its next voucher must add), not the endpoint's current price.
   Rejections without a channel (`channel_not_found`, `bad_voucher_encoding`, `channels_disabled`) still quote the
   endpoint's current increment.

#### Merchant API
`GET /v1/merchant/channels?limit=50&offset=0` (same paging as `GET /v1/settlements`: `limit` 1..200 default 50, `offset` >= 0;
newest first by `created_at`, then id) -> JSON array of `ChannelRead`. Only the caller's channels.

`ChannelRead`:
```json
{
  "channel_id": "<covenant_id hex32>",
  "covenant_id": "<hex32>",
  "slug": "weather",
  "status": "open",
  "buyer_pubkey": "<hex32>",
  "merchant_pubkey": "<hex32>",
  "script_public_key": "<hex>",
  "capacity_sompi": 500000000,
  "price_sompi": 1000000,
  "funding_tx_id": "<hex32>",
  "output_index": 0,
  "last_sequence": 3,
  "last_settled_sompi": 3000000,
  "close_fee_sompi": 20000000,
  "closable": false,
  "min_closable_settled_sompi": 40000000,
  "open_daa": 1000000,
  "timeout_daa": 864000,
  "close_by_daa": 1828000,
  "refund_after_daa": 1864000,
  "close_by_approx_at": "2026-12-04T11:00:00Z",
  "close_tx_id": null,
  "created_at": "2026-12-03T12:00:00Z",
  "updated_at": "2026-12-03T12:05:00Z"
}
```
- `status`: `open | closed | refunded` (spec enum).
- `merchant_pubkey`: 64 lowercase hex characters (32-byte x-only Schnorr key) snapshotted at open. Never re-derived from
  the merchant's current `kaspa_address`, so a later payout-address change cannot break a close.
- `script_public_key`: lowercase hex of the compiled P2SH script public key (u16 BE version ‖ script) snapshotted at
  open from 02's `VerifiedOpen`. Length is not fixed. Also never re-derived after open.
- `last_settled_sompi`: highest accepted cumulative voucher amount (integer sompi; 0 before the first voucher).
- `close_fee_sompi = close_fee(last_settled_sompi)`; `closable = closable(last_settled_sompi)`, i.e.
  `last_settled_sompi - close_fee_sompi` is at least the contract's 0.2 KAS minimum output.
- `min_closable_settled_sompi`: the smallest `settled_sompi` at which `closable` is true, computed from 02's `close_fee`
  helper (not a hard-coded 0.4 KAS). Under the current fee floor this is 40_000_000 sompi (0.4 KAS): the merchant output after
  the treasury fee must be at least 0.2 KAS. Vouchers below that threshold are still accepted; the close cannot be broadcast
  until settled reaches this value.
- `close_by_daa = open_daa + timeout_daa - 36000` (also the voucher cutoff); `refund_after_daa = open_daa + timeout_daa`.
- `close_by_approx_at`: RFC3339 UTC from `close_by(open_daa, timeout_daa, current_daa).approx_close_by` = now +
  `(close_by_daa - current_daa) / 10` seconds (10 DAA/s on testnet-10). `null` when the channel is not `open` or the node's DAA
  score is unavailable. Approximate only; `close_by_daa` is authoritative.
- `close_tx_id`: the spending txid set by the watcher; `null` while `open`.
- No USD field in v1: channel rows carry no KAS/USD rate snapshot (the spec table is locked), so a USD value "at settlement" cannot
  be computed the way settlements do it. Dashboards may show a live conversion labelled as such.

`GET /v1/merchant/channels/{channel_id}` -> the same `ChannelRead` as the list item (including `status`, `close_tx_id`,
`last_sequence`, and `last_settled_sompi`). `404 channel_not_found` unless the channel belongs to the caller.

`GET /v1/merchant/channels/{channel_id}/latest` -> `404 channel_not_found` unless the channel belongs to the caller, else:
```json
{
  "channel": { "...": "ChannelRead as above" },
  "voucher": {"covenant_id": "<hex32>", "sequence": 3, "settled_sompi": 3000000, "sig": "<hex64>"}
}
```
`voucher` is `null` before the first accepted voucher. It is exactly what the merchant SDK needs for the close.

#### Wiring of 02's seams
- Lifespan (only when `CHANNELS_ENABLED`): `assert_channels_allowed(settings)`, then a task running
  `run_channel_watcher(engine, PublicApiLookup(client), SqlChannelStore, webhook_hook, interval=60.0)`; cancelled on shutdown.
- `SqlChannelStore` (`app/channel_gateway.py`): `list_open_channels()` reads `status='open'` rows; `mark_channel_spent(covenant_id,
  status, close_tx_id)` locks the row, updates only while `open`, and on a real transition enqueues `channel.closed` /
  `channel.refunded` through `app.webhooks.enqueue_event` in the same session and commit, then returns whether it changed.
  The payload matches 02's hook arguments exactly: closed `{channel_id, close_tx_id, last_settled_sompi}`, refunded
  `{channel_id, close_tx_id}` (every field is on the locked row or in the call).
- `webhook_hook(event_type, data)` (`ChannelEventHook`): a no-op for `channel.closed` and `channel.refunded` (already written
  by the store, so a crash between `mark_channel_spent` and the hook cannot lose or later duplicate the event). Any other
  event type is still forwarded through `app.webhooks.enqueue_event`. `channel.*` types join the webhook event vocabulary
  (`webhook_events.event_type_known` widened in `0014_channels`).
- Exclusions (v1, known limitation): channel calls write no `settlements` / `prepaid_debits` row, so reputation v1 never counts
  them, and they carry no `PAYMENT-RESPONSE`. Channel-paid signed receipts are specified in "Channel-paid receipts
  (kasgate-receipt-v1, Phase 3)" above; they are not nested in `PAYMENT-RESPONSE` or `X-KasGate-Prepaid-Receipt`.
  `X-KasGate-Response-Hash` is still sent on buffered bodies.

### JS channel.sil artifact (`packages/js-client`)

The buyer SDK does not ship a SilverScript compiler. `packages/js-client/src/channel-script.ts`, generated from
`packages/js-client/scripts/channel-template.json`, is the JS artifact of the locked `app/channels/channel.sil`.
It renders the redeem script by splicing constructor-argument pushes into a 334-byte constant skeleton and is
byte-identical to `silverscript.compile` / `silverc` (silverscript-lang 1.0.2 @7eb0463, also the SilverScript
bundled in kaspa 2.1.0). The source pin is the same as the gateway:

`source_sha256 = 239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338`.

The earlier 1.5 % skeleton is kept as `scripts/channel-template-v1-150bps.json` (`LEGACY_PARTS_150BPS`, pin
`16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221`) and rendered with `renderChannelRedeem(args, { sourceSha256 })` for a channel
opened on it; `closeFeeBpsForSource` maps a pin to 100 or 150 bps.

Constructor argument order (matches `channel.sil`): `(buyer, seller, treasury_spk, network, timeout_age_daa, max_miner_fee)`.
Slot counts in the redeem script: buyer ×3, seller ×2, treasury_spk ×1, network ×1, timeout_daa ×1, max_miner_fee ×2.

Push encodings:
- Byte arguments (buyer, seller, treasury_spk, network) are always length-prefixed. There is no OP_N shortcut:
  network `0x02` is `01 02`, not `OP_2`. Empty is `OP_0`; longer data uses PUSHDATA1/2/4 (`0x4c`/`0x4d`/`0x4e`).
- Integer arguments (`timeout_daa`, `max_miner_fee`) use a minimal script-number push: `0` → `OP_0`, `-1` → `OP_1NEGATE`,
  `1..16` → `OP_1..OP_16`, otherwise `len ||` little-endian sign-magnitude, with a pad byte (`0x00`, or `0x80` if negative)
  when the top bit of the top byte is set. Example: 128 → `02 80 00`, 864000 → `03 00 2f 0d`, 2_000_000 → `03 80 84 1e`.

Pinned-case offsets in the 550-byte redeem (P2PK treasury of 36 bytes, `network = 0x02`, `timeout_daa = 864000`,
`max_miner_fee = 2_000_000`). Each offset is the index of the push length byte (the first byte of that argument's
push encoding), not the first payload byte. For a 32-byte key the length byte is `0x20` and the key starts at
offset+1; for `network`, the length byte `0x01` is at 172 and the network byte is at 173. Offsets: seller @ 41
(33 bytes), network @ 172 (`01 02`), buyer @ 191 (33), seller @ 276 (33), treasury_spk @ 335 (37),
max_miner_fee @ 380 (`03 80 84 1e`), buyer @ 396 (33), max_miner_fee @ 441 (`03 80 84 1e`),
timeout_daa @ 493 (`03 00 2f 0d`), buyer @ 509 (33). Length is
`334 + 33×5 + len(push(treasury_spk)) + 2 + len(push_int(timeout_daa)) + 2×len(push_int(max_miner_fee))`.
Offsets after a variable-length push shift by the change in that push's size; no jump offsets inside the skeleton
depend on the arguments.

The renderer and address helpers refuse anything but testnet-10: `network` must be `0x02`, and P2SH / payload address
encoding uses the `kaspatest:` prefix only (mainnet `0x01` / `kaspa:` throws). The JS caller must still enforce the
gateway pins for `treasury_spk` (script public key of `KASGATE_TREASURY_ADDRESS`), `timeout_daa` (864000) and
`max_miner_fee` (2_000_000) from `ChannelParams`; only `buyer` and `seller` vary per channel. Shared fixtures:
`tests/fixtures/channel-script/`.

## CONTRACT kasgate-operator-statement-v1 — merchant operator statement (KasRelay Phase 3 a1)

Reporting only. Testnet. No custody, no payout queue, and no holding or re-sending of KAS. Do not change fee %, treasury, fee wallets, or mainnet settings. Computed from existing tables; no new table and no migration. Models and the loader live in `app/statement.py` (strict Pydantic v2). `GET /v1/statement` is implemented in a2.

### What it is
A merchant-authenticated statement of money that already moved, for operator reporting (including `kaspa-node` endpoints) and for closed or refunded channels (which never write a `settlements` row). Prepaid is counted at deposit, not per debit.

### Authorization (a2)
`GET /v1/statement` (Bearer, same merchant auth as `GET /v1/settlements`). The caller sees only rows whose `merchant_id` is their own. Unauthenticated requests are 401. A `slug` that is not the caller's, or a `kind` that matches none of their endpoints, yields an empty page and zero totals — not a 404 — so the response cannot be used to probe another merchant's slugs.

### Query params (a2)
Same names and UTC period rules as `GET /v1/analytics` / `GET /v1/tax-report.csv`, and the same paging as `GET /v1/settlements`:

- `start`, `end`: optional UTC datetimes. Omitted `end` defaults to now; omitted `start` defaults to `end - 30 days` (`DEFAULT_ANALYTICS_WINDOW_DAYS`). The window is `occurred_at >= start AND occurred_at < end`. `start` must be before `end` (422 otherwise).
- `slug`: optional endpoint slug (`SLUG_RE`). Restricts the union to that slug.
- `kind`: optional, the literal `kaspa-node` only. Restricts the union to endpoints whose current `agent_roles` contains `kaspa-node`. Combined with `slug`, both must match.
- `limit`: 1..200, default 50; `offset`: >= 0, default 0.

### Sources (no new table)
The page is the union of three existing sources, each scoped to the caller and the filters above:

1. **On-chain settlement.** `settlements` with `status = 'settled'` whose `settlement_id` is not in `prepaid_deposits` (a prepaid deposit already writes a settlement row; it must not be counted twice). Amounts are the stored `amount_sompi` (gross), `fee_amount_sompi` (fee), `merchant_amount_sompi` (net), including kaspa-exact-v2 rows whose fee is 0. `tx_id` is `settlements.tx_id`. `occurred_at` is `settled_at` (fallback `created_at`). Join `endpoints` on `endpoint_id` for `slug` and the `kind` filter.
2. **Prepaid deposit.** `prepaid_deposits` (the deposit *is* the revenue event; `prepaid_debits` never appear). Amounts are the stored `deposit_sompi`, `fee_sompi`, `credit_sompi`. `tx_id` is `prepaid_deposits.tx_id`. `occurred_at` is `created_at`. `prepaid_deposits` has no `slug` column: join `prepaid_deposits.settlement_id` -> `settlements.endpoint_id` -> `endpoints` for `slug` and the `kind` filter.
3. **Channel close or refund.** `channels` with `status IN ('closed', 'refunded')` and a non-null `close_tx_id`. `tx_id` is `close_tx_id`. `channel_id` is `covenant_id`. `occurred_at` is `updated_at` (there is no `closed_at` column; v1 does not add a migration). Closed or refunded channel rows must not be updated after close, because `updated_at` is the statement event time. A later update would change `updated_at` and can move the row between statement periods; a `closed_at` column is a possible later addition. Join `endpoints` on `slug` for the `kind` filter. Amounts come from `channel_statement_amounts(status, last_settled_sompi)` in `app/statement.py`, which uses a3's `close_figures` (itself derived from the existing `close_fee`) and does not invent a fee formula:
   - `channel_close`: amounts come from a3's `close_figures(last_settled_sompi)` (itself derived from the existing `close_fee`): gross = settled, fee = treasury output 1, net = merchant output 0. An infeasible close (`close_figures` raises) is not given invented amounts: `GET /v1/statement` returns 500 with detail `statement data error: channel <covenant_id> close is <code>` for any such row in the filtered period, even if that row is off the current page, so totals cannot silently omit it.
   - `channel_refund`: a timeout refund pays neither the merchant nor the treasury, so gross, fee, and net are 0. `last_settled_sompi` remains on the row as the vouchered amount for context.

Open channels, pending or rejected settlements, prepaid debits, prepaid refunds, failed-delivery credits, and trials are out of scope.

### Row and response shape
Each row is `OperatorStatementRow`: `{type, occurred_at, slug, tx_id, gross_sompi, fee_sompi, net_sompi}` plus `{channel_id, last_settled_sompi}` on channel rows only (null / omitted on the other types). `type` is `on_chain_settlement` | `prepaid_deposit` | `channel_close` | `channel_refund`. All amounts are integer sompi; `gross_sompi = fee_sompi + net_sompi`. No USD field (channel rows have no KAS/USD snapshot, and the statement stays sompi-only so mixed types stay consistent).

The response is `OperatorStatement`: `{period_start, period_end, limit, offset, totals, rows}`. `totals` (`OperatorStatementTotals`) is over the **full filtered period**, not the current page: `{row_count, gross_sompi, fee_sompi, net_sompi}`. `rows` is one page, ordered by `occurred_at` descending, then `tx_id` descending, then `type` ASC (the type direction is explicit so pages stay stable).

### CSV
The Phase 3 spec does not ask for a CSV of this statement. a2 does not add one. Merchants already have `GET /v1/tax-report.csv` for settled on-chain payments (including prepaid-deposit settlement rows).

### Out of scope
Fee percentage, treasury address, fee wallets, mainnet settings, a new table or migration, custody or payout broadcast, prepaid debits, and seller reputation.


## CONTRACT kasgate-private-402-v1 — Private 402 (Phase 4A, PR 1)

Docs only. Testnet-10 only. No mainnet, no fee % change, no treasury or fee-wallet change. This section adds no code and no migration; the endpoint columns below arrive in migration **0018** (Phase 4A PR 2). Payment verification is unchanged: only request and response **bodies** are encrypted, between the buyer and the seller, through a gateway that relays them unchanged. Request envelopes are encrypted to the seller's X25519 public key. Response envelopes use an HPKE Auth-style construction (not a signature): only the holder of the X25519 private key matching the key the buyer was given can produce a response the buyer accepts. The gateway sees ciphertext only.

**Threat model (4A):** passive observers and an honest-but-curious gateway that relays messages unchanged. An active gateway, or an active on-path attacker, that swaps keys is out of scope for 4A. Buyer-side checks against key substitution:
- The SDK MAY support optional pinning of `seller_pub`/`kid` supplied out of band. A pinned key that differs from the gateway's copy fails closed.
- The buyer checks that the pubkey is 32 bytes and that `kid` equals the first 16 lowercase hex chars of SHA-256(raw pubkey). This `kid` check is an integrity check on the published copy, not authentication: a gateway that substitutes both `pubkey` and `kid` passes it (only pinning detects that).
- If more than one copy of `private402` is visible (`PAYMENT-REQUIRED`, 402 body, directory, catalog) and the copies differ, the buyer fails closed.

### Seller key and endpoint fields
- A seller or KasRelay node that wants Private 402 generates an X25519 keypair on its own machine. The private key never leaves the seller and is never sent to the gateway.
- Endpoint fields (migration 0018, PR 2; documented here only):
  - `private_402_enabled BOOLEAN NOT NULL DEFAULT false`
  - `private_pubkey TEXT NULL`: X25519 public key, 64 lowercase hex (32 bytes).
  - `private_hd_xpub TEXT NULL`: the seller's account-level watch-only extended public key (see HD-derived addresses).
  - Check: `private_402_enabled` implies both `private_pubkey` and `private_hd_xpub` are present. The existing unique `ix_endpoints_slug` covers lookups; no new index unless a query filters on these columns.
- Enable rules:
  - Enabling is rejected with 422 `private_testnet_only` unless the gateway network is `kaspa:testnet-10`.
  - Private 402 is allowed on fixed-price KAS endpoints only in 4A. A `prepaid_only` endpoint with a fixed KAS price counts as fixed-price KAS and is allowed. USD and metered endpoints are rejected with 422 `private_unsupported`.
- Responses on a Private 402 call are always buffered: the seller helper buffers and encrypts the whole response, and the gateway buffers the encrypted response and never streams it. If the buffered response exceeds the existing upstream response size limit (`MAX_RESPONSE_BODY_BYTES`), the existing oversized behaviour applies (502 `upstream_response_too_large`, a plaintext gateway error), which the SDK raises as `PrivateResponseInvalid`.
- If the upstream returns a 1xx, 204, 205 or 304, the seller helper returns HTTP 200 with an envelope and an empty `b`, and `h` carries an optional `"upstream-status"` (the upstream's original status as a 3-digit decimal string). `upstream-status` describes that outer 200 envelope: the response AAD `status` is the outer HTTP status (`200`), never `upstream-status`.

### Metadata publication
When Private 402 is enabled, the endpoint publishes `private402 = {v: 1, pubkey, kid}` under that field name:
- in `/v1/directory` entries;
- in `/v1/catalog` items and `/.well-known/x402` items, per resource;
- in the decoded `PAYMENT-REQUIRED` envelope at `extensions.kasgate.private402`, and also mirrored as an additive top-level `extensions` object (`{"kasgate": {"private402": {v: 1, pubkey, kid}}}`) in the 402 JSON body. Gateway payment-challenge 402s stay plaintext. A `prepaid_only` endpoint's 402 has no `PAYMENT-REQUIRED` header, so for a `prepaid_only` private endpoint `private402` is carried only in the top-level `extensions` object of the 402 JSON body.

When Private 402 is disabled, `private402` is omitted entirely, never `null`.

`pubkey` is `private_pubkey` (64 lowercase hex). `kid` = the first 16 lowercase hex chars of SHA-256 over the raw 32 pubkey bytes, not over the hex string. `private_hd_xpub` is not part of this published object.

### Envelope format (`kasgate-private-402-v1`)
Primitives: X25519, HKDF-SHA256, ChaCha20-Poly1305.

The body is UTF-8 JSON. The binary fields are base64url without padding:
```json
{"v":1,"kid":"<16 hex>","epk":"<sender ephemeral X25519 public key, 32 bytes>","n":"<12-byte nonce>","ct":"<ciphertext||16-byte tag>"}
```
- `v`: JSON number `1`.
- `kid`: the endpoint's published kid (16 hex). The response `kid` echoes the request `kid`.
- `epk`: in both directions, the sender's ephemeral X25519 public key for that message (request: the buyer's; response: the seller's `rpk`), so request and response use one parser.
- `n`: 12-byte nonce. `ct`: ciphertext followed by the 16-byte Poly1305 tag.
- Unknown envelope fields: the seller rejects an envelope that carries fields other than `v`, `kid`, `epk`, `n`, `ct`. The gateway shape check ignores unknown fields and forwards the bytes unchanged.

Key derivation:
- **Request (unchanged).** The buyer makes a fresh ephemeral keypair `(esk, epk)` and a fresh nonce per call, so the buyer never resends request envelope bytes. `shared = X25519(esk, seller_pub)`.
  `key_req = HKDF-SHA256(shared, salt = epk || seller_pub, info = "kasgate-private-402-v1 req")`.
- **Response (HPKE Auth-style, not a signature).** The seller makes its own fresh ephemeral keypair `(rsk, rpk)` per response.
  Seller: `dh_ee = X25519(rsk, epk)`, `dh_se = X25519(seller_priv, epk)`.
  Buyer: `dh_ee = X25519(esk, rpk)`, `dh_se = X25519(esk, seller_pub)`.
  Both: `key_resp = HKDF-SHA256(ikm = dh_ee || dh_se, salt = rpk || epk || seller_pub, info = "kasgate-private-402-v1 resp")`, 32-byte output.
- HKDF inputs: `epk`, `seller_pub` and `rpk` in the salt are raw 32-byte values. The info strings are UTF-8. The output length is 32 bytes. The salt is exactly the concatenation given above, with no other salt.
- Every side rejects an all-zero shared secret, on every DH: the request `shared`, `dh_ee` and `dh_se`.
- Fresh ephemeral keys and random nonces per message. A nonce is never reused with the same key (keys are per message).
- Seller-side request replay protection is a non-goal in 4A, because gateway redelivery legitimately resends the same envelope.

AAD (UTF-8, components joined by LF `\n`, with no trailing LF after the last component) binds context so an envelope cannot be moved:
- request AAD = `"kasgate-private-402-v1" \n "req" \n UPPER(method) \n raw path+query \n kid`
- response AAD = `"kasgate-private-402-v1" \n "resp" \n UPPER(method) \n raw path+query \n kid \n status \n sha256(request envelope bytes) hex`

- `raw path+query`: the normalized request target that the receipt `request_sha256` uses: raw path+query as the gateway receives it (e.g. `/p/{slug}?x=1`), with a trailing bare `?` dropped, and no host. The seller takes this value only from the `X-KasGate-Request-Target` header (see blind routing). The buyer never sees `X-KasGate-Request-Target`: it applies the same normalization (drop a trailing bare `?`) to the target it sent, both when building the request AAD and when checking the response AAD.
- Note: CDN path rewriting breaks decryption the same way it breaks receipts today (see the receipt `target` note above).
- `method`: uppercase. `status`: decimal ASCII with no leading zeros (e.g. `200`). `sha256(request envelope bytes) hex`: lowercase hex.

A response is bound to the exact request envelope bytes and the status. Replaying an old response against a new request fails.

Plaintext inside the envelope: JSON `{"h": {"content-type": "..."}, "b": "<base64url original body>"}`, so the original content type survives. The inner `b` is base64url without padding. `h` may contain only `"content-type"` and, in responses only, the optional `"upstream-status"`, both strings; the receiver rejects unknown keys in `h`. `"upstream-status"` is valid only on a response with outer HTTP status 200, and it is a 3-digit decimal string from `100` to `599` (`^[1-5][0-9]{2}$`). When its value is `"402"`, `b` may be non-empty. For any other value, `b` must be empty, and the seller emits it when the upstream returned a 1xx, 204, 205 or 304. Any other combination is a bad `h`, and the buyer raises `PrivateResponseInvalid`. Seller response headers other than content-type are intentionally dropped. The response plaintext has the same shape `{"h": {...}, "b": "..."}`.

Requests with no body (GET, DELETE): the SDK still sends an envelope whose plaintext `b` is empty, so the seller always receives the buyer's `epk`. The shape check applies to that envelope.

Size: the existing `MAX_REQUEST_BODY_BYTES` (10 MiB) applies to the envelope bytes. Oversize returns 413 as today.

Content-Type of an encrypted request or response: `application/kasgate-encrypted+json`.

### Header `X-KasGate-Encrypted`
- `X-KasGate-Encrypted: 1` on the request and on the encrypted response. Any other value is treated as absent. The seller applies the same strict `== 1` rule to `X-KasGate-Encrypted`.
- Behaviour is defined by this header, not by the SDK's `privateMode`: a request with `X-KasGate-Encrypted: 1` is routed blind even if the sending client did not set `privateMode`.
- Payment is unchanged and stays in the clear, because the gateway must verify it: the 402 challenge, `PAYMENT-SIGNATURE`, the channel voucher (`X-KasGate-Channel-Voucher`) and prepaid headers. Payment headers are still stripped before forwarding upstream.
- Gateway payment-challenge 402s are never encrypted (they carry the payment terms and the seller key).
- The seller sets `X-KasGate-Encrypted: 1` and `Content-Type: application/kasgate-encrypted+json` on every response it encrypts, including its own error responses.

### Gateway: blind routing and envelope shape check
- With `X-KasGate-Encrypted: 1` on an endpoint with Private 402 enabled, the gateway checks only the envelope shape, with no decryption: the body parses as the envelope JSON, `v == 1`, `kid` equals the endpoint's published `kid`, and the decoded fields have the right lengths (`epk` 32 bytes, `n` 12 bytes, `ct` at least 16 bytes). Unknown fields are ignored. It forwards the envelope bytes unchanged and returns the upstream bytes unchanged.
- The gateway forwards `X-KasGate-Encrypted` upstream and continues to drop IP and forwarding headers (already in `_DROPPED_REQUEST_HEADERS`).
- The gateway strips `X-KasGate-Request-Target` and `X-KasGate-Private-Index` from client requests unconditionally, case-insensitively, and every copy. For encrypted requests, the gateway then adds its own `X-KasGate-Request-Target` and forwards it upstream; because every client copy is stripped first, the seller sees exactly one. Its value is the normalized request target that the receipt `request_sha256` uses: raw path+query, with a trailing bare `?` dropped. The seller takes the AAD target only from this header. When `X-KasGate-Request-Target` is missing, the seller returns 400 `private_request_target_missing` as plaintext JSON: it cannot build the response AAD without the target, so it cannot encrypt that error. The SDK's fail-closed rule turns it into `PrivateResponseInvalid`.
- HEAD or OPTIONS with `X-KasGate-Encrypted: 1` on an endpoint with Private 402 enabled gets 400 `private_method_unsupported` from the gateway.
- Check order: the enabled check comes first. If the endpoint has Private 402 disabled, a request with `X-KasGate-Encrypted: 1` returns 400 `private_not_enabled` before any envelope check. On a disabled endpoint, an encrypted HEAD or OPTIONS also gets 400 `private_not_enabled`. The method check (400 `private_method_unsupported`) applies only when Private 402 is enabled. The enabled check, the method check and the envelope shape check all run before any 402 is issued and before any payment header is read or verified, so a rejected encrypted request mints no nonce and spends no payment.
- On an endpoint with Private 402 enabled, an encrypted request (`X-KasGate-Encrypted: 1`) whose HTTP body is empty, or whose body fails the shape check (bad JSON, `v != 1`, kid mismatch, bad base64url, wrong field lengths), returns 400 `private_envelope_invalid`.
- Gateway-generated errors (402, 4xx, 502 `upstream_error`) stay plaintext JSON, as today.
- A seller-side AEAD failure, unknown envelope fields, or a bad `h` returns an encrypted 400 `private_envelope_invalid`.
- If the seller cannot derive the response key (an `epk` that is not a usable X25519 public key, or an all-zero DH result), it cannot encrypt the error either, so it returns 400 `private_envelope_invalid` as plaintext JSON. The SDK's fail-closed rule turns it into `PrivateResponseInvalid`.

### Seller and SDK behaviour (rulings of 10 Dec 19:48 ICT)
Behaviour of the seller helper and the SDK; the gateway code does not change for these.
- A request whose `kid` does not match the seller's `kid` gets a plaintext 400 `private_envelope_invalid` (the seller does not open it).
- If the seller's handler answers 402 on an opened private request, the seller returns HTTP 200 with an encrypted envelope. It keeps the handler body and content-type and sets `h["upstream-status"] = "402"`. Other handler headers are dropped.
- If the handler raises on a request the seller has opened, the seller returns an encrypted 500 `internal_error` (`X-KasGate-Encrypted: 1`, bound by the response AAD like any other encrypted response).
- Private requests never follow redirects: the SDK does not follow a 3xx on a private call and surfaces it as an error.
- Key discovery uses only the catalog, the directory, the SDK cache and a pin supplied out of band. The SDK never sends a plaintext probe request to learn the key. `private402` copies that arrive in a 402 answering the buyer's own encrypted request are still compared with the discovered copy (see the threat model), but are never the source of the key.

### Receipts
Receipts stay `kasgate-receipt-v1` with no new fields and no new scheme. For encrypted calls they are hashed over the ciphertext:
- `request_sha256 = SHA-256(METHOD \n target \n sha256(raw_body).hex)`; for an encrypted call `raw_body` is the request envelope bytes as received. No change.
- `response_sha256` and `X-KasGate-Response-Hash` are SHA-256 of the exact body bytes sent to the client, which are the response envelope bytes. No change to the gateway.
- SDK (Phase 4A PRs 4 and 5): `verify_receipt` for a private call hashes the envelope bytes as received, before decryption: it hashes the response envelope bytes as received whenever the response carried `X-KasGate-Encrypted: 1`. Existing receipts and verifiers are byte-compatible.
- Receipt lookup `GET /v1/receipts/{id}` is unchanged and reveals no plaintext.

### SDK fail-closed (Phase 4A PRs 4 and 5)
- If the request was encrypted, any non-402 response that lacks `X-KasGate-Encrypted: 1`, or that fails decryption or AAD verification, is raised as `PrivateResponseInvalid`. Plaintext non-402 responses to an encrypted request are surfaced as errors, never as data. `PrivateResponseInvalid` carries the HTTP status and the gateway error code.

### Logging
- For encrypted requests, no request or response body, envelope or plaintext, is logged at any level.
- The caller IP is not logged for encrypted requests: application logs omit it, and the rate limiter keys encrypted requests on `HMAC-SHA256(daily rotating process secret, ip)` instead of the raw IP, so Redis holds no raw IP for them.
- Access logs of the reverse proxy or CDN are outside the gateway and may still record IPs. Runbook note only (an operator setting); Cloudflare rules are not changed in this rollout.

### Gateway implementation notes (Phase 4A PR 2)
- Migration `0018_private_402` adds `private_402_enabled`, `private_pubkey`, `private_hd_xpub` and `private_hd_next_index BIGINT NOT NULL DEFAULT 0` (check `0..2^31`; `2^31` means exhausted) to `endpoints`, and `private_hd_index BIGINT NULL` (check `0..2^31-1`) to `channels`. Checks: enabled implies both keys, `private_pubkey` is 64 lowercase hex. No new index.
- The merchant API (`POST /v1/endpoints`, `PATCH /v1/endpoints/{id}`) accepts and returns `private_402_enabled`, `private_pubkey` and `private_hd_xpub`; `private_hd_next_index` is not exposed. Enable rules are checked on the merged row. The 422 body for a `private_*` code is `{"detail": "<message>", "error": "<code>"}`. Enabling without both keys is 422 `private_keys_required`.
- PR 2 shipped fail-closed (Private 402 only on `prepaid_only` endpoints, 503 `private_addresses_unavailable`, no channels on private endpoints). PR 3 removes that limit; see "Gateway implementation notes (Phase 4A PR 3)" below.
- `X-KasGate-Encrypted` counts as present only as exactly one copy with value `1`. The gateway strips every client copy of `X-KasGate-Encrypted` too, and for an encrypted request forwards exactly one `X-KasGate-Encrypted: 1`. Merchant-configured upstream headers with these names are dropped as well.
- The shape check also refuses non-UTF-8 bodies, non-canonical base64url and duplicate JSON keys (400 `private_envelope_invalid`). It also rejects a `v` that is not the integer `1`: `1.0` and `true` are refused.
- `private_pubkey` is rejected on save when it is a low-order X25519 point (the all-zero key, `u = 1`, `u = p-1`, the two order-8 points and every non-canonical encoding of them: the top bit is ignored and `u` is reduced modulo `p`). It is the standard 422 field-validation error, not a `private_*` code.
- Every 402 that offers a prepaid_only private endpoint carries `private402` in the top-level `extensions` of its JSON body: `/p/{slug}`, `GET /v1/quote/{slug}` and the `insufficient_balance` 402 of `POST /v1/prepaid/challenge`. Not covered: `trial_exhausted` on the trial routes (no payment offer) and the `/v1/prepaid/deposits` payment errors (a deposit is not a Private 402 call; the deposit `payTo` is the seller's static merchant address, so deposits link to it).
- Logging and IP: for a request with `X-KasGate-Encrypted: 1` the gateway replaces the caller IP with its hashed rate-limit subject (`iph:<HMAC-SHA256 hex>`) before any route runs and clears the ASGI client, so neither application logs nor the gateway server's access log can record it. The secret is random per process and rotates at UTC midnight. The middleware runs for every route, so it also clears the client outside `/p`: the faucet sees `ip=unknown` for a caller that sends the encrypted header. With several workers (uvicorn `--workers 2`) or replicas the effective rate limit for encrypted callers is higher, because each worker has its own secret and counts separately. Both are acceptable on testnet-10.

### HD-derived per-session / per-channel seller receive addresses
- The seller supplies an account-level extended public key for testnet-10 (`private_hd_xpub`), watch-only. The gateway never receives a seed or private key.
- Path: account xpub at `m/44'/111111'/0'`; derived receive address = non-hardened child `0/i` (external chain), encoded as a `kaspatest:` P2PK address. Confirmed by 02 against kaspa 2.1.0 (Python and WASM): import with `XPub(s)`, derive with `derive_path("m/0/i")`, encode the address with `.to_address("testnet")` (Phase 4A PR 3).
- **Per session (on-chain paid call).** When issuing a 402 for a private endpoint, allocate the next unused index `i` (atomic increment of `private_hd_next_index`, migration 0018, `BIGINT NOT NULL DEFAULT 0`), store `nonce -> derived address` in Redis with the quote TTL, and put the derived address in `payTo`. Settlement verifies that output 0 equals the address bound to that nonce. Output 1 stays the treasury. The fee is unchanged. Every 402 that carries an on-chain offer for a private endpoint that is not `prepaid_only` allocates the next index, because the gateway cannot know at 402 time whether the buyer will pay on-chain or by prepaid debit and `payTo` has to be in the on-chain offer; if the buyer then pays by prepaid debit, that address goes unused, which is an allowed gap.
- A request carrying a valid prepaid debit gets no 402 and allocates no index. A failed debit returns the normal 402. On a non-`prepaid_only` private endpoint, that 402 carries an on-chain offer and allocates an index.
- `GET /v1/quote/{slug}` mints a payable nonce with `payTo`, so it allocates an index the same way.
- Unpaid 402s consume indexes, and gaps are allowed.
- On a paid on-chain call, the gateway forwards `X-KasGate-Private-Index` (decimal) upstream, so the seller learns the index. Client-sent copies are stripped.
- Seller rule: the seller records every index it receives in `X-KasGate-Private-Index` (per-session payments and channel-paid calls). For a channel it can also recover the index from the channel's `merchant_pubkey` alone (ruling L-A): derive the x-only key of `m/0/i` for `i = 0, 1, 2, ...` until it matches, stop at `2^31-1`, and fail closed (treat the channel as not its own) when nothing matches. It checks the derived address of each recorded index on chain, and it does not rely on a fixed gap-limit scan. Burned or unused indexes therefore cannot hide a payment.
- **Per channel.** For a private endpoint that is not `prepaid_only`, the gateway allocates the next index for each channel and stores it on the channel row (`channels.private_hd_index BIGINT NULL`). The channel params use the derived address's x-only pubkey as `merchant_pubkey`, so the close pays the per-channel address. The seller signs the close with the derived private key locally. The index is never exposed to buyers: it is not in the channel params, the open response or any buyer-facing body. On every channel-paid call to a private endpoint, the gateway forwards `X-KasGate-Private-Index` (decimal, exactly one copy; client copies are stripped) upstream. Because the buyer needs `merchant_pubkey` before it funds the covenant, the index is allocated at `GET /v1/channels/params` (see the PR 3 notes).
- On save, `private_hd_xpub` must have `depth == 3` and `child_number == 0x80000000` (the account level `m/44'/111111'/0'`). The `kpub` and `ktub` prefixes are accepted; extended private keys are rejected. Every rejected `private_hd_xpub` is 422 `private_hd_xpub_invalid`: bad encoding, a prefix other than `kpub`/`ktub`, an extended private key, or a depth/`child_number` mismatch.
- The index `i` is a strict integer in `0..2^31-1`. When `private_hd_next_index` would pass `2^31-1`, the gateway refuses to issue new derived addresses with 503 `private_addresses_exhausted`. It never wraps or reuses an index.
- Indexes are never reused. Gaps are allowed.
- **Decision (spec open points):** per-session derived addresses apply only to Private 402 endpoints in 4A, not to non-private endpoints.
- A `prepaid_only` private endpoint gets no derived addresses: a prepaid debit makes no on-chain payment, and `prepaid_only` endpoints are not channel-eligible, so there is no per-session `payTo` and no per-channel address. No index is allocated for prepaid debits. `private_hd_xpub` is still required to enable Private 402, for uniformity.
- Public test vector (throwaway mnemonic), fixture reference for PR 3: xpub `kpub2J6TELreGqzHDnLhBTPoeLtXk8JU4kqGDuTewqGpgh9Dbju83DWuhbuSd8Tha5DeGTt3QHy2BouW5Vrj1A25qieWCikmGanFrcfM5RzFP54`; `i=0` `kaspatest:qrrg3turpmj0a07puu2aetykrlrrucayl6a688v48fc08frjxce0qzyrpq8xr`; `i=1` `kaspatest:qzrx3r2u9dyku4wssn6h8fhcv30y8s643eqswls5tx9ecqrv8tklx6tcvk70j`.
- Privacy note: this unlinks payments on-chain from one static seller address. It does not hide amounts, and it does not hide the payer.

### Gateway implementation notes (Phase 4A PR 3)
- Migration `0019_private_hd_addresses` adds `settlements.private_hd_index BIGINT NULL` (check `NULL or 0..2^31-1`), so a redelivery forwards the same `X-KasGate-Private-Index`, and the unique partial index `uq_channels_slug_private_hd_index` on `channels(slug, private_hd_index) WHERE private_hd_index IS NOT NULL`.
- Private 402 may be enabled on endpoints that are not `prepaid_only` (the PR 2 422 `private_unsupported` for them and the 503 `private_addresses_unavailable` are gone). USD and metered endpoints are still 422 `private_unsupported`.
- Allocation is one atomic `UPDATE endpoints SET private_hd_next_index = private_hd_next_index + 1 ... WHERE private_hd_next_index <= 2^31-1 RETURNING` in its own committed transaction; the index used is the returned value minus one. When the counter is at `2^31`, the answer is 503 `private_addresses_exhausted` (with `Retry-After`) on `/p/{slug}`, `GET /v1/quote/{slug}` and `GET /v1/channels/params`; no offer is issued. Derivation refuses any network but testnet-10.
- Per session: one allocation per gateway 402 (and per quote). The v1 (`kaspa-exact-v1`), k402 (`kaspa-utxo`) and `kaspa-exact-v2` offers of that 402 share the derived `payTo`. Each stored offer record (nonce, k402 payment id, exact-v2 key) carries the binding `{index, address, xonlyPubkey}` for the quote TTL.
- Settlement: before any lock, verification or submit, the gateway checks that the stored offer's `payTo` equals the bound address; the engine then checks output 0 against that `payTo` (a payment whose output 0 pays any other address, including the static merchant address, is `invalid_fee_split`). An offer for an endpoint that is private now but carries no binding (minted before Private 402 was enabled) is refused with 402 `payment_expired`. An offer bound while the endpoint was private is still honoured after disabling. Output 1 stays the treasury and the fee is unchanged. The settlement row records the bound address as `merchant_address` and the index in `private_hd_index`.
- Paid on-chain calls (and redeliveries) forward exactly one `X-KasGate-Private-Index` (decimal); prepaid and trial calls forward none.
- Per channel: `GET /v1/channels/params?slug=` on a private endpoint allocates an index, binds `{slug, merchant_pubkey} -> index` in Redis for 24 hours, and returns the derived x-only key as `merchant_pubkey` with `Cache-Control: no-store`. `POST /v1/channels` for a private endpoint must echo it in the new optional body field `merchant_pubkey` (64 lowercase hex); a missing, unknown, expired or already-used key, or one the current xpub no longer derives at the bound index, is 422 `private_channel_key_unknown`. The binding is consumed on a successful open. On non-private endpoints `merchant_pubkey` stays optional; when sent it must equal the static key (422 `merchant_pubkey_mismatch`).
- `PAYMENT-REQUIRED` now carries `extensions.kasgate.private402` for private endpoints, next to `payment-identifier`. Only gateway-generated 402s are decorated with `private402`; a 402 returned by the seller's upstream is relayed unchanged.
- `private_hd_next_index` is per endpoint. Two endpoints configured with the same xpub would derive the same addresses; sellers should use one account xpub per endpoint.

## CONTRACT kasgate-gatekeeper-api-v1 — GateKeeper paid 402 API, canary and health feed (testnet-10, PR 2)

Service `apps/gatekeeper` (FastAPI, `gatekeeper.app:create_app`, module-level `app`). Testnet-10 only: every payload that names a network says `kaspa:testnet-10`, mainnet `kaspa:` addresses are refused with 422, and PR 1's settings refuse mainnet REST endpoints.

### Deployment shape
- Container listens on `8403`; `apps/gatekeeper/compose.yml` publishes `127.0.0.1:8403:8403` only, mounts `GATEKEEPER_DATA_DIR` (`/data`), runs as uid 10001, read-only root, `cap_drop: [ALL]`. No secret or token is written in the image or the compose file.
- Buyers reach the paid routes only through the KasGate gateway at `/p/gatekeeper/...`. The endpoint's upstream is the protected origin path `/_gatekeeper/` (nginx location with a loopback / docker allow-list) proxying to `127.0.0.1:8403`, and the `X-GateKeeper-Origin-Token` header is added on that hop.
- Every route also answers with a leading `/_gatekeeper` prefix, so nginx may proxy with or without stripping it.
- One uvicorn worker: each process runs one canary loop.

### Routes
| Route | Paid | Response |
| --- | --- | --- |
| `GET /healthz` | free | `{"status":"ok","service":"kasgate-gatekeeper","network":"kaspa:testnet-10"}` |
| `GET /v1/gatekeeper/health` | free | `PublicHealthFeed` |
| `GET /v1/gatekeeper/openapi.json` | free | OpenAPI 3.1 schema (`/docs`, `/redoc`, `/openapi.json` are off) |
| `GET /v1/gatekeeper/l1/network` | paid | PR 1 `NetworkStatus` |
| `GET /v1/gatekeeper/l1/fees` | paid | PR 1 `FeeEstimate` |
| `GET /v1/gatekeeper/l1/address/{address}` | paid | PR 1 `AddressSummary` (`kaspatest:` only, lowercased) |
| `GET /v1/gatekeeper/l1/tx/{tx_id}` | paid | PR 1 `TxSummary` (64 hex, lowercased) |
| `POST /v1/gatekeeper/route` | paid | `RouteResult` (PR 4 shape) |

Errors are `{"error": <code>, "message": <text>}` with `Cache-Control: no-store`. Messages are generic: no upstream URL or upstream text is echoed.
- L1: `invalid_address` / `mainnet_address_forbidden` / `invalid_tx_id` 422 (checked before any upstream call), `not_found` 404 (`L1NotFoundError`), `invalid_request` 422 (`ConfigError`), `l1_timeout` 504, `l1_unavailable` 502 (`L1DataError`, anything else) or 503 (no L1 client).
- Route: `router_unavailable` 503 (no router wired), PR 4 `SpendDeniedError` 429 (its code: `spend_guard_denied`, `circuit_open`), PR 4 `RouteError` 503 for `no_candidates`, `wrong_network`, `no_healthy_candidates`, `over_cap`, `attempts_exhausted`, `all_attempts_failed`, and 502 for `delivery_failed` and other codes. `invalid_route_request` 422, `router_invalid_result` 502, `router_error` 502.

### Origin token (`X-GateKeeper-Origin-Token`)
- Checked on every paid route with `hmac.compare_digest` over UTF-8 bytes. Free routes never look at it.
- `GATEKEEPER_ORIGIN_TOKEN` set (minimum 32 characters): a missing or empty header gets 401 `origin_token_missing`, and a wrong one gets 403 `origin_token_invalid`.
- Unset, with `GATEKEEPER_REQUIRE_ORIGIN_TOKEN=true` (the default): every paid route gets 503 `origin_token_not_configured` (fail closed). Only an explicit `GATEKEEPER_REQUIRE_ORIGIN_TOKEN=false` opens them, for local development only.

### `PublicHealthFeed` (strict Pydantic v2, `extra="forbid"`)
```
status: "healthy" | "degraded" | "down" | "offline"
network: "kaspa:testnet-10"
updated_at: ISO-8601 UTC ("...Z")
canary_interval_seconds: int
uptime_24h_pct: float 0..100 (passed checks / all checks in the window, 2 decimals; 0.0 when empty)
spend_today_sompi: int        (SpendGuard.get_spend_summary().today_spent_sompi; 0 without a guard)
daily_cap_sompi: int          (summary.max_daily_sompi; GATEKEEPER_MAX_DAILY_SOMPI without a guard)
last_24h_runs: int
checks: list[CanaryCheckResult]   (the latest run)
```
`CanaryCheckResult`: `target` (public label, never a URL), `kind` (`free_http`, `l1_network`, `paid_402`), `ok`, `latency_ms: float`, `status_code: int | null`, `payment_mode` (`free` or the paid mode), `amount_sompi`, `checked_at` (ISO-8601 UTC), `error: str | null` (`http_<code>`, `cloudflare_challenge`, `not_synced` or an exception class name).

Status comes from the latest run in the window: all checks passed is `healthy`, some failed is `degraded`, all failed is `down`, and no run in 24 h is `offline`.

Persistence: `GATEKEEPER_DATA_DIR/health_feed.json` (`{"version":1,"runs":[{"run_at","checks"}]}`). Each write goes to a temp file in the same directory, is fsynced, then moved into place with `os.replace`. Runs older than 24 h are pruned on load and on every write. A missing, unreadable or corrupt file starts an empty feed.

### Canary loop
- Started in the FastAPI lifespan when `GATEKEEPER_CANARY_ENABLED` (default true). The first cycle runs at startup, then one runs every `CANARY_INTERVAL_SECONDS` (default 300, min 10). On shutdown the loop is cancelled and awaited.
- Each cycle: GET every `GATEKEEPER_CANARY_TARGETS` entry (`[{"name","url","kind"?}]`; 2xx passes; redirects are not followed; `cf-mitigated: challenge` fails), then `get_network_status()` on the L1 client (must report `is_synced`), then the paid probe when due. Every probe has its own timeout (`GATEKEEPER_CANARY_TIMEOUT_SECONDS`, default 10) and catches its own errors. A cycle that raises is logged and the loop goes on.
- Paid probe (`GATEKEEPER_PAID_CANARY_TARGET` `{"name","url","amount_sompi","payment_mode"?}`, every `GATEKEEPER_PAID_CANARY_EVERY` cycles, default 12). It runs only when a SpendGuard and a `PaidProbe` are both wired, and `amount_sompi` may not exceed `GATEKEEPER_MAX_PER_CALL_SOMPI`.
  - The probe is skipped, with no check recorded, when `remaining_daily_sompi < amount_sompi` or `reserve()` raises (`SpendCapExceededError` or any other error). Reaching the cap never crashes the loop or degrades the feed.
  - `PaidProbeNotSentError` means nothing was sent, so the reservation is released.
  - A response (2xx passes, any other status fails), any other exception, a timeout or a cancellation commits the reservation (`actual_sompi` = min(reported, reserved), `tx_id` if any). Undercounting is the unsafe direction.
  - The memo is `gatekeeper_canary <payment_mode> <name>`. No `now=` is passed to SpendGuard methods.

### Protocols (interfaces PR 2 consumes)
```python
class SpendGuardProtocol(Protocol):               # gatekeeper.canary; PR 1 SpendGuard, superset of PR 4's
    def reserve(self, amount_sompi: int, *, memo: str = "") -> SpendReservationProtocol: ...   # .reservation_id
    def commit(self, reservation_id: str, *, actual_sompi: int | None = None, tx_id: str | None = None) -> object: ...
    def release(self, reservation_id: str) -> None: ...
    def get_spend_summary(self) -> SpendSummaryProtocol: ...  # today_spent_sompi, remaining_daily_sompi, max_daily_sompi

class L1ClientProtocol(Protocol):                 # gatekeeper.app; PR 1 L1DataClient
    async def get_network_status(self) -> BaseModel: ...
    async def get_fee_estimate(self) -> BaseModel: ...
    async def get_address_summary(self, address: str) -> BaseModel: ...
    async def get_tx_summary(self, tx_id: str) -> BaseModel: ...

class RouterProtocol(Protocol):                   # gatekeeper.app
    async def route(self, request: RouteRequest) -> BaseModel | Mapping[str, Any]: ...

class PaidProbe(Protocol):                        # gatekeeper.canary
    async def __call__(self, target: PaidCanaryTarget) -> PaidProbeOutcome: ...  # status_code, tx_id?, actual_sompi?
```
- `RouteRequest` is field for field PR 4's `RouteRequest`: `{method: GET|POST|PUT|PATCH|DELETE = GET, path: str = "", body: str | null, purpose: str (1..200) = "gatekeeper_route", max_spend_sompi: int > 0 | null}`. It is strict with `extra="forbid"`, uses the same path rules (no scheme, host or traversal), and refuses a body on GET.
- `RouteResult` is `{provider_url, payment_mode: channel_voucher|prepaid|on_chain, amount_sompi, latency_ms, response_sha256, data}` and is revalidated before it is returned.
- `CandidateRouterAdapter(smart_router, candidates)` adapts PR 4's `SmartRouter.route(request, candidates)` to `RouterProtocol`. It converts the request with `gatekeeper.router.RouteRequest.model_validate`.
- Auto-wiring happens at startup when nothing is injected. The lifespan builds PR 1's `L1DataClient.from_settings(load_settings())` (closed on shutdown) and `SpendGuard(GATEKEEPER_DATA_DIR, max_per_call_sompi=..., max_daily_sompi=...)` when `gatekeeper.l1_data` / `gatekeeper.spend_guard` import. Without them, the L1 routes answer 503 and the paid canary stays off. No router and no `PaidProbe` are auto-wired yet.

#### QA round 1 additions (GateKeeper PR 2)
- **Staleness:** `status` is `offline` when the latest run in the 24 h window is older than `max(3 * canary_interval_seconds, 900)` seconds, so a dead canary never keeps reporting `healthy`. The latest run's checks, `uptime_24h_pct` and `last_24h_runs` are still reported.
- **Free probes** stream the response and close it after reading the status and the `cf-mitigated` header; the body is never read, so an oversized target cannot exhaust memory.
- **Request limits:** `POST /v1/gatekeeper/route` rejects `path` longer than 2048 characters and `body` larger than 65,536 UTF-8 bytes with 422. Any request larger than 131,072 bytes (declared or streamed) gets 413 `payload_too_large`.
- **Error shape:** request validation errors answer 422 `{"error":"validation_error","message":...}` and HTTP errors answer `{"error":"not_found" | "method_not_allowed" | "payload_too_large" | "http_<status>","message":...}`. Neither echoes request input or exception detail. Trailing-slash redirects are off (`redirect_slashes=False`).
- **Router error codes** are passed through only when raised by a `RouteError` / `SpendDeniedError` and matching `^[a-z][a-z0-9_]{0,63}$`; otherwise the answer is 502 `router_error` (or 429 `spend_guard_denied`).


## CONTRACT Wave 4A PR-4A-3 — network binding: SDK mainnet, kasgate-receipt-v2, webhook network (additive)
Additive; testnet-10 behaviour and every v1 artifact stay valid. Goal: nothing signed for one Kaspa network can be
replayed on the other (testnet-10 <-> mainnet, both directions) for the four signed vectors below.

| Network | id | address prefix | channel network byte | webhook `livemode` |
| --- | --- | --- | --- | --- |
| testnet-10 | `kaspa:testnet-10` | `kaspatest:` | `0x02` | `false` |
| mainnet | `kaspa:mainnet` | `kaspa:` | `0x01` | `true` |

- **402 payment (SDKs).** Python `KasGateClient(network=...)` and JS `new KasGateClient(key, { network })` accept both ids
  (default testnet-10). The wallet address is derived on that network; a challenge whose `network` differs, or whose
  `payTo` / `platformFee.feeTo` prefix is not the payer's, is refused (`NetworkMismatchError`) before anything is signed;
  the payment builders also refuse recipients that are not on the payer's network (`TransactionBuildError`).
- **Channels: mainnet opt-in.** One switch in both SDKs: Python `allow_mainnet: bool = False` (CLI env
  `KASGATE_ALLOW_MAINNET=1`), JS `allowMainnet?: boolean` (default false). Without it every mainnet path
  (`resolve_network` / `resolveChannelNetwork`, params verification, covenant compile / `renderChannelRedeem`, addresses,
  voucher verification, `ChannelBuyer` / `ChannelMerchant`) fails closed with `ChannelNetworkError` (JS
  `renderChannelRedeem`: `ConfigurationError`) naming the opt-in. Binding: the network byte is a `channel.sil` constructor
  argument (so the covenant / P2SH address differ) and the first byte of the voucher digest preimage
  (`SHA256(tag||tag||network_byte||covenant_id||u64le seq||u64le settled)`); line 2 of the signed channel-open message is
  the network name (`testnet-10` / `mainnet`). Params, stored records and treasury addresses must be on the buyer's own
  network. The gateway's channel code is unchanged (it already commits `ChannelNetwork` into every digest).
- **kasgate-receipt-v2.** Same fields as v1 (on-chain/prepaid and channel `channel:<id>:<seq>` shapes) plus a signed
  `network` (`kaspa:testnet-10` | `kaspa:mainnet`) and an optional signed `gateway_origin` (lowercase
  `http(s)://host[:port]` of `PUBLIC_BASE_URL`, omitted when not a plain origin); `scheme: "kasgate-receipt-v2"`; tag
  `KasGate-Receipt-v2` (BIP-340 over `tagged_hash(tag, JCS(fields))`). The gateway signs v2 by default on every network
  except testnet-10, where v1 stays the default for compatibility (`sign_receipt(..., version=2)` forces v2).
- **Receipt verification takes the expected network** (gateway `receipts.verify_receipt(receipt, pubkeys=, network=,
  gateway_origin=None)`, Python `verify_receipt(..., network="kaspa:testnet-10", gateway_origin=None)`, JS
  `verifyReceipt(r, body, key, { network, gatewayOrigin })`; the SDK clients pass their own network). v2: `network` must
  equal it (and the origin, when pinned). v1: valid **only** for `kaspa:testnet-10`; never on mainnet. A v1 object
  carrying `network` / `gateway_origin` is malformed (those keys would be unsigned).
- **Webhooks.** Every envelope gains top-level `network` (the gateway's `KASPA_NETWORK`) and `livemode` (`true` only on
  `kaspa:mainnet`), both inside the HMAC-signed body; outbox rows queued before this change are completed with the
  gateway's network at send time. Every delivery carries `X-KasGate-Network: <network>`. Verifiers (gateway
  `verify_signature`, Python `verify_webhook_signature`) take optional `expected_network` + `network_header`: the body
  `network`, a boolean `livemode == (network == "kaspa:mainnet")` and the header must all equal / agree, else the
  delivery is not verified. Without `expected_network` only the signature is checked (old receivers keep working).
- **Tests (offline):** `apps/gateway/tests/test_cross_network_replay.py`, `packages/buyer-sdk/tests/test_cross_network.py`,
  `packages/js-client/tests/cross-network.test.ts` (gateway-signed v1/v2 receipt vectors, Python voucher / open-digest
  / covenant vectors shared with JS).


## One-Step Fund-and-Pay Vault Flow (Additive Extension)

Opt-in, backward-compatible extension allowing a first-time caller to fund a vault and execute or record the first paid call in a single atomic gateway request. Existing two-step flows (`POST /v1/prepaid/deposits` + `POST /v1/prepaid/challenge` and `POST /v1/channels` without `first_voucher`) remain unchanged.

### 402 Discovery Advertisement
* `PrepaidOffer` (`scheme: "kasgate-prepaid-v1"`): additive optional `fundAndPayUrl` (default `{public_base_url}/v1/prepaid/fund-and-pay`).
* `ChannelOffer` (`scheme: "kasgate-channel-v1"`): additive optional `one_step_supported: true`.

### Prepaid One-Step (`POST /v1/prepaid/fund-and-pay`)
* **Auth header:** `PAYMENT-SIGNATURE` carrying the signed on-chain deposit transaction for a quote obtained from `POST /v1/prepaid/deposits/quote`.
* **Request body (`PrepaidFundAndPayRequest`):**
  * `idempotency_key`: `^[A-Za-z0-9._:-]{8,128}$`
  * `slug`: target endpoint slug (must match the deposit quote slug)
  * `method`: HTTP method allowed on the endpoint (default `"GET"`)
  * `path`: exact proxy path starting with `/p/{slug}` (no traversal segments)
  * `body`: optional UTF-8 request body string
  * `headers`: optional forwarded request headers map
  * `debit_nonce`: 64-character lowercase hex nonce (unique in `prepaid_debits.nonce`)
  * `debit_expires_at`: timezone-aware ISO-8601 UTC expiry within `payment_max_age_seconds`
  * `debit_signature`: 128-character lowercase hex Schnorr signature by the depositing P2PK key over `build_prepaid_debit_message(...)`
* **Atomic behavior:** Verifies `debit_signature`, upstream target SSRF rules, on-chain deposit outputs/fee split, and balance cap BEFORE settling on-chain. Commits `Settlement`, `PrepaidDeposit`, `PrepaidBalance` credit/debit, and `PrepaidDebit` in one database transaction.
* **Upstream failure handling:** If the upstream call times out, fails to connect (`502`), or returns `5xx`, existing failed-delivery rules apply: the first debit is refunded to the buyer's prepaid balance (`debit.status = "refunded"`) while the deposit credit remains intact. No double debit occurs.
* **Response (`201 Created`):** `PrepaidFundAndPayResponse` (`idempotency_key`, `deposit`, `debit`, `upstream`) plus `PAYMENT-RESPONSE`, `X-KasGate-Prepaid-Receipt`, and `X-Response-SHA256` headers.

### Covenant Channel One-Step (`POST /v1/channels`)
* **Additive request fields on `ChannelOpenRequest`:**
  * `first_voucher` (optional `VoucherIn`): `{ covenant_id, sequence: 1, settled_sompi, sig }` signed by `buyer_pubkey` over `voucher_digest`.
  * `idempotency_key` (optional): `^[A-Za-z0-9._:-]{8,128}$`
* **Atomic behavior:** Validates `first_voucher.sequence == 1`, runs `verify_open` (exact script, network, capacity, and confirmation), then runs `check_voucher` before inserting the `Channel` row. Any funding or voucher failure rejects the request (`404` / `422`) with nothing registered. On success, commits `Channel` with `last_sequence = 1`, `last_settled_sompi`, and `last_voucher_sig` atomically and returns `first_voucher` in the `201` response.

### Confirmation Risk Policy & Idempotency Semantics
* **Confirmation policy:** Funding verification enforces the exact same settlement and confirmation requirements as `POST /v1/prepaid/deposits` and `POST /v1/channels`. Missing, underfunded, wrong-script, or wrong-network funding always fails closed and never registers a payable vault or balance.
* **Idempotency semantics:** Requests carrying `idempotency_key` serialize through a Redis lock (`60s` TTL) and cache committed outcomes for `24h`. Repeated or concurrent identical requests execute funding and first debit once and return the cached response with `X-KasGate-Idempotent-Replay: true`. Reusing an `idempotency_key` with a different payload returns `409 idempotency_conflict`.


## KasRelay Upgrade & Fee v2 Milestone F2-4 (Additive Extension)

Additive gateway and GateKeeper contract for `kaspa-node` KasRelay endpoints and Fee v2 Milestone F2-4 billing. All existing non KasRelay endpoints and clients remain unchanged.

### Fee v2 Milestone F2-4 Billing
* **KasRelay (`kaspa-node` role endpoints):** **max(ceil(1.5% of price), 0.2 KAS (`20_000_000` sompi))** platform fee (`150 bps`). Direct L1 payments are available from 0.6 KAS. KasRelay challenge metadata reports `settlement_route` as `vault` below 20 KAS or when the endpoint is prepaid only, and as `direct-l1` otherwise. This metadata does not enable vaults on Mainnet, where payments use direct L1 or optional prepaid credit and vaults are disabled.
* **GateKeeper / HTTP 402:** **max(ceil(1.0% of price), 0.2 KAS)** (`100 bps`); direct L1 from 0.6 KAS, with no platform fee on the x402 v2 `exact` scheme.
* **KasGate Pay:** **0.75% (`75 bps`)** default (**0%** launch tier on Testnet 10; direct L1 from 26.67 KAS).
* **Minimum vault close:** **0.41 KAS (`41_000_000` sompi)**. L1 network fees are passed through at cost.
* **Public schedule:** `GET /v1/fees` reports `kasrelay: { fee_bps: 150, min_fee_sompi: 20000000, direct_l1_min_sompi: 2000000000, status: "active" }`.

### Enriched KasRelay 402 Challenge
* For endpoints tagged with agent role `kaspa-node`, `PAYMENT-REQUIRED` envelopes and 402 JSON bodies include additive `extensions.kasgate.kasrelay`:
  * `version`: `1`
  * `unit_price_sompi`: total call price in sompi
  * `settlement_route`: `"direct-l1"` or `"vault"`
  * `nonce`: one time challenge nonce
  * `ttl_seconds`: challenge time to live in seconds
  * `operator_share_sompi`: operator payout share in sompi
  * `platform_fee_sompi`: KasRelay platform fee in sompi
  * `fee_bps`: `150`
  * `network_fee_policy`: `"pass_through_at_cost"`

### Proof of Delivery Receipts
* Signed receipts (`kasgate-receipt-v1` / `kasgate-receipt-v2`) for `kaspa-node` KasRelay calls bind both `response_sha256` and `response_bytes` inside the signed RFC 8785 (JCS) payload. Non KasRelay receipts omit `response_bytes`.
* Any modification to the delivered response body or byte count fails `verify_receipt(..., response_body=...)` verification.

### Idempotent Safe Retries & Partial Failure Safety
* Paid calls to `kaspa-node` endpoints carrying `Idempotency-Key` (`^[A-Za-z0-9._:@/-]{1,128}$`) serialize through a Redis lock with compare and delete token release and cache settled outcomes for 24 hours.
* Identical retries return the cached response with `X-KasGate-Idempotent-Replay: true` without settling a second payment.
* Reusing an `Idempotency-Key` with a different method, path, query, or body returns `409 idempotency_conflict`. Redis lock or store errors fail closed with `503 service_unavailable`.
* Upstream timeouts, `5xx` responses, and truncated upstream bodies (`Content-Length` mismatch) never double charge and trigger failed delivery auto credit rules cleanly.

### Machine Readable Discovery Manifest (`GET /.well-known/kasrelay.json`)
* Serves `schema_version: "kasrelay-manifest-v1"` listing active publicly listed `kaspa-node` routes, unit prices, `fee_bps: 150`, settlement route, supported payment modes, live health summary (`Synced`, `Syncing`, `Down`, or `Unknown` with latency and 24h uptime), reputation score, and network, consistent with `GET /v1/directory?role=kaspa-node`. Unlisted and inactive endpoints are excluded.

### GateKeeper Reputation Aware Node Routing
* `gatekeeper.kasrelay_routing` ranks KasRelay candidates weighing sync status (`Synced` preferred, `Syncing` deprioritized, `Down` excluded), reputation score, 24h uptime, latency, and price, while enforcing per call caps, concurrency safe session spend caps (`max_session_sompi`), and explicit node/slug allowlists.


## Covenant-Backed Pay-As-You-Go GateKeeper & MCP Rails (Testnet-10)

Additive, strictly non-custodial contract wiring GateKeeper routing (`POST /v1/gatekeeper/route`) and `@kasgate/mcp-server` into testnet-10 Streaming Micro-Call Vaults and Compute-Credit Vouchers. GateKeeper never holds user private keys; funds remain in user-funded L1 covenant UTXOs.

### GateKeeper Covenant Payment Modes & Fail-Closed Pre-Flight
* **Payment modes:** `covenant_streaming_vault` and `covenant_compute_voucher` join `channel_voucher`, `prepaid`, and `on_chain`.
* **Selection:** The gateway accepts direct L1 payment at every amount from the 0.6 KAS minimum, with the same fee. On Testnet 10, the GateKeeper client pays from a funded vault or prepaid balance first below 20 KAS when one exists, falling back to direct L1. That fallback is not guaranteed: a failed vault preflight raises an error without falling back, and routing stops with an error if its attempts run out. On Mainnet, vaults and payment channels are disabled, and payment is direct L1 at any amount from the 0.6 KAS minimum. As a separate option, the Python SDK on either network uses an existing prepaid balance first below 20 KAS and falls back to direct L1 when that balance is unavailable or insufficient. On Testnet 10, GateKeeper also tries an available covenant vault or voucher first when the caller sets `prefer_vault` or `vault_id`.
* **Fail-closed pre-flight (`CovenantVaultManager.preflight_vault`):** Before any voucher is signed or accepted, GateKeeper verifies:
  1. Vault status is `open` and network is `kaspa:testnet-10`.
  2. On-chain UTXO probe confirms `unspent == true`, exact `covenant_id` match (non-zero 64-hex), and `utxo_sompi >= capacity_sompi`. Any RPC/probe error fails closed (`rpc_unavailable`).
  3. Call price satisfies per-call cap, session cap, and remaining vault allowance (`bool` rejected for numeric fields).
  4. `current_daa < expiry_daa - close_buffer_daa` (default `close_buffer_daa = 36_000`).

### Cumulative State Signing, Concurrency Safety & Close Paths
* **Cumulative state:** Each streaming call increments `sequence` strictly by `+1` and `cumulative_settled_sompi` by `+price_sompi`, bound to the delivered response's `response_sha256` and verified via BIP-340 Schnorr over `tagged_hash("KasGate-Streaming-State-v1", network_byte || covenant_id || u64le(sequence) || u64le(cumulative_settled_sompi) || response_sha256)`. Replayed or out-of-order sequences are rejected.
* **Per-vault serialization:** GateKeeper serializes all transitions per vault with `asyncio.Lock`; `@kasgate/mcp-server` uses an atomic lockfile mutex (`O_CREAT | O_EXCL | O_NOFOLLOW`) preventing double-counting and close-vs-refund races.
* **Close & refund paths (0.41 KAS / `41_000_000` sompi minimum close):**
  * `POST /v1/gatekeeper/covenants/vaults`: register funded vault metadata.
  * `GET /v1/gatekeeper/covenants/vaults/{vault_id}`: inspect vault status and remaining allowance.
  * `POST /v1/gatekeeper/covenants/vaults/{vault_id}/coop-close`: buyer + seller cooperative close (`>= 0.41 KAS`, 1.5% / `0.2 KAS` fee floor).
  * `POST /v1/gatekeeper/covenants/vaults/{vault_id}/batch-close`: unilateral seller close before `expiry_daa - close_buffer_daa` using buyer's highest signed batch voucher.
  * `POST /v1/gatekeeper/covenants/vaults/{vault_id}/refund`: buyer timeout refund strictly at or after `current_daa >= expiry_daa`.
* **Transferable compute vouchers:** Single-spend `covenant_compute_voucher` redemptions verify both the holder's scoped agent delegation signature (`KasGate-Compute-Delegation-v1`) and the delegated agent's redemption signature (`KasGate-Compute-Voucher-v1`) within expiry and scope.

### Covenant Health Metrics & MCP Vault Tools
* **Metrics:** `GET /v1/gatekeeper/covenants/metrics` (JSON) and `GET /v1/gatekeeper/covenants/metrics.prom` (Prometheus) expose `open_vaults`, `accepted_vouchers`, `cooperative_closes`, `batch_closes`, `refunds`, `failed_preflight_checks`, and `total_settled_sompi`.
* **MCP tools (`@kasgate/mcp-server`):** `vault_open`, `vault_check`, and `vault_close` enforce testnet-10 network checks, `0.41 KAS` minimum capacity/close, wallet spend caps, `0600` + `O_NOFOLLOW` atomic persistence, and strict owner-treasury vs scoped agent sub-key isolation.

* **MCP invoice payments (`@kasgate/mcp-server`):** `pay_invoice_with_kas` checks `GET /v1/invoice-swaps/config` before quoting, creating, and tracking invoice payments. It requires local owner opt in and enforces wallet and per agent spending limits.

## KasGate Pay accounting export

CSV export: `GET /v1/pay/export.csv`. Each order has one order row, followed by one row for each completed refund. The JSON export `GET /v1/pay/export.json` keeps one entry per order.

In the Orders and Bookkeeping CSV exports, `fiat_amount` and `fiat_currency` are the price in the currency the merchant set, for example 5.00 and EUR. Orders without a stored price currency show the USD amount and USD. `gross_fiat_usd` is the order value in USD. All three are empty on refund rows.

Date filters (`from_ts`, `to_ts`, `from` and `to`) use the order creation date, so refunds appear in the period of their order, even when a refund was completed later.

The export includes at most 10000 orders. Refund rows do not count toward this limit, and every completed refund of an included order is exported with it. The `X-KasGate-Export-Truncated` response header is `true` when more orders matched.

These columns are appended to the CSV, after all earlier columns:

| Column | Meaning |
| --- | --- |
| `row_type` | `order` or `refund` |
| `refund_id` | Identifier of the individual refund |
| `refund_txid` | Transaction id of the refund payout |
| `refund_kas` | Amount of the individual refund in KAS, with 8 decimal places |
| `refund_date_utc` | UTC time when the refund was completed |
| `refund_asset` | Asset of the refund: `KAS`, `USDC` or `USDT` |
| `refund_asset_amount` | Exact amount refunded in `refund_asset`: 8 decimal places for `KAS`, 6 for `USDC` and `USDT` |
| `refund_kas_usd_rate` | USD per KAS captured when the refund completed, with 8 decimal places. Empty for order rows and refunds without a stored rate |
| `refund_usd_value` | Refund value in USD, with 2 decimal places, rounded half up. `KAS` amount multiplied by `refund_kas_usd_rate`; `USDC` and `USDT` use the refunded asset amount at one USD per token. Empty whenever `refund_kas_usd_rate` is empty |
| `filing_currency` | Filing currency snapshotted when the order was created. Empty on orders recorded before this field existed |
| `kas_filing_rate_at_sale` | Filing currency per KAS at sale, on order rows. Empty when no sale snapshot was stored |
| `kas_filing_rate_at_refund` | Filing currency per KAS at refund completion, on refund rows. Empty when no completion snapshot was stored |

Refund rows link to their order through `session_id` and `order_id`. Order rows leave the individual refund columns empty and keep the existing refund summary columns (`refund_count`, `refunded_kas`, `refunded_usd` and `refund_tx_hashes`).

When a refund completes, the gateway captures the KAS/USD rate from the same oracle used by Pay checkout. If the oracle is unavailable, the refund still completes and both new fields remain empty. No fallback rate or backfill is used. Merchant refund objects, including `refunds[]` in `GET /v1/pay/orders/{session_id}` and `GET /v1/pay/orders/{session_id}/refunds`, return these fields as decimal strings, or `null` when unavailable.

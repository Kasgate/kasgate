# kasgate-client

Buyer-side SDK for KasGate (x402 `kaspa-exact-v1`). `KasGateClient` wraps `httpx.AsyncClient`; on HTTP 402 it validates the
`PAYMENT-REQUIRED` challenge, enforces the client-side spend cap, builds and signs one Kaspa transaction
(`outputs[0]` = merchant, `outputs[1]` = platform treasury, change last) and retries with `PAYMENT-SIGNATURE`.

```python
from kasgate_client import KasGateClient, receipt_of

async with KasGateClient(PRIVATE_KEY_HEX, network="kaspa:testnet-10", max_price_sompi=1_000_000_000) as client:
    response = await client.get("http://localhost:8000/p/my-endpoint", max_price_kas="8")
    print(response.status_code, receipt_of(response))
```

The settlement receipt (`receipt_of(response)` on a paid call, and `prepaid_receipt_of(response)` on a prepaid or metered debit) includes `response_sha256` (lowercase hex SHA-256 of the raw response body bytes, before JSON decoding), `response_hash_header` (the `X-KasGate-Response-Hash` value, or `None` if the header is absent) and `response_hash_match` (`True`/`False` when the header is present, compared case-sensitively to the lowercase digest, or `None` when it is absent). Pass `verify_response_hash=True` to raise `ResponseHashMismatchError` when the header is present and does not match; a header that is not 64 lowercase hex characters is also a mismatch.

Signed delivery receipts (`verify_receipt=True` on the client, or `verify_receipt(receipt, body, pubkey, network=...)`)
are checked against the client's network. `kasgate-receipt-v2` signs a `network` and an optional `gateway_origin` (pin it
with `gateway_origin=...`) and verifies only for that network; `kasgate-receipt-v1` carries no network and verifies only
on `kaspa:testnet-10`, never on `kaspa:mainnet`.

`KasGateSyncClient` has the same API for blocking code. See `tests/` for the offline suite and
`../../tests/integration` for the live gateway suite.

## CONTRACT v2.x behaviour

- **Fee split.** `fee = max(ceil(total * 100 / 10_000), min_output_sompi)` for standard endpoints (legacy fee version 1 on Testnet 10 and KasRelay endpoints use `150` instead of `100`), `merchant = total - fee`, and the merchant
  output must be at least `2 * min_output_sompi`. The floor comes from the gateway manifest (`/v1/directory`) with the
  contract default of 20_000_000 as fallback, so the minimum price is 60_000_000 sompi (0.6 KAS).
- **Nonce binding.** The signed transaction carries the payload `b"kasgate:v1:" + nonce`
  (`kasgate_client.payment_payload`) and `PAYMENT-SIGNATURE` echoes the nonce. An expired challenge triggers exactly
  one re-challenge (`payment_expired`); nothing is spent in between.
- **Inputs.** Change is either 0 or at least 30_000_000 sompi; the builder adds UTXOs rather than emit small change and
  raises `DustChangeError` (an `InsufficientFundsError`) instead of donating it to the miner. At most 16 distinct input
  addresses are used. Fund fresh buyer or test wallets with at least 1 KAS, so the change left after a 0.60 KAS call stays
  above Kaspa's 0.30 KAS storage-mass floor (funding with barely ~0.65 KAS can fail with `DustChangeError`).
- **Payer proof (v2.6).** `PAYMENT-SIGNATURE` carries `payerProof`, `kaspa.sign_message("kasgate:v1:<nonce>:<txId>", key)`
  as 128 hex (`kasgate_client.payer_proof_message`), so a mempool observer cannot present your signed transaction as
  their own. The SDK self-verifies the proof before sending.
- **Known limitation.** Two equal UTXOs that each almost cover the payment (for example `[60.3M, 60.3M]` at the minimum
  price) raise `TransactionBuildError`: `kaspa.Generator` cannot be made to spend both without a non-zero priority fee.
  The SDK fails closed rather than donate to the miner; any extra UTXO resolves it.


## Fees (fee schedule v2, CONTRACT v2.15)

- `KasGateClient` sends `X-KasGate-Fee-Version: 2` on the 402 probe and on the paid retry, so a call pays 1.0 %
  (100 bps, 0.2 KAS floor) to the treasury. `advertised_fee_bps` validates the challenge's `extra.feeBps` and fails
  closed outside 0..150 bps, on an unknown `extra.feeVersion`, or on `feeBps` without `feeVersion`.
- A legacy challenge without a fee version is still checked at 1.5 % on testnet-10 only; that fallback retires on
  2026-12-31. Mainnet is fee version 2 only.
- Calls below 20 KAS (`DIRECT_L1_MIN_SOMPI`) are cheaper through a vault: with `auto_vault_route=True` (the default) the
  client pays such a call from a prepaid balance it already knows about (after a deposit or a prepaid call on that
  endpoint) and falls back to a normal on-chain payment when the balance is short. It never funds a balance on its own.
- Receipts do not encode a rate, so receipts from fee version 1 and 2 payments both verify with `verify_receipt`.

## Catalog discovery

`KasGateClient.discover(gateway_url)` (and the same method on `KasGateSyncClient`) fetches the public catalog
(`GET /v1/catalog`, or `GET /.well-known/x402` when `well_known=True`). It never pays or signs. Pagination is
followed by default; pass `follow_pages=False` and `cursor` to walk pages yourself. Endpoints priced above the
client's `max_price_sompi` circuit breaker stay in `items` and are listed separately on `exceeding_max_price`;
`payable` is the subset the client would be willing to sign for.

Pass `min_score` (0-100) to require a kasgate-reputation-v1 score at or above that threshold.
The client sends `GET /v1/catalog?min_score=N` and also filters the returned page. A null
score means a new seller and is excluded when `min_score` is set; omit `min_score` to include them.

```python
async with KasGateClient(PRIVATE_KEY_HEX, max_price_sompi=100_000_000) as client:
    found = await client.discover("http://localhost:8000", query="weather", min_score=60)
    for item in found.payable:
        print(item.slug, item.price_sompi, item.paid_url, item.reputation)
```

## Prepaid credit (CONTRACT v2.11)

Deposit once on-chain, then pay each call with one signed, single-use debit: no transaction, no UTXO per call, and
prices below the 0.6 KAS on-chain minimum become possible.

```python
async with KasGateClient(PRIVATE_KEY_HEX, max_price_kas="0.01") as client:
    receipt = await client.prepaid_deposit("https://gw.example", "weather", 100_000_000)  # 1 KAS total
    # credit = merchant share (output 0); fee = max(1.0 %, 0.2 KAS) to the treasury (output 1), fee version 2
    response = await client.prepaid_request("GET", "https://gw.example/p/weather/today?city=hanoi")
    print(prepaid_receipt_of(response))   # debitId, nonce, amountSompi, balanceSompi, status
    print(await client.prepaid_balance("https://gw.example", "weather"))
```

- `prepaid_deposit` validates the quote exactly like a per-call challenge (outputs, fee floor, pinned fee_to,
  `expected_pay_to`, expiry); `amount_sompi` is the cap for that one payment and must be at least 0.6 KAS.
- `prepaid_request` asks `POST /v1/prepaid/challenge`, rebuilds the message from its own request (domain, payer,
  method, path + query, SHA-256 of the body, amount, nonce, expiry) and refuses to sign unless the server text matches
  byte for byte and the amount is within the cap. Nothing is retried automatically: a refunded failure (no upstream
  response or 5xx) comes back with a `refunded` receipt.
- Errors: `InsufficientPrepaidBalanceError` (402 insufficient_balance, nothing debited), `PaymentReplayedError`
  (409, nonce already used), `InvalidChallengeError` / `PriceCapExceededError` (nothing signed).
- The balance belongs to the depositing key at that merchant; use the same key for deposits and debits.

Refunds of unused credit (CONTRACT v2.13):

```python
refund = await client.prepaid_refund_request("https://gw.example", "weather")            # all refundable credit (the SDK signs the challenge request)
refund = await client.prepaid_refund_request("https://gw.example", "weather", 25_000_000)  # or an amount (>= 0.2 KAS)
print(await client.prepaid_refunds("https://gw.example", "weather"))   # signed read; requested -> paying -> payout_submitted -> paid
print(await client.prepaid_refunds("https://gw.example", "weather", signed=True))  # also the merchant's reasons
await client.prepaid_refund_cancel("https://gw.example", "weather", refund.id)  # only while `requested`, no payout pending
```

- The request signs a refund text (purpose `kasgate:v1:prepaid-refund`) that the SDK rebuilds itself; it refuses to sign
  for another payer, endpoint, action, refund or amount. When no amount is given, it signs the amount the challenge
  names (the gateway's refundable default). The unsigned challenge does not report `spendable_sompi` or
  `refundable_sompi`; those live on the signed credits/status and on `prepaid_balance`. The signature moves no coins:
  the merchant pays the amount back on-chain to this key's address, with no platform fee.
- `GET /v1/prepaid/refunds/status` is a buyer-signed read (the gateway answers unsigned, invalid or cross-purpose
  calls with 401 `invalid_balance_signature`): the SDK sends `X-KasGate-Balance-Timestamp` +
  `X-KasGate-Balance-Signature` over the refunds-status-read text (purpose `kasgate:v1:refunds-status-read`, this
  domain, address, slug and unix time). Only the Purpose line differs from the balance-read text, so a signature
  cannot be reused across the two. That list hides the merchant's reject reason and claim (`paying` reads as
  `requested`); `signed=True` signs a single-use `status` challenge (amount 0) instead to read them
  (`claimed_at`, `claim_expires_at`). A refund cancelled after the merchant had
  claimed it keeps its amount set aside until `hold_until`; a cancel is refused while a payout of it is on-chain.
  `late_paid_from` / `shortfall_sompi` show a payout that landed after a cancel or reject.
- `prepaid_balance` is a signed read by default (same headers, purpose `kasgate:v1:prepaid-balance-read`) and reports
  `balance_sompi`, the ledger totals (`deposited`, `debited`, `refunded`, `expired`, `refund_hold_sompi`),
  `updated_at`, `spendable_sompi` and `expires_at`. `prepaid_balance(..., signed=False)` is the unsigned public read,
  which returns every field with only `spendable_sompi` and `expires_at` set and the rest null. Read
  `spendable_sompi` for what calls can pay; nothing in the SDK falls back to `balance_sompi`. A 401
  `invalid_balance_signature` is `InvalidBalanceSignatureError`. A balance for another payer address is refused.

## Failed-delivery credits (CONTRACT v2.14)

When a paid call fails for good (the upstream answered 5xx or not at all) and redelivery is closed, the gateway turns the
merchant share of that payment into prepaid credit and announces it in the `X-KasGate-Credit` response header. The
header is **unsigned**: the SDK treats it as a hint and never reports a credit as real until the gateway's **signed**
credit status lists it. (The gateway no longer sends a credit summary header on every response; only this hint remains.)

```python
from kasgate_client import credit_of

response = await client.request("GET", "https://gw.example/p/weather/today")   # 502 after payment
observation = credit_of(response)             # None when there is no header
observation.status                            # "hint": parsed, NOT checked
observation = await client.confirm_credit("https://gw.example", "weather", observation)
observation.status                            # "confirmed" | "unconfirmed"
observation.confirmation.basis                # "credit_id" | "increase" | "none"

# or let the client check by itself (signed status pages, only when a hint arrives):
client = KasGateClient(key, auto_confirm_credit=True, credit_page_budget=10)

# the signed status itself, any time (moves no coins, one fresh challenge per page):
status = await client.credit_status("https://gw.example", "weather", limit=100)   # BuyerCreditStatus
status.credited_sompi, status.credit_balance_sompi, status.refundable_sompi, status.credit_count   # count: all pages
[(c.credit_id, c.tx_id, c.credit_sompi, c.shortfall_sompi, c.reason) for c in status.credits]   # newest first
older = await client.credit_status("https://gw.example", "weather", before=status.next_cursor)  # None on the last page
```

- `credit_of(response)` returns a frozen, strict `CreditObservation(status, hint, error, confirmation)`, or `None` without
  the header. `status` is `hint` (parsed, unchecked), `confirmed`, `unconfirmed` (the signed status does not list it, or
  could not be read) or `invalid` (malformed, larger than 2 KiB, not a 5xx, or inconsistent with the payment it came
  with: another `txId`, an amount other than the merchant share, a balance below the credit). Nothing in the header can
  raise.
- `credit_status(gateway_url, slug, *, before=None, limit=None)` reads one page with the signed flow:
  `POST /v1/prepaid/credits/challenge {slug, payer_address}`, then `POST /v1/prepaid/credits/status {nonce, signature,
  before?, limit?}` (the body is the strict `CreditStatusRequest`: `limit` 1..100, gateway default 10; `before` the
  previous page's `next_cursor`). Challenges are single use, so every page asks for a new one. The challenge is checked before anything is signed (action
  `credits`, this payer and slug, amount `0`, no refund id, not expired, and the text rebuilt byte for byte from the
  fields); a refunds `status` challenge is refused. The reply is parsed into the strict `BuyerCreditStatus` (extra
  fields rejected, sompi are decimal strings read as ints, at most 100 `credits`, each with its `credit_id`, no
  credit_id twice, `next_cursor` required and null on the last page). Errors raise the SDK's typed errors
  (`PaymentRejectedError` carries the gateway's `status_code` / `error` such as `rate_limited` or `invalid_cursor`;
  replay `409` and expiry `410` have their own classes). The unsigned credits challenge no longer carries
  `spendable_sompi` or `refundable_sompi` (they are optional if an older gateway still sends them). A key with no balance gets zeros and `credits == []`.
- `confirm_credit(gateway_url, slug, credit, *, baseline_credited_sompi=None)` walks the signed status 100 credits per
  page (a fresh challenge each, at most `credit_page_budget` pages, default 10, restart and re-walk included) until it
  meets the hinted credit. It says `confirmed` (`basis="credit_id"`) only when a credit's `credit_id` is the header's
  `creditId` and its `tx_id`, amount, reason and slug match the hint; the hinted `creditId` with other details, or the
  hinted `tx_id` under another `credit_id`, is `unconfirmed`. A 400 `invalid_cursor` restarts from the newest page once;
  a full walk that listed fewer credits than `credit_count` is walked again once. Only when the walk could not see every
  credit (budget spent, count still higher) can a baseline confirm it with the weaker `basis="increase"` (`credited_sompi`
  grew by at least the credit). `confirmation.pages_read` says how many pages were read. It never raises for gateway
  problems: they become `unconfirmed` with `confirmation.http_status`, `error_code` and a generic `detail`.
- Keys and signatures are never logged or put in an error.
- A credit is call-only prepaid credit at one merchant: it is not refundable and it is not spend that came back, so it
  must not be subtracted from a spend total. `KasGateSyncClient.credit_status` / `confirm_credit` are the blocking twins.

## Free trial calls (CONTRACT v2.12)

Merchants can give every buyer key N free calls per endpoint. `request()` uses them automatically before paying:
a 402 that carries `X-KasGate-Trial-Offer` is answered with ONE signed trial call; when the trial is used up the
gateway's normal 402 comes back and is paid as usual.

```python
async with KasGateClient(PRIVATE_KEY_HEX) as client:              # use_free_trials=True is the default
    response = await client.get("https://gw.example/p/weather")    # free while the trial lasts, then paid
    print(trial_receipt_of(response))   # trialCallId, nonce, limit, remaining, status (used | refunded)
    print(await client.trial_status("https://gw.example", "weather"))
    response = await client.trial_request("GET", "https://gw.example/p/weather")  # trial only, never pays
```

- The SDK asks `POST /v1/trials/challenge`, rebuilds the text from its own request (domain, payer, endpoint, method,
  path + query, body hash, nonce, expiry) and refuses to sign unless it matches byte for byte. The text carries no
  amount and its Purpose (`kasgate:v1:trial-call`) differs from every payment signature, so it can never move coins.
- A failed upstream (no response or 5xx) gives the trial call back (`refunded` receipt); nothing is retried.
- `trial_request` raises `PaymentRejectedError` with code `trial_exhausted` when no trial call is left.
- Pass `use_free_trials=False` to always pay.

## Verifying merchant webhooks (CONTRACT v2.12)

```python
from kasgate_client import verify_webhook_signature

ok = verify_webhook_signature(
    WEBHOOK_SECRET,
    request.headers["X-KasGate-Signature"],
    raw_body_bytes,
    expected_network="kaspa:testnet-10",  # or "kaspa:mainnet"
    network_header=request.headers.get("X-KasGate-Network"),
)
```

The header is `t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`; deliveries older than 300 s are refused.
Verify the RAW body before parsing JSON and dedupe on `X-KasGate-Event-Id`. Every envelope carries a signed top-level
`network` and `livemode` (true only on `kaspa:mainnet`), and every delivery an `X-KasGate-Network` header; with
`expected_network` the body network, `livemode` and the header must all agree, so a testnet delivery can never be
replayed against a mainnet receiver (or the reverse). Without `expected_network` only the signature is checked.

## Covenant payment channels (kasgate-channels-v1, testnet-10; mainnet opt-in)

Pay many calls from one on-chain deposit: the buyer funds a covenant channel once, then sends a buyer-signed cumulative
**voucher** with each call (`X-KasGate-Channel-Voucher`). The merchant closes with the latest voucher, signing locally with
their own key; the buyer can refund after the timeout. The gateway never holds or uses a key. Contract: the channels-v1
section of [docs/CONTRACTS.md](../../docs/CONTRACTS.md). Mainnet (network byte `0x01`, `kaspa:` addresses) needs the
explicit opt-in `allow_mainnet=True` (CLI: `KASGATE_ALLOW_MAINNET=1`); it defaults to off and every mainnet path raises
`ChannelNetworkError` naming the opt-in. The network byte is in the covenant and in every voucher digest and the network
name is line 2 of the signed channel-open message, so vouchers and registrations never cross networks
(`verify_voucher(voucher, buyer_pubkey, network=..., allow_mainnet=...)`). Same switch as the JS SDK's `allowMainnet`.

```python
from kasgate_client import ChannelBuyer

async with ChannelBuyer(BUYER_KEY_HEX, "https://gateway.example", max_spend_per_call_kas=1, state_dir="~/.kasgate/channels") as buyer:
    channel = await buyer.open("kaspa-network", 500_000_000)             # fund 5 KAS (params verified, script compiled locally)
    resp = await buyer.call(channel.covenant_id, "GET", "/p/kaspa-network")  # auto-incremented, persisted voucher
    txid = await buyer.refund(channel.covenant_id)                        # only once the UTXO is timeout_daa old
```

- `open` verifies `source_sha256`, `compiler_version`, `timeout_daa`, `max_miner_fee_sompi` and `voucher_tag` against the pinned
  contract, compiles `channel.sil` (bundled, sha256 pinned) with the buyer key, funds the exact P2SH script and registers it.
  Python `register` locates the
  covenant UTXO on chain and does not rebroadcast; the JS `ChannelBuyer.recover` path may rebroadcast the exact stored
  signed funding transaction when that UTXO is not yet visible (same inputs, never a new funding transaction).
- **Signed registration (`POST /v1/channels`).** `open` and `register` send a required `buyer_sig` (BIP-340 Schnorr, 64 bytes
  as 128 lowercase hex) made with the channel's buyer key, plus `expected_price_sompi`, the `price_sompi` seen in
  `GET /v1/channels/params` (a strict integer; the gateway rejects a mismatch before recording anything). The signed digest is
  `SHA256(SHA256(tag) || SHA256(tag) || message)` with `tag = "KasGate-Channel-Open-v1"` (the `voucher_digest` construction),
  and `message` is these lines joined by LF, no trailing LF: `kasgate-channel-open-v1`, `testnet-10`, `slug`, `funding_txid`,
  `output_index` (decimal), `buyer_pubkey`, `capacity_sompi` (decimal), `merchant_pubkey` (the 64 lowercase hex exactly as the request
  sends it, or an empty line when the request has none). `ChannelBuyer.open` and `register` send the `merchant_pubkey` of the
  channel params the channel was compiled and funded with (the snapshot stored in the channel record, so recovery sends the same key) and
  sign it as the last line. `GET /v1/channels/params` returns that field for every endpoint: a per-channel key on a Private 402
  endpoint (where `POST /v1/channels` requires it) and the endpoint's static key otherwise (the gateway accepts it only when it
  is that key). A malformed value (not 64 lowercase hex) raises `ChannelProtocolError` before anything is funded, signed or sent.
  The request-level helpers still leave the field out of the JSON, and sign the empty line, when it is not passed.
  Build it with `channel_open_message` / `channel_open_digest` / `ChannelOpenRequest.signed`. Shared vectors with a fixed key,
  with and without `merchant_pubkey`: `tests/vectors/channel_open_v1.json` (generator `tests/vectors/gen_channel_open_v1.py`).
  The answer must echo what was asked: the `201` body `{channel_id, slug, price_sompi}` and a `409 channel_exists` body (which
  carries the recorded channel's `slug` and `price_sompi`) both have to show the requested slug and the params price. A
  `409` is idempotent success only then. A different slug or price, or missing `slug`/`price_sompi` fields, raises
  `ChannelProtocolError` before any voucher is signed or sent; the funded channel stays recorded locally (status `funded`) and
  can be refunded after the timeout. This needs a gateway that verifies `buyer_sig`: an older SDK cannot open channels on it, and
  this SDK cannot open them on a gateway that still answers a bare `{channel_id}`.
- `call` signs one voucher per request under a per-channel lock, persists it (fsync) before sending, enforces the channel
  capacity rule and `max_spend_per_call_kas` first, and never signs a higher sequence while an earlier voucher is unanswered
  (it is resent; the gateway's `bad_sequence` proves it had been committed). One process per state directory.
- Merchant, in Python:

```python
from kasgate_client import ChannelMerchant

async with ChannelMerchant(GATEWAY_URL, MERCHANT_API_KEY, merchant_key_file="/secure/merchant.key", network="testnet-10") as merchant:
    result = await merchant.close(channel_id)    # result.txid; 3 outputs, or 2 when change < 0.2 KAS + max_miner_fee
```

- Merchant, CLI (the signing key is read ONLY from the file named by `KASGATE_MERCHANT_KEY_FILE`, the API key only from
  `KASGATE_API_KEY`; there is no key option on the command line):

```bash
export KASGATE_MERCHANT_KEY_FILE=/secure/merchant.key KASGATE_API_KEY=kg_...
kasgate-channel close --channel-id <channel_id> --network testnet-10 [--gateway URL]
```

The channel covenant can close once `settled >= 0.4 KAS` (`settled - fee >= 0.2 KAS`, `fee = max(ceil(1.0 %), 0.2 KAS)`, as compiled into the covenant; channels opened on the earlier 1.5 % covenant keep `max(ceil(1.5 %), 0.2 KAS)` and the SDK picks that rate from the channel's `source_sha256`); the gateway reports a channel closable from the 0.41 KAS minimum vault close.

**Close notes.** The close is compiled from the channel's gateway snapshot (`merchant_pubkey`, `script_public_key`,
`timeout_daa`, `buyer_pubkey`), never from live params; it is refused (`ChannelSnapshotMissingError`) when the snapshot
fields are absent, and the compiled script must equal both `script_public_key` and the funded UTXO's script. When
`capacity - settled < 0.22 KAS` the contract only allows a 2-output close, so the **whole remainder goes to the miner**
(possibly above `max_miner_fee`): this is allowed, logged as a WARNING, and reported as `"dust_to_miner": true` in the
CLI JSON. The buyer SDK refuses to sign vouchers (`ChannelExpiringError`) once the virtual DAA is within 36000 DAA of
`open_daa + timeout_daa`.

## Private 402 (kasgate-private-402-v1, testnet-10 only)

Encrypts request and response **bodies** between the buyer and the seller; the gateway relays ciphertext and still
verifies payment, which stays in the clear. Contract: the kasgate-private-402-v1 section of
[docs/CONTRACTS.md](../../docs/CONTRACTS.md). The 4A threat model is passive observers and an honest-but-curious gateway;
it does not hide amounts, timing, the path or metadata the seller sees.

```python
async with KasGateClient(PRIVATE_KEY_HEX, private_mode=True) as client:   # or private_mode=True per call
    response = await client.post("https://gw.example/p/vault/query", json={"q": "..."})
    response.json()                    # decrypted locally
    private_call_of(response)          # kid, request/response envelopes, upstream_status
```

- The SDK reads `private402 = {v, pubkey, kid}` from `GET /v1/catalog/{slug}` and `/v1/directory` before sending anything,
  checks the 32-byte pubkey and `kid` (first 16 hex of SHA-256(raw pubkey)), and fails closed (`PrivateKeyMismatch`) when
  copies differ, including the `PAYMENT-REQUIRED` and 402-body copies, or when a pin differs. Optional pins:
  `private_pins={"vault": "<64-hex pubkey or 16-hex kid>"}` or `private_pin=...` per call.
- No published key: `PrivateModeUnavailable`, and nothing is sent. Every send uses a fresh ephemeral key and nonce; a
  no-body GET/DELETE still sends an envelope. HEAD and OPTIONS are refused.
- Fail closed: a non-402 response to an encrypted request that lacks `X-KasGate-Encrypted: 1` or fails decryption/AAD
  raises `PrivateResponseInvalid` (`status`, gateway `code`); its body is never returned. Gateway 402s (the payment challenge, before the request is opened) stay plaintext; a handler 402 arrives
  as HTTP 200 with the handler body and `private_call_of(response).upstream_status == 402`.
  `upstream-status` is valid only on an outer HTTP 200, as a 3-digit string from 100 to 599. Only "402" may come with a
  non-empty body; for any other value the body must be empty. Any other combination raises `PrivateResponseInvalid`.
- A settled payment is never paid twice: after a paid send, a 402 that carries `PAYMENT-RESPONSE` or `X-KasGate-Receipt`
  (and, in private `prepaid_request`, `X-KasGate-Prepaid-Receipt`) raises `PaymentRejectedError` with `error.settled` True
  instead of re-challenging; a gateway `payment_expired` carries none of them and keeps its single re-challenge. A caller
  that reserves budget around a paid call must **commit** the reservation unless the payment was certainly not spent:
  undercounting a spend cap is the unsafe direction. `settled` is tri-state: True (a settlement receipt header is
  present), None (maybe: the SDK quarantined the signed tx without a receipt, e.g. 409 `payment_replayed`, a 503 without a
  receipt, `tx_rejected`, a 2xx without `PAYMENT-RESPONSE`, a deposit 5xx or 409, `PaymentStatusUnknownError`) and False
  (nothing was broadcast or debited, e.g. `payment_expired`, `insufficient_balance`). **Commit on True and on None; release
  only on False.** `PaymentRejectedError`, `PaymentReceiptError`, `ResponseHashMismatchError`, `PrivateResponseInvalid`,
  `PaymentStatusUnknownError` and (when raised by `verify_receipt` on a paid call, after the payment was accepted)
  `ReceiptInvalid` and `ReceiptMissing` carry `settled`. A cancellation or an httpx error that escapes after a payment
  was signed and sent has no `settled` attribute; use `settlement_of(exc)`, which returns the tri-state for any exception
  (None for those, for a cancellation or error in the post-payment credit check, and for a `PrivateResponseInvalid` or `ResponseHashMismatchError` raised after a signed send that carried no receipt header: their `settled` attribute stays False, `settlement_of` reports the quarantined tx as None). The MCP server does this in `call_with_budget` and `prepaid_deposit`, shielding the accounting so a
  second cancellation cannot leak the reservation. A signed send answered with a status other than 2xx, 402, 409 or 503 and no receipt header is returned as a response (the tx is quarantined): `payment_in_flight_of(response)` is True and budget callers commit. `carries_settlement_receipt(response)` is the receipt-header check for a bare response.
- Receipts are verified over the envelope bytes as received: `verify_receipt(receipt, response, pubkey)` (or
  `receipt_body_of(response)`); `PaymentReceipt.response_sha256` is the envelope digest.
- Works for `request`, `prepaid_request` and `trial_request` (the signed body hash covers the envelope, so trial calls are
  encrypted end to end). `ChannelBuyer` calls are plaintext in 4A: they do not use Private 402.
- `follow_redirects=True` (per call, or set on the client or the `http_client` you pass in) is refused with
  `ConfigurationError` in private mode: a redirect would resend the envelope, `X-KasGate-Encrypted` and `PAYMENT-SIGNATURE`
  to another origin. A 3xx answer is never followed and is raised as `PrivateResponseInvalid`.
- Seller side, the `private402Seller` ASGI middleware (key generated and kept on the seller's machine, mode 0600):

```python
from kasgate_client import Private402Seller, SellerKey

SellerKey.generate_file("/secure/private402.key")          # once; publish .pubkey on the endpoint
app = Private402Seller(app, key_path="/secure/private402.key")
```

  It takes the AAD target only from `X-KasGate-Request-Target`, buffers and encrypts whole responses (204, 205, 304 and
  1xx become 200 with `upstream-status`), answers a handler 402 as an encrypted HTTP 200 with the handler body and content-type and `upstream-status` "402" (never as
  plaintext, so it cannot be mistaken for a payment challenge), drops response headers other than
  content-type, and never logs bodies or envelopes. A method that is not an RFC 9110 token gets a plaintext 400 `bad_request`; a method that is a token but the
  envelope cannot carry (not letters only, such as M-SEARCH, and also HEAD, OPTIONS, TRACE and CONNECT) gets a plaintext 400
  `private_method_unsupported`. A bad target, a kid that is not the seller's, or an
  envelope it cannot answer encrypted gets a plaintext 400; a failing app or an invalid app status gets an encrypted 500
  `internal_error`. Nothing raised while handling an encrypted request escapes the middleware.
- Seller key file: 64 hex digits, 32 raw bytes or a PKCS#8 PEM X25519 key. A file readable by group or others is refused
  (like an SSH key); for group-readable secret mounts (for example a Kubernetes or Docker secret) pass
  `SellerKey.from_file(path, allow_group_readable=True)`, or build the middleware with `key=SellerKey.from_file(...)`. A
  32-byte file that is all ASCII hex digits is rejected as a truncated hex key.
- Cross-implementation vectors: `tests/vectors/private402_v1.json` (regenerate with
  `python tests/vectors/gen_private402_v1.py`).

# KasGate HTTP 402 in any language

Copy-pasteable snippets, thin helpers and runnable examples for the KasGate 402 flow in nine languages. Each helper
uses the standard library (or, for Rust, one small HTTP client) and talks to the public **testnet-10** demo endpoint
`https://gw-kasgate.dagvault.io/p/kas-price`. Nothing here touches mainnet, signs a transaction or stores a secret.

## The 3-step flow

| Step | Request | Response |
| --- | --- | --- |
| 1 | `GET /p/kas-price` | `402` + `PAYMENT-REQUIRED` header (Base64 JSON x402 envelope) and the same offer as a JSON body. Prepaid-only endpoints send **no** header, only the body. |
| 2 | the same request + `X-KasGate-Prepaid: <token>` | `200` + the upstream body, `X-KasGate-Prepaid-Receipt` (Base64 JSON: `debitId`, `status`, `balanceSompi`, ...) and `X-KasGate-Response-Hash`. |
| 3 | `GET /v1/receipts/{txid}` with `txid = prepaid:<debitId>` (URL-encoded) | the signed `kasgate-receipt-v1` JSON. Public lookup by capability id; 404 `receipt_not_found` otherwise. |

Every example validates the id with `^(?:[0-9a-f]{64}|prepaid:<uuid>)$` **before** it goes into the URL, so a hostile gateway
cannot steer the receipt lookup with `../`, `?` or `#`. It also runs the checks that need no key material
(`scheme == kasgate-receipt-v1`, `txid`, and `response_sha256 == X-KasGate-Response-Hash`); it does **not** verify
`gateway_signature` (use `verify_receipt` / `verifyReceipt` from the SDKs below).

### About the prepaid token

`KASGATE_PREPAID_TOKEN` is the complete `X-KasGate-Prepaid` header value, `Base64(JSON{nonce, signature})`. The signature covers a
**single-use** debit challenge (`POST /v1/prepaid/challenge`, bound to the method, path + query and body), so every paid call needs
a fresh token and a replayed one answers 402. A prepaid balance comes from one on-chain deposit
(`POST /v1/prepaid/deposits`). The examples only *send* the token; signing needs the depositing key, which is why it is not done
here. The Python SDK does challenge, signing and retry in one call (`KasGateClient.prepaid_request`); packages/js-client covers
on-chain 402 payment, trials and receipt verification but does not port prepaid debits yet.

### Optional Private 402 headers

| Env var | Header sent on steps 1 and 2 |
| --- | --- |
| `KASGATE_ENCRYPTED=1` (`true`/`yes` also work) | `X-KasGate-Encrypted: 1`. The gateway accepts exactly one copy with the value `1`. |
| `KASGATE_REQUEST_TARGET=<value>` | `X-KasGate-Request-Target: <value>`. The gateway strips client copies before forwarding upstream and sets its own. |

These headers are only plumbing: a real Private 402 endpoint also expects a sealed (X25519) request envelope, which the SDKs build.
`kas-price` is a plain endpoint, so leave both unset there.

## Index

Run every command from this directory (`examples/any-language`) after `export KASGATE_PREPAID_TOKEN='<X-KasGate-Prepaid value>'`.

| Tier | Language | Dependencies | Files | One-line run command |
| --- | --- | --- | --- | --- |
| Tier 1 | [curl](curl/) | bash 3.2+, curl 7.55+ (jq or python3 optional) | [`kasgate-402.sh`](curl/kasgate-402.sh) | `bash curl/kasgate-402.sh` |
| Tier 1 | [python](python/) | Python 3.8+, stdlib only | [`kasgate_402.py`](python/kasgate_402.py), [`example.py`](python/example.py) | `python3 python/example.py` |
| Tier 1 | [js-ts](js-ts/) | Node 18+ (built-in `fetch`), zero packages; JSDoc types for TypeScript | [`kasgate402.mjs`](js-ts/kasgate402.mjs), [`example.mjs`](js-ts/example.mjs) | `node js-ts/example.mjs` |
| Tier 1 | [go](go/) | Go 1.21+, stdlib only | [`go.mod`](go/go.mod), [`main.go`](go/main.go), [`kasgate/client.go`](go/kasgate/client.go) | `(cd go && go run .)` |
| Tier 1 | [rust](rust/) | Rust 2021 + crates `ureq` (rustls), `serde_json`, `base64` (the std library has no TLS) | [`Cargo.toml`](rust/Cargo.toml), [`src/lib.rs`](rust/src/lib.rs), [`src/main.rs`](rust/src/main.rs) | `(cd rust && cargo run --release)` |
| Tier 2 | [csharp](csharp/) | .NET 8 SDK, zero NuGet packages | [`KasGate402.csproj`](csharp/KasGate402.csproj), [`KasGateClient.cs`](csharp/KasGateClient.cs), [`Program.cs`](csharp/Program.cs) | `dotnet run --project csharp` |
| Tier 2 | [java](java/) | JDK 11+ (`java.net.http`), zero dependencies | [`KasGateClient.java`](java/KasGateClient.java), [`KasGateExample.java`](java/KasGateExample.java) | `(cd java && javac -d out *.java && java -cp out KasGateExample)` |
| Tier 2 | [php](php/) | PHP 8.1+, stream wrapper only (no Composer, no ext-curl) | [`kasgate402.php`](php/kasgate402.php), [`example.php`](php/example.php) | `php php/example.php` |
| Tier 2 | [ruby](ruby/) | Ruby 3.0+, stdlib only | [`kasgate402.rb`](ruby/kasgate402.rb), [`example.rb`](ruby/example.rb) | `ruby ruby/example.rb` |

The default endpoint is the live testnet-10 demo. Step 1 works against it without any setup; steps 2-3 need a signed prepaid
token and an endpoint whose `accepts` list offers `kasgate-prepaid-v1`. Request the endpoint without a token to see what it offers.

## Configuration (identical in every language)

| Variable | Default | Meaning |
| --- | --- | --- |
| `KASGATE_GATEWAY_URL` | `https://gw-kasgate.dagvault.io` | Gateway base URL. `http://` is refused unless the host is `localhost`, `127.0.0.1` or `[::1]`, so the token never crosses the network in clear text. |
| `KASGATE_ENDPOINT_PATH` | `/p/kas-price` | Paid endpoint path. |
| `KASGATE_PREPAID_TOKEN` | none | Required for step 2: the `X-KasGate-Prepaid` header value. Never printed or logged. |
| `KASGATE_ENCRYPTED`, `KASGATE_REQUEST_TARGET` | unset | Optional Private 402 headers (above). |
| `KASGATE_TIMEOUT_SECONDS` | `20` | Explicit HTTP timeout. |

Exit codes: `0` success, `1` request or protocol failure (unexpected status, malformed receipt, receipt lookup failed), `2`
configuration error, including a missing `KASGATE_PREPAID_TOKEN` (step 1 still runs and prints the challenge). Redirects are never
followed, because a 3xx must not carry the token to another URL.

Output is the same in every language (`[1/3]` ... `[3/3]` lines, then `OK`), which is what the test harness asserts.

## Full SDKs

- **Python**: [`packages/buyer-sdk`](../../packages/buyer-sdk) (`kasgate-client`): on-chain 402 payment, prepaid debits, trials, Private 402 and `verify_receipt`.
- **JS/TS**: [`packages/js-client`](../../packages/js-client) (`kasgate-client`): on-chain 402 payment, trials, signed prepaid reads and `verifyReceipt`.

## Tests

`tests/integration/test_any_language_examples.py` starts a local mock gateway (402 -> prepaid retry -> receipt lookup) on
`127.0.0.1` and runs every example against it, offline. `curl`/bash and `python` always run; `node`, `go`, `cargo`
(needs crates.io to build), `dotnet`, `javac`/`java`, `php` and `ruby` run when installed and are skipped otherwise. It also checks
that the token is never printed, redirects are not followed, hostile receipt ids never reach a URL and the timeout is enforced.

```bash
cd tests/integration && pytest -q test_any_language_examples.py -rs
```

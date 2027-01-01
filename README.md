# KasGate

**A zero code x402 v2 pay per call gateway on Kaspa.** Put KasGate in front of any HTTP API and callers, including AI agents, pay per request in KAS. No SDK on the merchant side, no deploy, no custody.

> **Status: Mainnet.** KasGate is live on Kaspa mainnet. It is non custodial: KasGate never holds funds or private keys. It has been through an internal security review and has not yet had an independent security audit; an independent third party security audit is planned. Start with small amounts. The steps below were exercised on Kaspa testnet-10, which remains available for testing with free test KAS.

Kaspa Mainnet is live, and Testnet 10 remains publicly available at https://testnet.kasgate.app. Testers should start at `/beta` on the site (KasWare, the official TN-10 faucet, registering an API, the buyer SDK, and how to report bugs) and follow [test plan](docs/beta/TEST_PLAN.md). Operators bringing up the public stack should follow [docs/DEPLOY.md](docs/DEPLOY.md).

## Release 3

* **Local currency pricing:** Merchants can set prices in USD, EUR, GBP, CAD, AUD, JPY, CHF, NZD, SGD, HKD, SEK, NOK, DKK and RON. Each quote locks the exchange rate for 900 seconds. Stablecoin payouts stay pegged to USD.
* **Filing currency:** Merchants can choose any of the same currencies in their settings for their tax records. USD is the default.
* **CSV rates:** Completed refunds record the USD per KAS rate when the refund completed in `refund_kas_usd_rate` and the refund value in `refund_usd_value`. `filing_currency` records the filing currency for the order, with the filing currency per KAS at sale in `kas_filing_rate_at_sale` and at refund completion in `kas_filing_rate_at_refund`.

## How it works

1. A merchant signs in with a Kaspa wallet (KasWare), registers an upstream API URL and sets a price in KAS or USD. USD prices are converted to KAS at challenge time from a fail closed multi-source oracle, and the sompi amount is locked so it cannot change between the 402 and payment.
2. KasGate publishes a paywalled URL, `https://<gateway>/p/<slug>`. A request without payment gets **HTTP 402** and a `PAYMENT-REQUIRED` header describing the price, a one time nonce and where the money goes.
3. The buyer (or its agent) builds and signs **one Kaspa transaction** and retries with a `PAYMENT-SIGNATURE` header.
4. The gateway verifies it, submits it to the Kaspa network, waits until it is accepted, then forwards the request to the merchant's upstream and returns the response with a `PAYMENT-RESPONSE` receipt.

The scheme is `kaspa-exact-v1`. The full wire format, error codes and routes are in [docs/CONTRACTS.md](docs/CONTRACTS.md).

Listed endpoints are also published as a public, machine readable catalog at `GET /.well-known/x402` and `GET /v1/catalog` on the gateway (and as `GET /llms.txt` for agents). The buyer SDK can fetch it with `KasGateClient.discover()`, and the MCP server can search it and pay under a session spend cap. The catalog never includes API keys, emails, upstream URLs, or merchant settlement addresses.

Merchants can import a paid endpoint per operation from an OpenAPI 3.0 or 3.1 document (JSON or YAML) in the dashboard, via `POST /v1/endpoints/import`. Preview writes nothing; create is all-or-nothing. The contract is in [docs/CONTRACTS.md](docs/CONTRACTS.md) (v2.8) and [docs/OPENAPI_IMPORT.md](docs/OPENAPI_IMPORT.md).

### k402 wallets and agents work too

Every 402 is also a [k402](https://github.com/kaspa-402/k402) offer body (`{"k402": "0.2", "accepts": [...]}` with a `kaspa-utxo` offer), so an unmodified k402 client (`k402.Client` with a `kaspa-utxo` payer such as `HotWallet`) can pay a KasGate endpoint with no KasGate SDK. It pays the offer itself and retries with `X-K402-Payment: kaspa-utxo <txid> <payment_id>`.

**The platform fee still applies on this path.** The payer sends `amount_sompi` plus `facilitator_fee`. The offer quotes the owner share as `amount_sompi` and the KasGate fee as `facilitator_fee`, which the official wallet pays as output 1. `facilitator_fee` is only the k402 field name; KasGate uses no third party facilitator. The gateway looks the transaction up on its own node and serves the call only if output 0 pays the merchant exactly and output 1 pays the treasury exactly (checked by index and by address). A missing, short, swapped or redirected fee output is refused. **Anti-front-running amount tag:** each k402 offer adds a random tag of under 0.01 KAS (1,000,000 sompi) to the merchant share. k402 transactions carry no nonce or payer proof, so the exact amounts are what tie a transaction to one offer; the tag makes another caller's offer for the same endpoint very unlikely to match your transaction. For USD priced endpoints the offer uses the same locked KAS quote as the `PAYMENT-REQUIRED` challenge, and if the KAS/USD price is unavailable the gateway answers `503 price_unavailable` with no offer at all. Details are in CONTRACT v2.9 of [docs/CONTRACTS.md](docs/CONTRACTS.md). Only `kaspa-utxo` is supported; `kaspa-session` and `kaspa-channel` are not.

Known upstream issue: with `kaspa==2.1.0`, `k402.wallet.HotWallet(..., network="testnet-10")` fails in its constructor ("Invalid network type"). Its `pay()` and `k402.Client` work, and mainnet is unaffected. Testnet-10 testers need a payer that builds the same transaction (see the k402 scenario in [test plan](docs/beta/TEST_PLAN.md)).

### Works with kaspa-x402 wallets and agents

Every 402 also offers the community [kaspa-x402](https://github.com/elldeeone/kaspa-x402) `exact` payment (binding `kaspa-exact-v2`, profile `standard-native`). The `PAYMENT-REQUIRED` header is a standard x402 v2 envelope: the `exact` entry first, then KasGate's own `kaspa-exact-v1` terms. So `@kaspa-x402/client` (1.0.3) can pay a KasGate endpoint with no KasGate SDK. It signs one transaction that pays the merchant, binds it to the exact request (method, URL, body) with a signed authorization, and retries with `PAYMENT-SIGNATURE`. On Mainnet, configure the client with `allowMainnet: true`; the default is `false`. The gateway verifies the payment the same way the official verifier does, waits until the network accepts it, and returns the standard `SettlementResponse` in `PAYMENT-RESPONSE`.

`paidFetch()` requires the destination to match a canonical HTTPS origin listed in `FundingPolicy.allowedOrigins`. In Node, it needs a bounded transport such as `createNodeBoundedFetch` from `@kaspa-x402/client/node`. It rejects redirects and changes to the effective URL. The client has no standalone wallet: `@kaspa-x402/adapters` is not published on npm, so callers must supply their own `ExactFundingProvider` and `AddressCodec` implementations.

**No platform fee on kaspa-x402 payments.** On this path, which uses the x402 v2 `exact` scheme, the merchant receives the full price and there is no treasury output. KasGate and k402 payments are unchanged and still carry the platform fee. USD priced endpoints offer the same locked KAS amount on every path, and if the KAS/USD price is unavailable the gateway answers `503 price_unavailable` with no offer at all. Repeating a payment with the same payment identifier is idempotent. Two KasGate policies apply on this path: the merchant output must be at least 0.2 KAS, and signatures must use SIGHASH_ALL. Details are in CONTRACT v2.10 of [docs/CONTRACTS.md](docs/CONTRACTS.md). Batch settlement and the additive and hash-chain exact profiles are not supported.

The KasGate buyer SDK reads the new envelope. Copies of the SDK from before CONTRACT v2.10 reject the envelope header and need to be updated.

### Prepaid credit for micro-priced calls

A buyer can deposit once and then pay many calls without a transaction each (CONTRACT v2.11, scheme `kasgate-prepaid-v1`). The deposit is an ordinary KasGate payment of at least 0.6 KAS to the merchant: output 0 pays the merchant, output 1 pays the platform fee (`max(ceil(1% of deposit), 0.2 KAS)` for standard endpoints), and the merchant share becomes credit for that buyer key at that merchant. Each later call asks `POST /v1/prepaid/challenge` for a one time challenge bound to the exact method, path, query and body hash, signs it with the depositing key and sends it as `X-KasGate-Prepaid`. The gateway debits the balance atomically (it can never go negative, and a replayed signature debits at most once) and returns an `X-KasGate-Prepaid-Receipt`. If the upstream gives no response or a 5xx, the debit is refunded.

Merchants can mark an endpoint **prepaid only** and price it below the 0.6 KAS onchain minimum (down to 1 sompi); its 402 then offers only the prepaid terms. Every other endpoint accepts both per call payments and prepaid debits. KasGate still holds no coins: the deposit already paid the merchant onchain, and unused credit is something the merchant owes in calls. The buyer SDK (`prepaid_deposit`, `prepaid_request`, `prepaid_balance`) and the MCP server (`prepaid_deposit`, `call_prepaid_endpoint`, `prepaid_balance`) support it, and the dashboard shows balances, deposits and debits.

**Refunds and expiry (CONTRACT v2.13).** A buyer can ask for unused credit back with a signed request (`POST /v1/prepaid/refunds/challenge`, then `POST /v1/prepaid/refunds`; SDK `prepaid_refund_request`, MCP `prepaid_refund_request`). The amount is set aside at once. The merchant pays it onchain from their own wallet, exactly the refund amount to the depositing address with no platform fee, carrying the refund's payload (`kasgate:v1:refund:<id>`), and posts the txId (or the signed transaction) to `POST /v1/prepaid/refunds/{id}/payout`, after claiming it with `POST /v1/prepaid/refunds/{id}/claim` so the buyer can no longer cancel; the gateway debits the ledger only once that payout is accepted onchain, keeps every attempted txId, and records it in `GET /v1/prepaid/ledger`. Merchants can also make credit expire after N days (`PATCH /v1/merchants/me`, or per endpoint with `prepaid_expiry_days`); a policy applies from a buyer's next deposit, never to credit already promised. Webhooks: `prepaid.refund.requested|paid|rejected|cancelled|payout_reverted` and `prepaid.credit.expired`. Behind a reverse proxy set `TRUSTED_PROXY_IPS` so per-IP rate limits see the real client. Details in [docs/CONTRACTS.md](docs/CONTRACTS.md#contract-v213--prepaid-refunds-and-credit-expiry-additive-supersedes-there-is-no-withdrawal-route-in-v211).

### Free trial calls and merchant webhooks

Merchants can give each buyer wallet a few free calls per endpoint (CONTRACT v2.12, scheme `kasgate-trial-v1`, 0 to 100 calls, plus a daily cap across all buyers). The buyer proves the wallet with a signed, single use challenge bound to the exact request; the counters are enforced atomically in Postgres, so concurrent calls can never exceed the trial. Trial calls move no coins and carry no fee. Once the trial is used up the gateway answers with its normal 402 and the call is paid as usual. The buyer SDK and the MCP paying tools use an offered trial automatically before paying.

Merchants can also register HTTPS webhooks for `payment.settled`, `prepaid.deposit`, `prepaid.debit`, `trial.used`, `endpoint.created` and `endpoint.updated`. Deliveries are HMAC-SHA256 signed with a per-webhook secret (shown once, stored encrypted) and a timestamp for replay protection, written to a durable outbox in the same transaction as the payment, retried with exponential backoff, dead-lettered after 8 attempts and redeliverable from the dashboard. Webhook targets go through the same SSRF guard as upstream APIs, and a failing webhook can never slow down or fail a payment.

### Non custodial by construction

Funds never pass through KasGate. Every payment is a single onchain transaction signed by the buyer:

| Output | Receives | Amount |
| --- | --- | --- |
| 0 | The merchant's own wallet | The price minus the platform fee |
| 1 | The platform treasury | `max(ceil(1% of price), 0.2 KAS)` for standard endpoints on `kaspa-exact-v1` and k402; KasRelay endpoints are the exception at 1.5% |
| 2+ | Change back to the buyer | Only change is allowed here |

For GateKeeper and HTTP 402, the platform fee for standard endpoints is `max(ceil(price x 1%), 0.2 KAS)`, rounded up to a whole sompi. KasRelay endpoints are the exception: they charge 1.5% of metered spend, with the same 0.2 KAS minimum. The 0.2 KAS minimum exists because it is the practical minimum size of a separate fee output on L1.

- `kaspa-exact-v1`: the fee is included in `amount`, and one transaction sends output 0 to the owner's `payTo` and output 1 to the treasury.
- k402 `kaspa-utxo`: the payer sends `amount_sompi` plus `facilitator_fee`. The owner's `amount_sompi` includes an identifying amount under 0.01 KAS.
- `exact` (x402 v2): no platform fee; the owner receives the full price.

The minimum endpoint price for split payments is 0.6 KAS, so that the outputs stay within Kaspa's storage mass limit. A 0.6 KAS `kaspa-exact-v1` payment sends 0.4 KAS to the owner and 0.2 KAS to the fee. Network fees are passed on at cost. KasGate holds no private keys.

### GateKeeper Machine Payments Protocol (`method="kaspa"`)

GateKeeper also speaks the Machine Payments Protocol from `draft-httpauth-payment-01` with `method="kaspa"`. The rail is additive: the same HTTP 402 response carries `WWW-Authenticate: Payment` challenges (`intent="charge"`, and `intent="session"` when prepaid sessions apply) alongside the existing x402 `PAYMENT-REQUIRED` and k402 headers. The client retries with `Authorization: Payment <base64url JSON>`, and a successful response returns a `Payment-Receipt` header with a BIP 340 signed receipt and a link to the public keys at `/.well-known/kasgate-keys.json` on the gateway. Existing x402 and k402 clients keep working unchanged. Read the [open companion spec](docs/specs/mpp-method-kaspa-01.md) and the [Machine Payments Protocol guide](https://kasgate.app/docs/mpp).

## KasGate Pay

KasGate Pay is non custodial merchant checkout on Kaspa. Buyers pay in KAS, and merchants choose to settle in Direct KAS, USDC, or USDT on supported chains. Every settled payment is confirmed on chain automatically.

- **Pay Links:** shareable hosted checkout links for invoices, chats, and social posts, created in the merchant dashboard. Overview: [kasgate.app/pay](https://kasgate.app/pay).
- **Counter Mode POS:** turns any phone or tablet into a register. Staff unlock it with a PIN, ring up a sale, and show the customer a QR charge. Register: [kasgate.app/pos](https://kasgate.app/pos). Setup steps are in the [KasGate Pay guide](https://kasgate.app/docs/pay#pos-setup).
- **Shopify plugin:** accept KasGate Pay at Shopify checkout as an offsite payment method. Setup guide: [kasgate.app/docs/shopify](https://kasgate.app/docs/shopify).
- **WooCommerce plugin:** accept KasGate Pay in a WooCommerce store. Setup guide: [kasgate.app/docs/woocommerce](https://kasgate.app/docs/woocommerce).
- **One line HTML embed:** paste one script tag to add a Pay with KasGate Pay button next to each price on any page.
- **Buy KAS and Sell KAS:** buyers who need KAS can [buy KAS by card](https://kasgate.app/go/buy-kas), and merchants can [sell KAS for cash](https://kasgate.app/go/sell-kas). Both links open a third party card purchase or cash out partner in a new tab, and KasGate never holds the funds.

### Walletless merchant sign up and sign in

Merchants no longer need a Kaspa wallet to open a store. They can sign up or sign in with a 6 digit code sent to their email, then add a passkey for one tap sign in later. Kaspa wallet sign in still works as before. Start at [kasgate.app/onboarding](https://kasgate.app/onboarding) or [kasgate.app/login](https://kasgate.app/login).

### Guided Store Setup (optional helper)

Guided Store Setup is an optional helper that sits alongside self serve setup for WooCommerce and Shopify stores. It never replaces self serve setup. Guided Store Setup is live on both Testnet 10 and Mainnet. You can still test on Testnet 10 first before connecting Mainnet if you prefer.

- **WooCommerce:** you confirm ownership with a signed 15 minute one time plugin pairing code that you generate inside WP Admin, under WooCommerce, Settings, Payments, KasGate Pay. No admin REST keys are required.
- **Shopify:** Pay Link Assisted is the default mode (Mode B) and needs no Shopify Payments Partner approval. Payments Partner Dev Bridge (Mode A) is an opt in mode.
- Setup stays on Testnet 10 until a verified Testnet payment check passes and the merchant approves going live.
- Before every write, the merchant reviews the exact change and gives an explicit per step confirmation.
- After 2 consecutive failures, setup stops and hands off to a person for human setup help.
- The action log records every step, and one tap rollback can revert the staged changes.

### Buyer tax receipts and the unified order view

Once a payment settles, the paid confirmation screen shows a unified order audit and tax receipt, with no sign up needed for the buyer. From there the buyer can download a 25 column tax CSV in one click, print or save a clean 1 page PDF receipt, or open the permanent receipt page at `/pay/receipt/<session_id>`, which can be bookmarked and printed later. The same unified order view, with the Kaspa input transaction, the stablecoin payout transaction, and one click Tax CSV and Print or Save PDF buttons for every settled order, is in the merchant dashboard under Orders & Receipts. Receipts are signed with BIP 340, and anyone can verify them against the public keys at `/.well-known/kasgate-keys.json` on the gateway (`https://gw.kasgate.app/.well-known/kasgate-keys.json` on mainnet, `https://gw-testnet.kasgate.app/.well-known/kasgate-keys.json` on the testnet).

### Pricing abuse resistance

KasGate makes sudden price changes visible and lets buyers and agents refuse a quote that drifted above what they agreed to.

- **Price change cooldowns and spike warnings.** Price changes are subject to a cooldown, and a sharp increase raises a spike warning. Every item in `GET /v1/directory` and `GET /.well-known/kasrelay.json` can carry `price_updated_at`, `previous_price_sompi`, `price_spike_warning`, `circuit_broken`, `circuit_broken_until`, `reputation_score` (0 to 100, 100 by default) and `dispute_count_30d` (0 by default). The public directory shows a Price spike badge, a Paused badge while a listing is circuit broken, and the reputation score with the dispute count.
- **Buyer and agent price pinning.** Send `X-KasGate-Expected-Price-Sompi`, `X-KasGate-Max-Drift-Bps` and `X-KasGate-Max-Price-Sompi`. If the seller quote drifts above the pin, the gateway returns HTTP `409` `price_drift_exceeded`.
- **Receipt backed disputes.** `POST /v1/disputes` accepts `{ receipt, reason, details }` with a signed `kasgate-receipt-v2` that includes `response_sha256` and the payment proof. Disputes are non custodial: KasGate never holds funds or moves money. Verified disputes feed into reputation demotion and temporary circuit breaking.

### Directory categories and utility pack

The public directory groups endpoints into five categories, shown with human readable labels in the category filters and on each card. Older spellings such as `market data` are matched to the same category.

| Category | Slug | Endpoints |
| --- | --- | --- |
| Kaspa | `kaspa` | `gatekeeper`, `kaspa-network`, `kaspa-address`, `kaspa-tx` |
| Market Data | `market-data` | `kas-price`, `crypto-prices` |
| Web Tools | `web-tools` | `url-to-markdown`, `url-screenshot`, `pdf-to-markdown`, `rss-to-json`, `web-metadata` |
| Network & Security | `network-security` | `dns-whois`, `domain-security` |
| Utilities | `utilities` | `weather` |

The self hosted utility pack adds five endpoints. Like every paid endpoint, a request without payment gets HTTP 402 with the payment terms.

- **URL Screenshot and PDF Render.** Renders a public page as PNG or PDF (`format`: `png` or `pdf`; optional `full_page=true`).
  ```bash
  curl -i "https://api.kasgate.app/p/url-screenshot?url=https://example.com&format=png&width=1280&height=800"
  ```
- **PDF to Markdown and Table Extractor.** Converts a public PDF, including its tables, to Markdown.
  ```bash
  curl -i "https://api.kasgate.app/p/pdf-to-markdown?url=https://kasgate.app/sample.pdf&max_pages=25"
  ```
- **Domain Security and TLS Audit.** Reports certificate expiry, issuer and SANs, HTTP security headers, and SPF and DMARC records (plus DKIM with the optional `dkim_selector`).
  ```bash
  curl -i "https://api.kasgate.app/p/domain-security?domain=kasgate.app"
  ```
- **RSS and Atom Feed Normalizer.** Returns feed items as normalized JSON.
  ```bash
  curl -i "https://api.kasgate.app/p/rss-to-json?url=https://kasgate.app/feed.xml&limit=20"
  ```
- **Structured Metadata and Sitemap Extractor.** Returns OpenGraph tags, Twitter cards, JSON LD and, when asked, sitemap URLs.
  ```bash
  curl -i "https://api.kasgate.app/p/web-metadata?url=https://example.com&include_sitemap=true&max_sitemap_urls=50"
  ```

### Merchants Accepting KasGate showcase

[Merchants Accepting KasGate](https://kasgate.app/merchants) is a public, opt in showcase of stores that accept KasGate payments. Listing is free. A merchant opts in from the dashboard showcase tab (`/dashboard?tab=showcase`) with a business name, channel type, `https://` website URL, category and a short description of up to 240 characters, plus optional city, country, `https://` logo URL and Pay Link slug. Listing needs a verified email and an active KasGate Pay link or a connected store, and every submission is reviewed before it goes live. The showcase is separate from the API directory, which lists pay per call APIs.

The public list is `GET /v1/merchants?category=&channel_type=&q=&limit=50&offset=0` on the gateway. It returns approved merchants with `total`, `categories` and `channel_types`. Channel types are `online_store`, `shopify`, `woocommerce`, `brick_and_mortar` and `website`. Categories are `retail`, `food-and-drink`, `digital-goods`, `services`, `hospitality`, `gaming` and `other`. The website reads it through the same origin route `GET /api/merchants`.

## Kaspa L1 webhooks and pay per call APIs

Real time Kaspa L1 webhooks post HMAC SHA256 signed HTTPS events (`utxo.incoming`, `utxo.outgoing`, `utxo.confirmed`) with a five minute replay window whenever UTXOs arrive, leave, or reach confirmations on a watched address. Merchants manage subscriptions at `/dashboard?tab=l1-webhooks` or through `/api/l1-webhooks/subscriptions` with prepaid tokens (`X-KasGate-Prepaid`) or HTTP 402 (`PAYMENT-REQUIRED` and `PAYMENT-SIGNATURE`).

Pay per call Kaspa L1 directory endpoints under the `kaspa` category (`60000000` sompi, 1 free trial call) include `/p/kaspa-utxos` and `/p/kaspa-tx-decode` on Mainnet and Testnet 10, plus `/p/kcc20-decode` on Testnet 10 only. Full schemas and verification examples are in [kasgate.app/docs/kaspa-l1](https://kasgate.app/docs/kaspa-l1).

## Agent budgets and one line MCP onboarding

Scoped agent budget keys (`kgb_...`) give autonomous agents and MCP clients a capped spending budget. Each key has a per call cap, a daily limit and a total limit, an optional allowlist of endpoint slugs, an optional expiry, and can be revoked instantly. Manage keys from the dashboard at `/dashboard?tab=agent-budgets`. The website proxies `GET /api/agent-budgets/keys`, `POST /api/agent-budgets/keys` and `POST /api/agent-budgets/keys/{key_id}/revoke` to the gateway with the signed in session, and the plaintext key is shown only once when it is created.

MCP clients can also enforce local safety caps with `KASGATE_AGENT_BUDGET_KEY`, `KASGATE_MAX_PER_CALL_KAS` and `KASGATE_DAILY_LIMIT_KAS`.

One line MCP setup:

```bash
claude mcp add kasgate -s user -- npx -y @kasgate/mcp-server@latest
npx -y @kasgate/mcp-server
```

The first command adds KasGate to Claude Code. The second starts the server for Cursor or any MCP client. On first run the local wallet is set up automatically in `~/.kasgate/` with strict `0600` permissions, and the private key never leaves your machine.

Buyer guarantees: try free with no wallet, and nothing is charged if the upstream call fails. Full details are in [kasgate.app/docs/agent-budgets](https://kasgate.app/docs/agent-budgets).

## Architecture

| Component | Path | Stack | Role |
| --- | --- | --- | --- |
| Gateway | [`apps/gateway`](apps/gateway) | Python 3.12, FastAPI, PostgreSQL 16, Redis 7 | The 402 paywall proxy, payment verification and settlement, merchant API, price oracle |
| Web | [`apps/web`](apps/web) | Next.js 15, TypeScript, Tailwind | Landing page, wallet signup and login, dashboard, settlements, analytics, tax CSV, public directory |
| Buyer SDK | [`packages/buyer-sdk`](packages/buyer-sdk) | Python, httpx | `KasGateClient`: discovers the public catalog and pays 402 challenges automatically, with a client side spend cap |
| MCP server | [`packages/mcp-server`](packages/mcp-server) | Python, MCP over stdio | Lets an AI agent search the catalog, inspect an endpoint, and pay for calls under a per call maximum and a session spend cap |
| Integration tests | [`tests/integration`](tests/integration) | pytest | Offline, live and funded red-team suites against a running gateway |
| Infra | [`infra`](infra) | Docker Compose | Postgres, Redis, gateway, web, and an optional own `kaspad` node |

The gateway talks to Kaspa through public nodes (the wRPC Resolver) by default. You can point it at your own node with `KASPA_RPC_URL`.

## Quickstart

The full step by step guide is **[docs/RUNBOOK.md](docs/RUNBOOK.md)**: configuring `infra/.env`, starting the stack with Docker Compose, funding a testnet-10 wallet, registering a merchant, creating an endpoint, paying it with the SDK or the MCP server, running every test suite, and the production checklist. Public testnet hosting (server setup, secure public tunnel, go-live checklist) is in **[docs/DEPLOY.md](docs/DEPLOY.md)**.

In short:

```bash
cp infra/.env.example infra/.env     # then set ENCRYPTION_KEY and the passwords, see the runbook
cd infra && docker compose up -d --build
```

Offline tests (no funds, no network access to Kaspa needed):

```bash
cd apps/gateway && pip install -r requirements-dev.txt && pytest -q && ruff check . && mypy --strict app
pip install -e "packages/buyer-sdk[test]" -e "packages/mcp-server[test]"
(cd packages/buyer-sdk && pytest -q) && (cd packages/mcp-server && pytest -q)
cd apps/web && npm ci && npm run typecheck && npm run lint && npm run build
```

## Interactive Onboarding and Trial Playground

- **Directory Free Trial Playground:** Eligible endpoints on `/directory` expose a one click **Run Free Trial** action backed by `POST /v1/directory/{slug}/playground-trial`, displaying HTTP status, latency, and formatted response output in browser with no wallet required.
- **Interactive Checkout Preview:** Merchants can open **Preview Live Checkout** from `/` or `/pay` to test sample items, settlement rails, QR output, and the non custodial settlement flow before creating an account.
- **Guided Merchant Onboarding:** New accounts on `/dashboard` see a dismissible three step checklist to pick a primary path (Store / Checkout or API / Agent), save a Kaspa receive address, and create a first pay link or endpoint.

## Machine readable docs and OpenAPI

Autonomous agents and code generators can read KasGate documentation directly without scraping HTML:

- Short index with task table: `https://kasgate.app/llms.txt` (Testnet 10: `https://testnet.kasgate.app/llms.txt`)
- Complete documentation bundle: `https://kasgate.app/llms-full.txt` (Testnet 10: `https://testnet.kasgate.app/llms-full.txt`)
- Markdown guides: append `.md` to any docs route (`/docs.md`, `/docs/pay.md`, `/docs/mcp.md`, `/docs/agent-budgets.md`, `/docs/kaspa-l1.md`, `/docs/directory.md`) or send `Accept: text/markdown` to `/docs` or any `/docs/<slug>` route.
- Live OpenAPI 3.1 specs: `https://kasgate.app/openapi.json` and `https://kasgate.app/openapi.yaml` (Testnet 10: `https://testnet.kasgate.app/openapi.json` and `https://testnet.kasgate.app/openapi.yaml`).

## MCP Server and Agent Wallet

Connect Claude Desktop, Cursor, or ChatGPT to KasGate paid endpoints with a local, fail closed Agent Wallet (`packages/mcp-server-node`):

```bash
npx @kasgate/mcp-server init --network mainnet --max-per-payment 5 --daily-cap 25
```

Add the MCP server to Claude Desktop, Cursor (`.cursor/mcp.json`), or ChatGPT:

```json
{
  "mcpServers": {
    "kasgate": {
      "command": "npx",
      "args": ["-y", "@kasgate/mcp-server"],
      "env": {
        "KASGATE_MAX_PER_PAYMENT_KAS": "5",
        "KASGATE_DAILY_CAP_KAS": "25"
      }
    }
  }
}
```

The Agent Wallet stores keys locally with `0600` permissions, supports scoped revocable agent sub keys (`kasgate-mcp agent-key create|list|revoke` and `serve --agent-key <id>`) with BIP 340 `X-KasGate-Agent-Sig` provenance and treasury key isolation, verifies gateway signed delivery receipts into a unified earn and spend ledger (`kasgate-mcp earn`, `kasgate-mcp ledger export`), enforces exact per payment and persistent 24h daily spend caps plus optional seller allowlists before signing, and exposes 10 tools over stdio: `list_directory`, `quote_endpoint`, `call_paid_endpoint`, `wallet_status`, read only `agent_ledger_summary`, plus `vault_open`, `vault_check`, and `vault_close` for payment channels (Testnet 10 only), `budget_status`, and `pay_invoice_with_kas` (disabled until the wallet owner enables it locally). See [`packages/mcp-server-node/README.md`](packages/mcp-server-node/README.md) for CLI and guardrail details.

### Glama MCP Listing

The KasGate MCP server is listed on Glama at [glama.ai/mcp/servers/Kasgate/kasgate](https://glama.ai/mcp/servers/Kasgate/kasgate). On the listing you can browse the server's tools, check its quality score, and test the server online using [MCP Inspector](https://glama.ai/mcp/inspector) before installing it.

The KasGate MCP server is also listed on mcprush, where it is graded A:

[![KasGate MCP server](https://mcprush.com/badge/kasgate-mcp/card.svg)](https://mcprush.com/to/kasgate-mcp?ref=badge)

### Agent Framework Example

Run the KasGate MCP server over stdio from an agent built with the Vercel AI SDK. Install the dependencies with `npm install ai @ai-sdk/mcp @ai-sdk/openai`, then run this file:

```ts
import { openai } from '@ai-sdk/openai';
import { generateText, isStepCount } from 'ai';
import { createMCPClient } from '@ai-sdk/mcp';
import { StdioMCPTransport } from '@ai-sdk/mcp/mcp-stdio';

async function main() {
  let mcpClient;

  try {
    mcpClient = await createMCPClient({
      transport: new StdioMCPTransport({
        command: 'npx',
        args: ['-y', '@kasgate/mcp-server'],
      }),
    });

    const { text } = await generateText({
      model: openai('gpt-5'),
      tools: await mcpClient.tools(),
      stopWhen: isStepCount(5),
      prompt:
        'Use list_directory to find KasGate endpoints about price, then use quote_endpoint on the best match and report its price in KAS. Do not pay for anything.',
    });

    console.log(text);
  } finally {
    await mcpClient?.close();
  }
}

main().catch(console.error);
```

## Security model

Details and rationale are in [docs/CONTRACTS.md](docs/CONTRACTS.md) (the `CONTRACT v2.x` sections).

- **Nonce payload binding.** Each 402 carries a one time nonce that the gateway stores. The signed transaction must carry the payload `kasgate:v1:<nonce>`. The gateway verifies against the challenge it issued, never one the client sends, and consumes the nonce only after settlement.
- **Payer proof (`payerProof`).** The buyer also signs `kasgate:v1:<nonce>:<txId>` with the key of the paying address, and at least one input must be spent from that address. Someone who only sees the transaction in the mempool cannot present it as their own, which closes front-running.
- **Replay locks.** A Redis lock per transaction id and per nonce, plus a unique database constraint on the nonce, so a payment settles once. Concurrent replays of one signature give exactly one success and `409` for the rest.
- **Exact amounts and outputs.** The gateway checks the outputs, the fee split, the network and the input values it reads from the node itself, not the values the client claims.
- **SSRF guard.** Merchant upstreams must resolve to global IP addresses. DNS is resolved at request time and pinned for the connection, private and loopback ranges are refused, and redirects are not followed.
- **Wallet-proof auth.** Registration and login need a signed, single use, domain-bound challenge from the merchant's wallet. API keys are shown once and stored only as a hash. Upstream secret headers are encrypted at rest.
- **Rate limits and fail closed behaviour.** Per-IP limits on signup, auth and unpaid requests, and a `503` rather than a silent pass if Redis is down.

Known behaviour you should read before running it: settlement happens onchain *before* the upstream is called. If the upstream then fails, the buyer retries with the same `PAYMENT-SIGNATURE` and the gateway redelivers without charging again, within a limited window. If the last delivery still fails, the merchant share becomes prepaid credit for that buyer at that merchant (automatic credit for failed delivery, merchants can opt out; nothing is refunded onchain), see [docs/FAILED_DELIVERY_CREDITS.md](docs/FAILED_DELIVERY_CREDITS.md). See the production checklist in the runbook.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Verified testnet results

Run on Kaspa testnet-10 with the real engine, public nodes and `SETTLEMENT_MODE=accepted`. Details are in [section 10 of the runbook](docs/RUNBOOK.md#10-verified-results).

- **Funded end to end tier: 11 passed, 1 skipped**, covering the happy path, replays, tampered transactions, a front-runner and an upstream failure with redelivery. Full integration suite against the live gateway: 316 passed, 4 skipped.
- Every payment split onchain exactly as specified: 0.4 KAS to the merchant (output 0), 0.2 KAS to the treasury (output 1), with the payload `kasgate:v1:<nonce>`. Settlement took about 1 to 3 seconds.
- Full website flow (wallet signup, endpoint creation, paid call, dashboard, key rotation, logout) and a signup and login with the real KasWare extension.

Example transactions on the testnet-10 explorer:

- Funded-run happy path: [`e710f434…be0673`](https://explorer-tn10.kaspa.org/txs/e710f43443383858728eab5331d10691c4e087754e880efd6b350a1b65be0673)
- Full-stack run through the website: [`143037df…d94696`](https://explorer-tn10.kaspa.org/txs/143037df56473da6be7dbf1ce3299cfb1eadf4a873e12ae61725abec55d94696)

Offline suites (no network, no funds): gateway (the k402 end to end test needs the k402 checkout, see `K402_SRC`), buyer SDK, JS client, MCP server and the integration offline tier. They run in CI on every push and pull request; run them for current counts.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Please read [SECURITY.md](SECURITY.md) before reporting anything security related.

## License

[MIT](LICENSE) © 2026 KasGate contributors

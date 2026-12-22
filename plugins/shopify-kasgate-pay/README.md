# KasGate Pay for Shopify

An **offsite payments app bridge** that lets Shopify merchants accept Kaspa (KAS) payments through the hosted, **non-custodial** KasGate Pay checkout.

- When a buyer chooses KasGate Pay at Shopify checkout, Shopify asks this bridge to start the payment. The bridge creates a **single-use, fixed-price** KasGate Pay payment link for the order total and returns the hosted checkout URL, where Shopify redirects the buyer.
- Buyers pay from their own Kaspa wallet. Funds settle **directly to the merchant's own payout address**. The bridge never asks for, stores or handles private keys or seed phrases, and KasGate never holds merchant funds.
- Signed **HMAC-SHA256** KasGate webhooks tell the bridge when the payment is detected and confirmed; the bridge then updates the Shopify payment session through the Payments Apps GraphQL API.
- Pure Node.js 20+ (ES modules) with **zero runtime dependencies**.

> Payments app extensions require approval as a Shopify Payments Partner. Test on a development store and on Kaspa Testnet before going live.

## Requirements

- Node.js 20 or newer
- A Shopify app with an offsite payments extension (Payments Partner approval)
- A KasGate merchant account with a merchant API key (`kg_...`) and a webhook signing secret (`whsec_...`)
- A public HTTPS host for this bridge

## Configuration

| Variable | Required | Description |
| --- | --- | --- |
| `SHOPIFY_API_KEY` | yes | Shopify app client id. |
| `SHOPIFY_API_SECRET` | yes | Shopify app client secret, used to verify `X-Shopify-Hmac-Sha256` on compliance webhooks. |
| `SHOPIFY_SHOP_DOMAIN` / `SHOPIFY_ACCESS_TOKEN` | yes* | The shop's `*.myshopify.com` domain and the app's offline access token for that shop (scope `write_payment_sessions`). |
| `SHOPIFY_ACCESS_TOKENS` | yes* | Alternative for several shops: JSON object `{"shop.myshopify.com": "token"}`. *Configure one of the two token options. |
| `SHOPIFY_API_VERSION` | no | Payments Apps API version (default `2026-10`). |
| `KASGATE_API_KEY` | yes | KasGate merchant API key (`kg_...`), used only to create payment links. |
| `KASGATE_WEBHOOK_SECRET` | yes | Signing secret of the KasGate webhook that points at this bridge. |
| `KASGATE_WEBHOOK_SECRET_PREVIOUS` | no | Previous secret, accepted in addition during a manual rotation. |
| `KASGATE_NETWORK` | no | `testnet` (default) or `mainnet`. Webhooks from the other network are rejected. |
| `KASGATE_GATEWAY_URL` | no | Defaults to `https://gw-testnet.kasgate.app` (Testnet) or `https://gw.kasgate.app` (Mainnet). Public `https://` only. |
| `KASGATE_CHECKOUT_URL` | no | Defaults to `https://testnet.kasgate.app` (Testnet) or `https://kasgate.app` (Mainnet). Public `https://` only. |
| `KASGATE_SETTLEMENT_ASSET` | no | `KAS` (default), `USDC` or `USDT`. Buyers always pay in KAS. |
| `STORE_FILE` | no | Path of a JSON file that persists payment correlations. Default: in-memory (lost on restart). |
| `PENDING_EXPIRY_HOURS` | no | `pendingExpiresAt` sent with `paymentSessionPending` (default and maximum 72). |
| `REJECT_ON_QUOTE_EXPIRED` | no | `true` to reject the Shopify payment session when KasGate reports `payment.expired` (see below). Default `false`. |
| `PORT` / `HOST` | no | Listen port (default `8787`) and host (default `0.0.0.0`). |

## Run

```bash
npm start
```

Put the bridge behind HTTPS and configure the offsite payments extension's **payment session URL** as:

```
https://your-app-host.example.com/shopify/payments/start
```

In the KasGate merchant dashboard create a webhook with URL `https://your-app-host.example.com/webhooks/kasgate`, subscribed to `payment.detected`, `payment.confirmed`, `settlement.completed` and `payment.expired`, and copy its signing secret into `KASGATE_WEBHOOK_SECRET`.

Configure the mandatory compliance webhooks as in `shopify.app.toml.example` (endpoint `/webhooks/shopify/compliance`).

## Endpoints

| Method & path | Purpose |
| --- | --- |
| `GET /healthz` | Liveness check. |
| `POST /shopify/payments/start` | Shopify offsite payment session start. Validates the request and answers `{"redirect_url": "<checkout>/pay/<slug>"}`. |
| `POST /webhooks/kasgate` | Signed KasGate webhook deliveries. |
| `POST /webhooks/shopify/compliance` | `customers/data_request`, `customers/redact`, `shop/redact`. |

## How it works

1. **Start.** Shopify sends the payment session (`id`, `gid`, `amount`, `currency`, `payment_method.data.cancel_url`) with the `Shopify-Shop-Domain` header. The bridge checks that:
   - the shop domain is a `*.myshopify.com` domain and, when shops are configured, one this bridge serves;
   - `gid` is `gid://shopify/PaymentSession/<id>`;
   - the currency is `USD` (KasGate Pay checkouts are priced in USD) and the amount is a positive decimal with at most 2 decimals;
   - `cancel_url` (and any return URL) is `https://` without credentials, is not another shop's `myshopify.com` domain, and is not a private, loopback or local host. Custom storefront domains are accepted because Shopify checkout URLs use the merchant's storefront domain.

   It then calls `POST /v1/pay/links` with `reusable: false` and stores the correlation `{ payment_session_id, shop, slug, expected_amount_usd, currency, network }`. No customer personal data from the Shopify request is stored. Shopify retries reuse the same link.
2. **Payment.** The buyer pays on `<checkout>/pay/<slug>`. KasGate opens a checkout session bound to the link whose `order_id` is `link-<slug>`, which maps the webhook back to the Shopify payment session.
3. **Webhooks.**
   - `payment.detected`: `paymentSessionPending` with reason `PARTNER_ACTION_REQUIRED`.
   - `payment.confirmed` / `settlement.completed`: the reported `amount_usd` must equal the expected amount exactly (integer cents); then `paymentSessionResolve`.
   - `payment.expired`: recorded only, by default. KasGate emits this event when an unpaid checkout's quote window lapses, and the buyer can refresh the quote on the checkout page, so rejecting would block a payment that can still complete. With `REJECT_ON_QUOTE_EXPIRED=true`, an unpaid session is rejected instead (`paymentSessionReject`; Shopify has no `EXPIRED` rejection code, so `PROCESSING_ERROR` is sent with the merchant message `EXPIRED: ...`).
   - Legacy `pay.kas_confirmed` resolves only strictly native KAS payments: never when `stablecoin_settlement` is present or `rail` is not KAS. On a stablecoin checkout it only marks the session pending; `payment.confirmed` / `settlement.completed` / `pay.stablecoin_settled` resolve it.
4. **Mismatch.** If the confirmed amount does not match, the session is **held** for merchant review: it is not resolved and later events do not resolve it either.
5. **Retries.** If Shopify is temporarily unavailable (network error, 429, 5xx) the bridge answers `502`, so KasGate redelivers the event later. Duplicate event ids are acknowledged without repeating the Shopify mutation.

## Security

- **KasGate webhooks:** `X-KasGate-Signature: t=<unix>,v1=<hex>[,v1=<hex>]`. The bridge recomputes `HMAC-SHA256(secret, "<t>.<raw body>")`, compares every `v1=` candidate in constant time (`crypto.timingSafeEqual`), and rejects timestamps more than 300 seconds away from now. It also checks `X-KasGate-Timestamp`, the event id/type headers, and that `X-KasGate-Network`, the body `network` and `livemode` all match the configured network. Invalid signatures get `401`; an unconfigured secret gets `503`.
- **Shopify compliance webhooks:** `X-Shopify-Hmac-Sha256` (base64 HMAC-SHA256 of the raw body with the app secret) is verified in constant time; failures get `401`. `shop/redact` deletes that shop's stored correlations.
- **Shopify payment start requests** are not signed by Shopify. The bridge validates every field and only serves configured shops; keep the endpoint behind HTTPS and, if you wish, restrict it at your reverse proxy.
- **Outbound calls** to KasGate and Shopify are HTTPS only, reject credentials in URLs, private/loopback/link-local addresses (including DNS results that resolve to them), never follow redirects, have timeouts and a response size cap. Errors are reduced to short codes and never include URLs, headers or keys.
- Request bodies are capped while streaming (`413` when exceeded) and every response carries `Cache-Control: no-store`.

## Test on Testnet first

1. Run the bridge with `KASGATE_NETWORK=testnet`, a Testnet merchant API key and Testnet webhook secret (Gateway `https://gw-testnet.kasgate.app`, checkout `https://testnet.kasgate.app`).
2. Install the app on a development store in test mode and choose KasGate Pay at checkout.
3. Pay on the hosted checkout with testnet-10 KAS.
4. Confirm the Shopify payment session becomes pending after detection and resolved after confirmation, and that the order is marked paid in the Shopify admin.

## Mainnet cutover

Set `KASGATE_NETWORK=mainnet`, replace the KasGate API key and webhook secret with Mainnet credentials, create the webhook on Mainnet, and place one small real order to confirm end-to-end completion.

## Storage

The default in-memory store loses correlations on restart; set `STORE_FILE` to persist them to a JSON file (single process). For multi-instance deployments, provide a shared implementation of the store interface (`getSession`, `getBySlug`, `putSession`, `listByShop`, `deleteShop`, `hasEvent`, `recordEvent`, `withLock`).

## Development

```bash
npm test
```

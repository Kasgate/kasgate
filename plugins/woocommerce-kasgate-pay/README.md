# KasGate Pay for WooCommerce

Accept **KAS, USDC, and USDT** payments in your WooCommerce store through the hosted KasGate Pay checkout with **direct wallet settlement**.

- Buyers are redirected to a hosted KasGate Pay checkout page with a locked price in your store currency, a `kaspa:` QR code and wallet links.
- Buyers pay from their own Kaspa wallet. Funds settle **directly to your own payout address**. The plugin never asks for, stores or transmits private keys or seed phrases, and KasGate never holds your funds.
- Signed **HMAC-SHA256** webhooks mark orders paid automatically once the payment is confirmed on chain.
- The official KasGate logo, bundled locally as `assets/kasgate-icon.png`, and the official Kaspa coin mark, bundled locally as `assets/kaspa-icon.png`, are shown beside **KasGate Pay** at checkout.
- Compatible with WooCommerce High Performance Order Storage (HPOS).

## Requirements

- WordPress 6.2+ and PHP 8.1+
- WooCommerce 8.2+
- A store currency supported by KasGate Pay: USD, EUR, GBP, CAD, AUD, JPY, CHF, NZD, SGD, HKD, SEK, NOK, DKK and RON
- A KasGate merchant account with a merchant API key (`kg_...`)
- HTTPS on your store (required for webhook delivery)

## Currencies

The plugin sends the WooCommerce store currency and order total to KasGate Pay as `fiat_currency` and `fiat_amount`. Amounts use the minor units of the currency: JPY uses whole numbers and the other supported currencies use two decimal places. KasGate Pay locks the quote for 900 seconds. The USD value of the order must be between 0.01 and 10,000.00.

If the store uses an unsupported currency, the plugin keeps its previous USD behaviour. It shows a notice in the settings and does not convert the order. Buyers see a note at checkout and can choose another payment method. Existing orders priced in USD can still be paid in USD.

USDC and USDT payouts remain pegged to USD. KasGate Pay converts a price in another currency to USD when it creates the quote.

## Installation

1. Download or build the plugin zip (`woocommerce-kasgate-pay.zip`, containing the `kasgate-pay-for-woocommerce` folder).
2. In WordPress go to **Plugins → Add New → Upload Plugin**, choose the zip and click **Install Now**, then **Activate**.
3. Open **WooCommerce → Settings → Payments → KasGate Pay** (or click **Settings** under the plugin on the Plugins screen).

## Configuration

| Setting | Description |
| --- | --- |
| Enable/Disable | Turn KasGate Pay on at checkout. |
| Title / Description | Text buyers see at checkout. |
| Network | **Testnet** (kaspa:testnet-10) or **Mainnet**. Webhooks signed for the other network are rejected. |
| Gateway URL | Leave empty for the network default: `https://gw-testnet.kasgate.app` (Testnet) or `https://gw.kasgate.app` (Mainnet). Only public `https://` URLs are accepted. |
| Hosted Checkout Base URL | Leave empty for the network default: `https://testnet.kasgate.app` (Testnet) or `https://kasgate.app` (Mainnet). HTTPS only. |
| Merchant API Key | Your KasGate merchant API key (`kg_...`). Used only to create a single use hosted checkout link for each order. |
| Webhook Signing Secret | The `whsec_...` secret of your KasGate webhook (see below). |
| Settlement Asset | **KAS** (Direct KAS, paid to your Kaspa address), **USDC** or **USDT** (settled to your stablecoin payout address on record with KasGate). Buyers always pay in KAS. |

### Webhook setup

1. In your KasGate merchant dashboard, create a webhook with this URL:

   `https://yourstore.com/?wc-api=kasgate_pay_webhook`

2. Subscribe it to these events: `payment.detected`, `payment.confirmed`, `settlement.completed`, `payment.expired`.
3. Copy the webhook signing secret (`whsec_...`, shown once) into **Webhook Signing Secret** and save.

If you rotate the webhook secret, KasGate signs deliveries with both the new and the previous secret during the overlap window; update the plugin setting to the new secret.

## Guided Store Setup (optional helper)

Guided Store Setup is an optional helper that sits alongside self serve setup. It never replaces self serve setup, and you can finish every step yourself with the instructions above.

Guided Store Setup is live on both Testnet 10 and Mainnet. You can still test on Testnet 10 first before connecting Mainnet if you prefer.

- You confirm ownership with a signed 15 minute one time plugin pairing code that you generate inside WP Admin, under WooCommerce, Settings, Payments, KasGate Pay. No admin REST keys are required.
- Setup stays on Testnet 10 until a verified Testnet payment check passes and you approve going live.
- Before every write, you review the exact change and give an explicit per step confirmation.
- After 2 consecutive failures, setup stops and hands off to a person for human setup help.
- The action log records every step, and one tap rollback can revert the staged changes.

## Test on Testnet first

1. Set **Network** to **Testnet** and use a Testnet merchant API key and Testnet webhook secret.
2. Place a test order and pay it on the hosted checkout with testnet-10 KAS.
3. Confirm the order moves from *Pending payment* to *Processing*/*Completed* and that the order notes show "payment detected" and "payment confirmed".
4. Check that the WooCommerce → Status → Logs entry for `kasgate-pay` has no rejected webhooks.

## Mainnet cutover

1. Set **Network** to **Mainnet**.
2. Replace the Merchant API Key and Webhook Signing Secret with your Mainnet credentials, and create the webhook on Mainnet with the same store URL.
3. Clear the Gateway URL and Hosted Checkout Base URL fields (or set the Mainnet defaults) and place one small real order to confirm end to end fulfilment.

## How it works

1. At checkout the plugin creates a **single use, fixed price payment link** for the order total through `POST /v1/pay/links` (authenticated with `Authorization: Bearer kg_...`). The link slug is `wc-<order number>-<random>`.
2. The buyer is redirected to the hosted checkout `<Hosted Checkout Base URL>/pay/<slug>`. When the buyer pays, KasGate opens an ordinary checkout session bound to that link; its `order_id` is `link-<slug>`, which lets the plugin find the WooCommerce order.
3. KasGate delivers signed webhooks to `/?wc-api=kasgate_pay_webhook`:
   - `payment.detected`: an order note is added.
   - `payment.confirmed` / `settlement.completed`: the plugin checks that the reported amount and currency exactly match the order total and currency, then calls `$order->payment_complete()`. For USD orders it uses `amount_usd`. For other currencies it uses the original `fiat_amount` and `fiat_currency`, reading the payment link if the webhook does not include them. A mismatch (or a payment for a cancelled order) puts the order **On hold** for review instead.
   - `payment.expired`: an order note is added. The order stays pending because the buyer can refresh the quote or retry payment.
4. Legacy `pay.*` events (`pay.kas_confirmed`, `pay.stablecoin_settled`, `pay.reconciled`, `pay.refund_created`, `pay.refund_completed`) are handled equivalently if your webhook is subscribed to them.

If a buyer retries payment for the same order and amount, the existing link is reused. If the order total changed, a new link is created and the old one is deactivated.

## Webhook security

Each delivery carries `X-KasGate-Signature: t=<unix seconds>,v1=<hex>`. The plugin recomputes `HMAC-SHA256(secret, "<t>.<raw body>")`, compares it in constant time (`hash_equals()`), and rejects deliveries whose timestamp is more than 300 seconds away from the current time. It also checks `X-KasGate-Timestamp`, `X-KasGate-Event-Type`, `X-KasGate-Event-Id` and the network (`X-KasGate-Network` plus `network`/`livemode` in the signed body), accepts only known event types, and ignores duplicate event ids.

## Development

```bash
php -l kasgate-pay-for-woocommerce.php
php -l includes/class-kasgate-api-client.php
php -l includes/class-kasgate-webhook-verifier.php
php -l includes/class-wc-gateway-kasgate-pay.php
php tests/test_webhook_verifier.php
```

The test suite runs standalone (no WordPress needed). When Python 3 is available it signs test deliveries with the KasGate Gateway's own signer functions.

## License

GPL-2.0-or-later.

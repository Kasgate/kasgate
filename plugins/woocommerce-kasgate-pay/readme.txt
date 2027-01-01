=== KasGate Pay for WooCommerce ===
Contributors: kasgate
Tags: woocommerce, kaspa, crypto, payments, checkout
Requires at least: 6.2
Tested up to: 7.2
Requires PHP: 8.1
Stable tag: 1.0.0
License: GPLv2 or later
License URI: https://www.gnu.org/licenses/gpl-2.0.html

Accept KAS, USDC, and USDT payments in WooCommerce with non-custodial direct wallet settlement and signed webhooks.

== Description ==

KasGate Pay for WooCommerce lets your store accept KAS, USDC, and USDT payments through the hosted KasGate Pay checkout with direct wallet settlement.

* Buyers are redirected to a hosted KasGate Pay checkout page showing a locked price in your store currency, a kaspa: QR code, and wallet payment links.
* Buyers pay directly from their own Kaspa wallet. Funds settle directly to your own payout address on record with KasGate.
* Non-custodial by design: KasGate never holds merchant funds, and this plugin never asks for, stores, or transmits private keys or seed phrases.
* Signed HMAC SHA256 webhooks verify every delivery and automatically mark orders paid once payment is confirmed on chain.
* Supports WooCommerce High Performance Order Storage (HPOS).
* Works with both the WooCommerce Checkout block and the classic shortcode checkout. In both cases buyers are redirected to the same hosted KasGate Pay checkout.
* Bundles all checkout badge styles, scripts, and logos locally with no remote assets or external scripts.

= Requirements =

* WordPress 6.2 or later and PHP 8.1 or later.
* WooCommerce 8.2 or later.
* Store currency set to one of: USD, EUR, GBP, CAD, AUD, JPY, CHF, NZD, SGD, HKD, SEK, NOK, DKK and RON.
* A KasGate merchant account with a merchant API key.
* HTTPS enabled on your store for webhook delivery.

== External services ==

This plugin connects to KasGate services to create hosted checkout payment links, redirect buyers to the hosted checkout page, and optionally assist with store configuration when initiated by a store administrator.

= KasGate Gateway API =

* Service URLs: `https://gw.kasgate.app` (Mainnet), `https://gw-testnet.kasgate.app` (Testnet), or a custom HTTPS Gateway URL configured in plugin settings.
* Purpose: Creates single-use hosted checkout payment links for WooCommerce orders, deactivates superseded payment links when an order total or settlement asset changes, and optionally reads the authenticated merchant profile.
* Data sent and when:
  * `POST /v1/pay/links` is sent when a buyer clicks Place Order with KasGate Pay selected at checkout. It sends your merchant API key in the Authorization Bearer header, a generated link slug that can be used once, the order number and store name as the link title and description, the fixed order total, the store currency, and your configured settlement asset (`KAS`, `USDC`, or `USDT`). No buyer personal details, private keys, or seed phrases are sent.
  * `DELETE /v1/pay/links/{link_id}` is sent when a new payment link replaces an earlier unused link for the same order. It sends your merchant API key and the previous link ID.
  * `GET /v1/pay/links/{link_id}` is sent when a signed payment webhook arrives for an order in a currency other than USD and the webhook does not include the original currency. It sends your merchant API key and the link ID to verify the original amount and currency.
  * `GET /v1/merchants/me` is available in the API client to read the authenticated merchant profile using your merchant API key.
* Incoming callbacks: KasGate Gateway sends signed HMAC SHA256 HTTP POST webhooks to your store at `/?wc-api=kasgate_pay_webhook` when payments are detected, confirmed, settled, or expired.
* Terms of Service: https://kasgate.app/legal/terms
* Privacy Policy: https://kasgate.app/legal/privacy

= KasGate Hosted Checkout =

* Service URLs: `https://kasgate.app` (Mainnet), `https://testnet.kasgate.app` (Testnet), or a custom HTTPS Hosted Checkout Base URL configured in plugin settings.
* Purpose: Displays the hosted payment page with the locked price in your store currency, Kaspa QR code, and wallet links so the buyer can pay from their own wallet.
* Data sent and when: After the payment link is created at checkout, the buyer is redirected to `{checkout_base_url}/pay/{slug}`, passing only the single-use payment link slug in the URL. For USDC or USDT settlement, the buyer enters their own Kaspa refund address directly on the hosted checkout page.
* Terms of Service: https://kasgate.app/legal/terms
* Privacy Policy: https://kasgate.app/legal/privacy

= Guided Store Setup (optional, administrator initiated) =

* Service URLs: `https://kasgate.app` (Mainnet) or `https://testnet.kasgate.app` (Testnet) merchant dashboard.
* Purpose: Allows a store administrator who chooses to use Guided Store Setup to pair the plugin with their KasGate dashboard without creating WordPress REST API keys.
* Data sent and when: This plugin never initiates outbound requests for Guided Store Setup. If an administrator explicitly clicks Generate 15 minute Pairing Code in WooCommerce settings and pastes that one time code into their KasGate dashboard, the dashboard sends signed HTTP POST requests to `/?wc-api=kasgate_pair` to read or update only the KasGate Pay gateway settings.
* Terms of Service: https://kasgate.app/legal/terms
* Privacy Policy: https://kasgate.app/legal/privacy

== Installation ==

1. Upload the plugin folder `kasgate-pay-for-woocommerce` to `/wp-content/plugins/`, or install the plugin directly through the WordPress Plugins screen.
2. Activate the plugin through the Plugins screen in WordPress.
3. Go to WooCommerce, Settings, Payments, KasGate Pay (or click Settings on the Plugins screen).
4. Choose Testnet or Mainnet, enter your Merchant API Key (`kg_...`), and choose your Settlement Asset (KAS, USDC, or USDT).
5. In your KasGate merchant dashboard, create a webhook pointing to `https://yourstore.com/?wc-api=kasgate_pay_webhook` subscribed to `payment.detected`, `payment.confirmed`, `settlement.completed`, and `payment.expired`.
6. Copy the webhook signing secret (`whsec_...`) into the Webhook Signing Secret field in WooCommerce settings and save.

== Frequently Asked Questions ==

= Does KasGate hold my funds or private keys? =

No. KasGate Pay is non-custodial. Buyers pay from their own Kaspa wallet and funds settle directly to your own payout address on record with KasGate. This plugin never asks for, stores, or transmits private keys or seed phrases.

= Which currencies are supported? =

KasGate Pay supports USD, EUR, GBP, CAD, AUD, JPY, CHF, NZD, SGD, HKD, SEK, NOK, DKK and RON. The plugin sends your WooCommerce store currency and the exact order total for your currency to KasGate Pay. JPY amounts are whole numbers. KasGate Pay creates the quote and locks it for 900 seconds. The value of each order must be between 0.01 and 10,000.00 USD.

If your store uses another currency, KasGate Pay keeps its previous USD behaviour. The plugin settings show a notice, and KasGate Pay is hidden from checkout unless an order is priced in USD. The plugin does not convert unsupported currencies itself.

USDC and USDT payouts remain pegged to USD. When an order is in another supported currency, KasGate Pay converts its price to USD at the quoted rate for the stablecoin payout.

= What happens if my store currency is not supported? =

KasGate Pay does not appear as a payment option for orders in that currency, and buyers are told to choose another payment method. Change your store currency under WooCommerce, Settings, General to one of the supported currencies to offer KasGate Pay.

= How do refunds work? =

Because KasGate is non-custodial and never holds merchant funds, automated refunds cannot be pulled from your wallet through WooCommerce. To refund a settled order, create a refund instruction in your KasGate merchant dashboard, send the refund directly from your own wallet, and update the WooCommerce order status manually.

= Can I test before accepting live payments? =

Yes. Select Testnet (kaspa:testnet-10) in the plugin settings and use a Testnet merchant API key and Testnet webhook signing secret. Webhooks signed for one network are rejected when the plugin is configured for the other network.

= Is this plugin compatible with WooCommerce HPOS? =

Yes. The plugin declares compatibility with WooCommerce High Performance Order Storage (custom order tables).

= Does this plugin work with the Checkout block? =

Yes. KasGate Pay appears as a payment method on both the Checkout block and the classic shortcode checkout, and both redirect the buyer to the same hosted KasGate Pay checkout.

== Changelog ==

= 1.0.0 =
* Added support for store currencies other than USD, including JPY with no decimal places.
* Avoid duplicate order completion and notes when several payment webhooks arrive for the same order.
* Added support for the WooCommerce Cart and Checkout blocks alongside the classic checkout.
* Initial release of KasGate Pay for WooCommerce.
* Added hosted KasGate Pay checkout for KAS, USDC, and USDT with direct wallet settlement.
* Added signed HMAC SHA256 webhook verification with cross-network replay protection and idempotent order completion.
* Added optional administrator initiated Guided Store Setup pairing.
* Added local contrast aware checkout badge assets and WooCommerce HPOS compatibility.

== Upgrade Notice ==

= 1.0.0 =
Initial release of KasGate Pay for WooCommerce.

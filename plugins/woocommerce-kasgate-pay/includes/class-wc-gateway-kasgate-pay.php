<?php
/**
 * WooCommerce payment gateway: KasGate Pay.
 *
 * @package KasGate_Pay_For_WooCommerce
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

if ( ! class_exists( 'WC_Payment_Gateway' ) || class_exists( 'KasGate_Pay_WC_Gateway' ) ) {
	return;
}

/**
 * Hosted KasGate Pay checkout for WooCommerce (KAS, USDC, and USDT).
 */
class KasGate_Pay_WC_Gateway extends WC_Payment_Gateway {

	public const META_SLUG       = '_kasgate_pay_slug';
	public const META_LINK_ID    = '_kasgate_pay_link_id';
	public const META_AMOUNT     = '_kasgate_pay_amount_usd';
	public const META_SESSION    = '_kasgate_pay_session_id';
	public const META_EVENTS     = '_kasgate_pay_event_ids';
	public const META_MISMATCH   = '_kasgate_pay_amount_mismatch';
	public const META_PAID       = '_kasgate_pay_paid_session';
	public const META_NETWORK    = '_kasgate_pay_network';
	public const META_CURRENCY   = '_kasgate_pay_currency';

	public const SUPPORTED_CURRENCIES = array( 'USD', 'EUR', 'GBP', 'CAD', 'AUD', 'JPY', 'CHF', 'NZD', 'SGD', 'HKD', 'SEK', 'NOK', 'DKK', 'RON' );

	/** @var bool Whether a local currency lookup failed and the webhook should be retried. */
	private $currency_retry = false;

	private const MAX_WEBHOOK_BYTES = 262144;
	private const MAX_STORED_EVENTS = 50;

	/** @var string */
	public $network = 'testnet';

	/** @var string Checkout icon URL (bundled KasGate logo mark). */
	public $icon = '';

	/** @var string Checkout icon URL (bundled official Kaspa coin mark). */
	public $kaspa_icon = '';

	/**
	 * Constructor.
	 */
	public function __construct() {
		$this->id                 = 'kasgate_pay';
		$this->method_title       = __( 'KasGate Pay', 'kasgate-pay-for-woocommerce' );
		$this->method_description = __( 'Accept KAS, USDC, and USDT payments through the hosted KasGate Pay checkout with direct wallet settlement. Buyers pay from their own wallet and funds settle directly to your own payout address. KasGate Pay never holds your funds or keys.', 'kasgate-pay-for-woocommerce' );
		$this->icon               = $this->checkout_icon_url();
		$this->kaspa_icon         = $this->checkout_icon_url( 'assets/kaspa-icon.png', true );
		$this->has_fields         = false;
		$this->supports           = array( 'products' );

		$this->init_form_fields();
		$this->init_settings();

		$this->title       = (string) $this->get_option( 'title', __( 'KasGate Pay', 'kasgate-pay-for-woocommerce' ) );
		$this->description = (string) $this->get_option( 'description', __( 'Pay with KAS, USDC, or USDT via the hosted KasGate Pay checkout.', 'kasgate-pay-for-woocommerce' ) );
		$this->network     = 'mainnet' === $this->get_option( 'network', 'testnet' ) ? 'mainnet' : 'testnet';

		add_action( 'woocommerce_update_options_payment_gateways_' . $this->id, array( $this, 'process_admin_options' ) );
		add_action( 'woocommerce_api_kasgate_pay_webhook', array( $this, 'handle_webhook' ) );
		add_action( 'admin_notices', array( $this, 'currency_admin_notice' ) );
		add_action( 'woocommerce_review_order_before_payment', array( $this, 'currency_checkout_notice' ) );
		if ( function_exists( 'add_filter' ) ) {
			add_filter( 'render_block_woocommerce/checkout-payment-block', array( $this, 'currency_checkout_block_notice' ), 10, 1 );
		}
	}

	/**
	 * URL of the bundled KasGate logo mark shown beside the payment method at checkout.
	 *
	 * Resolved against the main plugin file so the URL points at the plugin root, not includes/.
	 * Falls back to the relative asset path when WordPress helpers are unavailable (standalone tests).
	 * Filterable through 'kasgate_pay_wc_icon_url'.
	 */
	/**
	 * @param string $asset    Relative asset path inside the plugin.
	 * @param bool   $is_kaspa Whether this is the Kaspa coin mark.
	 */
	private function checkout_icon_url( string $asset = 'assets/kasgate-icon.png', bool $is_kaspa = false ): string {
		$plugin_file = defined( 'KASGATE_PAY_WC_FILE' ) ? KASGATE_PAY_WC_FILE : dirname( __DIR__ ) . '/kasgate-pay-for-woocommerce.php';
		$icon        = function_exists( 'plugins_url' ) ? (string) plugins_url( $asset, $plugin_file ) : $asset;
		if ( function_exists( 'apply_filters' ) ) {
			if ( $is_kaspa ) {
				$icon = (string) apply_filters( 'kasgate_pay_wc_kaspa_icon_url', $icon );
			} else {
				$icon = (string) apply_filters( 'kasgate_pay_wc_icon_url', $icon );
			}
		}
		return $icon;
	}

	/**
	 * Checkout icon markup: the bundled KasGate logo mark followed by the official Kaspa coin mark,
	 * each with a fixed maximum height so the logos stay small on any theme.
	 *
	 * @return string
	 */
	public function get_icon() {
		$style     = 'max-height:24px;width:auto;display:inline-block;vertical-align:middle;';
		$logos     = '';
		$kasgate_alt = function_exists( '__' ) ? __( 'KasGate Pay', 'kasgate-pay-for-woocommerce' ) : 'KasGate Pay';
		$kaspa_alt   = function_exists( '__' ) ? __( 'Kaspa', 'kasgate-pay-for-woocommerce' ) : 'Kaspa';
		foreach ( array( array( $this->icon, $kasgate_alt ), array( $this->kaspa_icon, $kaspa_alt ) ) as $logo ) {
			if ( empty( $logo[0] ) ) {
				continue;
			}
			$src    = function_exists( 'esc_url' ) ? esc_url( $logo[0] ) : htmlspecialchars( (string) $logo[0], ENT_QUOTES, 'UTF-8' );
			$alt    = function_exists( 'esc_attr' ) ? esc_attr( $logo[1] ) : htmlspecialchars( (string) $logo[1], ENT_QUOTES, 'UTF-8' );
			$logos .= ( '' === $logos ? '' : ' ' ) . '<img src="' . $src . '" alt="' . $alt . '" style="' . $style . '" />';
		}
		$icon_html = '';
		if ( '' !== $logos ) {
			// Dark pill by default so the logos stay crisp on light checkout backgrounds, even when JavaScript is off.
			// kasgate-checkout-badge.js switches data-kasgate-theme to "dark" on dark checkout backgrounds.
			$pill_style = 'display:inline-flex;align-items:center;gap:6px;padding:3px 9px;border-radius:999px;background:#0B0F14;color:#FFFFFF;border:1px solid rgba(255,255,255,0.14);line-height:1;vertical-align:middle;';
			$icon_html  = '<span class="kasgate-pay-badge" data-kasgate-pay-badge="1" data-kasgate-theme="light" style="' . $pill_style . '">' . $logos . '</span>';
		}
		if ( function_exists( 'apply_filters' ) ) {
			// phpcs:ignore WordPress.NamingConventions.PrefixAllGlobals.NonPrefixedHooknameFound -- Core WooCommerce gateway icon filter.
			return apply_filters( 'woocommerce_gateway_icon', $icon_html, $this->id );
		}
		return $icon_html;
	}

	/**
	 * Admin settings.
	 */
	public function init_form_fields(): void {
		$webhook_url = self::webhook_url();
		$this->form_fields = array(
			'enabled'          => array(
				'title'   => __( 'Enable/Disable', 'kasgate-pay-for-woocommerce' ),
				'type'    => 'checkbox',
				'label'   => __( 'Enable KasGate Pay', 'kasgate-pay-for-woocommerce' ),
				'default' => 'no',
			),
			'title'            => array(
				'title'       => __( 'Title', 'kasgate-pay-for-woocommerce' ),
				'type'        => 'text',
				'description' => __( 'Payment method title shown to buyers at checkout.', 'kasgate-pay-for-woocommerce' ),
				'default'     => __( 'KasGate Pay', 'kasgate-pay-for-woocommerce' ),
				'desc_tip'    => true,
			),
			'description'      => array(
				'title'       => __( 'Description', 'kasgate-pay-for-woocommerce' ),
				'type'        => 'textarea',
				'description' => __( 'Payment method description shown to buyers at checkout.', 'kasgate-pay-for-woocommerce' ),
				'default'     => __( 'Pay with KAS, USDC, or USDT via the hosted KasGate Pay checkout.', 'kasgate-pay-for-woocommerce' ),
				'desc_tip'    => true,
			),
			'network'          => array(
				'title'       => __( 'Network', 'kasgate-pay-for-woocommerce' ),
				'type'        => 'select',
				'description' => __( 'Test your store on Testnet first. Webhooks signed for the other network are rejected.', 'kasgate-pay-for-woocommerce' ),
				'default'     => 'testnet',
				'options'     => array(
					'testnet' => __( 'Testnet (kaspa:testnet-10)', 'kasgate-pay-for-woocommerce' ),
					'mainnet' => __( 'Mainnet', 'kasgate-pay-for-woocommerce' ),
				),
				'desc_tip'    => true,
			),
			'gateway_url'      => array(
				'title'       => __( 'Gateway URL', 'kasgate-pay-for-woocommerce' ),
				'type'        => 'text',
				'description' => __( 'KasGate Gateway API base URL. Leave empty for the default of the selected network (https://gw-testnet.kasgate.app on Testnet, https://gw.kasgate.app on Mainnet). HTTPS only.', 'kasgate-pay-for-woocommerce' ),
				'default'     => '',
				'placeholder' => 'https://gw-testnet.kasgate.app',
			),
			'checkout_url'     => array(
				'title'       => __( 'Hosted Checkout Base URL', 'kasgate-pay-for-woocommerce' ),
				'type'        => 'text',
				'description' => __( 'Hosted KasGate Pay checkout base URL. Leave empty for the default of the selected network (https://testnet.kasgate.app on Testnet, https://kasgate.app on Mainnet). HTTPS only.', 'kasgate-pay-for-woocommerce' ),
				'default'     => '',
				'placeholder' => 'https://testnet.kasgate.app',
			),
			'merchant_api_key' => array(
				'title'       => __( 'Merchant API Key', 'kasgate-pay-for-woocommerce' ),
				'type'        => 'password',
				'description' => __( 'Your KasGate merchant API key (starts with kg_). Used only to create hosted checkout links for your orders.', 'kasgate-pay-for-woocommerce' ),
				'default'     => '',
			),
			'webhook_secret'   => array(
				'title'       => __( 'Webhook Signing Secret', 'kasgate-pay-for-woocommerce' ),
				'type'        => 'password',
				/* translators: %s: webhook URL */
				'description' => sprintf( __( 'The signing secret (starts with whsec_) of the KasGate webhook whose URL is %s. Subscribe that webhook to payment.detected, payment.confirmed, settlement.completed and payment.expired.', 'kasgate-pay-for-woocommerce' ), '<code>' . esc_html( $webhook_url ) . '</code>' ),
				'default'     => '',
			),
			'settlement_asset' => array(
				'title'       => __( 'Settlement Asset', 'kasgate-pay-for-woocommerce' ),
				'type'        => 'select',
				'description' => __( 'What you receive: KAS (Direct KAS) goes straight to your Kaspa address. USDC / USDT settle to your stablecoin payout address on record with KasGate; buyers still pay in KAS and enter their own Kaspa refund address on the checkout page.', 'kasgate-pay-for-woocommerce' ),
				'default'     => 'KAS',
				'options'     => array(
					'KAS'  => __( 'KAS (Direct KAS)', 'kasgate-pay-for-woocommerce' ),
					'USDC' => __( 'USDC', 'kasgate-pay-for-woocommerce' ),
					'USDT' => __( 'USDT', 'kasgate-pay-for-woocommerce' ),
				),
			),
		);
	}

	/**
	 * Public webhook endpoint URL for this store.
	 */
	public static function webhook_url(): string {
		return home_url( '/?wc-api=kasgate_pay_webhook' );
	}

	/**
	 * Expected KasGate network string for the configured network.
	 */
	public function expected_network(): string {
		return 'mainnet' === $this->network ? KasGate_Pay_Webhook_Verifier::NETWORK_MAINNET : KasGate_Pay_Webhook_Verifier::NETWORK_TESTNET;
	}

	/**
	 * Configured gateway URL, normalised, or null if invalid.
	 */
	private function gateway_url(): ?string {
		$url = trim( (string) $this->get_option( 'gateway_url', '' ) );
		if ( '' === $url ) {
			$url = 'mainnet' === $this->network ? KasGate_Pay_Api_Client::DEFAULT_GATEWAY_MAINNET : KasGate_Pay_Api_Client::DEFAULT_GATEWAY_TESTNET;
		}
		return KasGate_Pay_Api_Client::normalize_https_base_url( $url );
	}

	/**
	 * Configured hosted checkout base URL, normalised, or null if invalid.
	 */
	private function checkout_base_url(): ?string {
		$url = trim( (string) $this->get_option( 'checkout_url', '' ) );
		if ( '' === $url ) {
			$url = 'mainnet' === $this->network ? KasGate_Pay_Api_Client::DEFAULT_CHECKOUT_MAINNET : KasGate_Pay_Api_Client::DEFAULT_CHECKOUT_TESTNET;
		}
		return KasGate_Pay_Api_Client::normalize_https_base_url( $url );
	}

	/**
	 * Settlement asset: KAS, USDC or USDT (empty string when the stored value is not supported).
	 */
	private function settlement_asset(): string {
		$asset = strtoupper( trim( (string) $this->get_option( 'settlement_asset', 'KAS' ) ) );
		return in_array( $asset, array( 'KAS', 'USDC', 'USDT' ), true ) ? $asset : '';
	}

	/**
	 * Validate URL settings on save.
	 *
	 * @param string $key   Field key.
	 * @param string $value Posted value.
	 */
	public function validate_gateway_url_field( $key, $value ): string {
		return $this->validate_url_setting( (string) $value, __( 'Gateway URL', 'kasgate-pay-for-woocommerce' ) );
	}

	/**
	 * Validate URL settings on save.
	 *
	 * @param string $key   Field key.
	 * @param string $value Posted value.
	 */
	public function validate_checkout_url_field( $key, $value ): string {
		return $this->validate_url_setting( (string) $value, __( 'Hosted Checkout Base URL', 'kasgate-pay-for-woocommerce' ) );
	}

	/**
	 * Shared URL validation.
	 */
	private function validate_url_setting( string $value, string $label ): string {
		$value = trim( sanitize_text_field( $value ) );
		if ( '' === $value ) {
			return '';
		}
		$normalized = KasGate_Pay_Api_Client::normalize_https_base_url( $value );
		if ( null === $normalized ) {
			WC_Admin_Settings::add_error( sprintf( /* translators: %s: field label */ esc_html__( '%s must be a public https:// URL.', 'kasgate-pay-for-woocommerce' ), esc_html( $label ) ) );
			return '';
		}
		return $normalized;
	}

	/**
	 * Keep secrets trimmed and free of whitespace/control characters.
	 *
	 * @param string $key   Field key.
	 * @param string $value Posted value.
	 */
	public function validate_merchant_api_key_field( $key, $value ): string {
		return $this->validate_secret_setting( (string) $value, 'merchant_api_key' );
	}

	/**
	 * Keep secrets trimmed and free of whitespace/control characters.
	 *
	 * @param string $key   Field key.
	 * @param string $value Posted value.
	 */
	public function validate_webhook_secret_field( $key, $value ): string {
		return $this->validate_secret_setting( (string) $value, 'webhook_secret' );
	}

	/**
	 * Shared secret validation. An empty posted password keeps the stored value.
	 */
	private function validate_secret_setting( string $value, string $option ): string {
		$value = trim( $value );
		if ( '' === $value ) {
			return (string) $this->get_option( $option, '' );
		}
		if ( 1 === preg_match( '/[\s\x00-\x1f\x7f]/', $value ) || strlen( $value ) > 256 ) {
			WC_Admin_Settings::add_error( esc_html__( 'KasGate keys and secrets must not contain spaces.', 'kasgate-pay-for-woocommerce' ) );
			return (string) $this->get_option( $option, '' );
		}
		return $value;
	}

	/**
	 * Show the gateway at checkout only when it can work.
	 */
	public function is_available(): bool {
		if ( ! parent::is_available() ) {
			return false;
		}
		if ( ! self::is_supported_currency( (string) get_woocommerce_currency() ) ) {
			return false;
		}
		if ( '' === $this->settlement_asset() ) {
			return false;
		}
		if ( '' === trim( (string) $this->get_option( 'merchant_api_key', '' ) ) || '' === trim( (string) $this->get_option( 'webhook_secret', '' ) ) ) {
			return false;
		}
		return null !== $this->gateway_url() && null !== $this->checkout_base_url();
	}

	/**
	 * Current store currency, or default USD price currency when the store currency is unsupported.
	 */
	public static function payment_currency(): string {
		$currency = function_exists( 'get_woocommerce_currency' ) ? strtoupper( (string) get_woocommerce_currency() ) : 'USD';
		return self::is_supported_currency( $currency ) ? $currency : 'USD';
	}

	/**
	 * Whether the gateway supports prices in this currency.
	 *
	 * @param string $currency Currency code.
	 */
	public static function is_supported_currency( string $currency ): bool {
		return in_array( $currency, self::SUPPORTED_CURRENCIES, true );
	}

	/**
	 * Admin message for an unsupported store currency, or an empty string.
	 */
	public static function unsupported_currency_message(): string {
		$currency = function_exists( 'get_woocommerce_currency' ) ? strtoupper( (string) get_woocommerce_currency() ) : 'USD';
		if ( self::is_supported_currency( $currency ) ) {
			return '';
		}
		return sprintf(
			/* translators: 1: store currency, 2: list of supported currencies */
			__( 'KasGate Pay does not support your store currency (%1$s). KasGate Pay keeps its default USD behaviour and will not convert prices. Only orders priced in USD can use KasGate Pay. To offer it for your store, change the WooCommerce currency to one of: %2$s.', 'kasgate-pay-for-woocommerce' ),
			$currency,
			implode( ', ', self::SUPPORTED_CURRENCIES )
		);
	}

	/**
	 * Show the unsupported currency notice in the gateway settings.
	 */
	public function currency_admin_notice(): void {
		if ( ! function_exists( 'current_user_can' ) || ! current_user_can( 'manage_woocommerce' ) ) {
			return;
		}
		// phpcs:disable WordPress.Security.NonceVerification.Recommended -- Read only navigation parameters.
		$page    = isset( $_GET['page'] ) && is_string( $_GET['page'] ) ? sanitize_key( wp_unslash( $_GET['page'] ) ) : '';
		$tab     = isset( $_GET['tab'] ) && is_string( $_GET['tab'] ) ? sanitize_key( wp_unslash( $_GET['tab'] ) ) : '';
		$section = isset( $_GET['section'] ) && is_string( $_GET['section'] ) ? sanitize_key( wp_unslash( $_GET['section'] ) ) : '';
		// phpcs:enable WordPress.Security.NonceVerification.Recommended
		if ( 'wc-settings' !== $page || ! in_array( $tab, array( 'checkout', 'general' ), true ) ) {
			return;
		}
		if ( 'checkout' === $tab && '' !== $section ) {
			return; // The gateway settings themselves display this notice.
		}
		$message = self::unsupported_currency_message();
		if ( '' !== $message ) {
			echo '<div class="notice notice-warning"><p>' . esc_html( $message ) . '</p></div>';
		}
	}

	/**
	 * Display gateway settings with a currency notice when needed.
	 */
	#[\ReturnTypeWillChange]
	public function admin_options() {
		$message = self::unsupported_currency_message();
		if ( '' !== $message ) {
			echo '<div class="notice notice-warning inline"><p>' . esc_html( $message ) . '</p></div>';
		}
		parent::admin_options();
	}

	/**
	 * Text of the note shown to buyers when the store currency is unsupported and the gateway is enabled.
	 */
	public function unsupported_currency_buyer_message(): string {
		$enabled = function_exists( 'get_option' ) ? get_option( 'woocommerce_kasgate_pay_settings', array() ) : array();
		$enabled = is_array( $enabled ) && isset( $enabled['enabled'] ) ? $enabled['enabled'] : $this->get_option( 'enabled', 'no' );
		if ( 'yes' !== $enabled || '' === self::unsupported_currency_message() ) {
			return '';
		}
		$currency = strtoupper( (string) get_woocommerce_currency() );
		return sprintf(
			/* translators: %s: store currency */
			__( 'KasGate Pay is not available for %s. Please choose another payment method.', 'kasgate-pay-for-woocommerce' ),
			$currency
		);
	}

	/**
	 * Show buyers a note on the classic checkout when KasGate Pay cannot use the store currency.
	 */
	public function currency_checkout_notice(): void {
		$message = $this->unsupported_currency_buyer_message();
		if ( '' !== $message ) {
			echo '<p class="kasgate-pay-currency-notice">' . esc_html( $message ) . '</p>';
		}
	}

	/**
	 * Show the same note on the Checkout block.
	 *
	 * @param string $content Rendered block.
	 */
	public function currency_checkout_block_notice( $content ) {
		$message = $this->unsupported_currency_buyer_message();
		if ( '' !== $message ) {
			return '<p class="kasgate-pay-currency-notice">' . esc_html( $message ) . '</p>' . $content;
		}
		return $content;
	}

	/**
	 * Extra checkout description for supported currencies other than USD.
	 */
	public function currency_description_note(): string {
		$currency = function_exists( 'get_woocommerce_currency' ) ? strtoupper( (string) get_woocommerce_currency() ) : 'USD';
		if ( 'USD' === $currency || ! self::is_supported_currency( $currency ) ) {
			return '';
		}
		$note = sprintf(
			/* translators: %s: store currency */
			__( 'Your order price stays in %s. KasGate Pay quotes the KAS amount and locks the rate for 900 seconds.', 'kasgate-pay-for-woocommerce' ),
			$currency
		);
		if ( in_array( $this->settlement_asset(), array( 'USDC', 'USDT' ), true ) ) {
			$note .= ' ' . sprintf(
				/* translators: %s: USDC or USDT */
				__( 'The store receives %s, which is pegged to USD.', 'kasgate-pay-for-woocommerce' ),
				$this->settlement_asset()
			);
		}
		return $note;
	}

	/**
	 * Gateway description shown to buyers.
	 */
	#[\ReturnTypeWillChange]
	public function get_description() {
		$description = (string) parent::get_description();
		$note        = $this->currency_description_note();
		if ( '' === $note ) {
			return $description;
		}
		return trim( $description . ' ' . ( function_exists( 'esc_html' ) ? esc_html( $note ) : $note ) );
	}

	/**
	 * Format a WooCommerce order total as a 2-decimal USD string, or null when it cannot be represented exactly.
	 */
	public static function format_usd_amount( $total ): ?string {
		if ( is_float( $total ) ) {
			$total = number_format( $total, 8, '.', '' );
		}
		$raw = trim( (string) $total );
		if ( 1 !== preg_match( '/^(0|[1-9][0-9]{0,15})(?:\.([0-9]+))?$/D', $raw, $m ) ) {
			return null;
		}
		$fraction = $m[2] ?? '';
		if ( '' !== trim( substr( $fraction, 2 ), '0' ) ) {
			return null; // More precision than cents.
		}
		$amount = $m[1] . '.' . str_pad( substr( $fraction, 0, 2 ), 2, '0' );
		if ( kasgate_pay_compare_decimal( $amount, '0.01' ) < 0 || kasgate_pay_compare_decimal( $amount, '10000.00' ) > 0 ) {
			return null;
		}
		return $amount;
	}

	/**
	 * Whether an order may start (or restart) a KasGate Pay checkout.
	 *
	 * @param string $status      Order status without the "wc-" prefix.
	 * @param bool   $mismatch    Whether a previous payment had an amount/currency mismatch.
	 * @param bool   $is_paid     Whether WooCommerce considers the order paid.
	 * @param bool   $paid_record Whether a KasGate payment was already recorded for the order.
	 */
	public static function order_allows_payment( string $status, bool $mismatch, bool $is_paid, bool $paid_record ): bool {
		if ( $mismatch || $is_paid || $paid_record ) {
			return false;
		}
		return ! in_array( $status, array( 'cancelled', 'refunded', 'on-hold', 'processing', 'completed', 'trash' ), true );
	}

	/**
	 * Whether the order's existing payment link can be reused for this attempt.
	 */
	public static function can_reuse_link( string $slug, string $stored_amount, string $amount, string $stored_asset, string $asset, string $stored_network, string $network ): bool {
		return '' !== $slug
			&& 1 === preg_match( '/^wc-[a-z0-9]{1,20}-[0-9a-f]{12}$/D', $slug )
			&& $stored_amount === $amount
			&& '' !== $asset
			&& $stored_asset === $asset
			&& '' !== $network
			&& $stored_network === $network;
	}

	/**
	 * Public, non-sensitive payment link description (never includes order keys or URLs).
	 */
	public static function link_description( string $order_number, string $store_name ): string {
		$clean = static function ( string $v ): string {
			return trim( preg_replace( '/[\x00-\x1f\x7f]/', ' ', $v ) ?? '' );
		};
		return sprintf( 'Order #%s at %s', $clean( $order_number ), $clean( $store_name ) );
	}

	/**
	 * Whether an event type means the merchant has been paid.
	 *
	 * On stablecoin checkout the legacy pay.kas_confirmed fires when the buyer's KAS is detected,
	 * while the stablecoin payout is still pending, so it only completes strictly native KAS payments.
	 *
	 * @param string               $type Event type.
	 * @param array<string, mixed> $data Event data.
	 */
	public static function event_completes_order( string $type, array $data ): bool {
		if ( in_array( $type, array( 'payment.confirmed', 'settlement.completed', 'pay.stablecoin_settled', 'pay.reconciled' ), true ) ) {
			return true;
		}
		if ( 'pay.kas_confirmed' !== $type ) {
			return false;
		}
		if ( isset( $data['stablecoin_settlement'] ) && null !== $data['stablecoin_settlement'] && array() !== $data['stablecoin_settlement'] ) {
			return false;
		}
		if ( ! isset( $data['rail'] ) || null === $data['rail'] || '' === $data['rail'] ) {
			return true;
		}
		return is_string( $data['rail'] ) && in_array( strtolower( trim( $data['rail'] ) ), array( 'kas', 'kas:kaspa', 'kaspa:kas' ), true );
	}

	/**
	 * HTTP status for a rejected webhook delivery.
	 */
	public static function webhook_rejection_status( string $reason ): int {
		if ( in_array( $reason, array( 'invalid_body_size', 'invalid_json', 'invalid_envelope' ), true ) ) {
			return 400;
		}
		return 401;
	}

	/**
	 * Start payment: create a single-use hosted payment link and redirect the buyer to it.
	 *
	 * @param int $order_id Order ID.
	 * @return array<string, string>
	 */
	public function process_payment( $order_id ): array {
		$failure = array( 'result' => 'failure' );
		$order   = wc_get_order( $order_id );
		if ( ! $order instanceof WC_Order ) {
			wc_add_notice( esc_html__( 'Order not found.', 'kasgate-pay-for-woocommerce' ), 'error' );
			return $failure;
		}
		$store_currency = function_exists( 'get_woocommerce_currency' ) ? strtoupper( (string) get_woocommerce_currency() ) : 'USD';
		$order_currency = (string) $order->get_currency();
		$payment_currency = 'USD';
		if ( self::is_supported_currency( $store_currency ) && $store_currency === $order_currency ) {
			$payment_currency = $store_currency;
		} elseif ( 'USD' !== $order_currency ) {
			wc_add_notice(
				esc_html(
					sprintf(
						/* translators: %s: order currency */
						__( 'KasGate Pay is not available for this order in %s. Please choose another payment method.', 'kasgate-pay-for-woocommerce' ),
						$order_currency
					)
				),
				'error'
			);
			return $failure;
		}
		if ( ! self::order_allows_payment(
			$order->get_status(),
			'yes' === $order->get_meta( self::META_MISMATCH, true ),
			$order->is_paid(),
			'' !== (string) $order->get_meta( self::META_PAID, true )
		) ) {
			// Never reset a cancelled, refunded, paid, or mismatch-held order back to pending.
			wc_add_notice( esc_html__( 'This order cannot be paid with KasGate Pay. Please contact the store.', 'kasgate-pay-for-woocommerce' ), 'error' );
			return $failure;
		}
		if ( '' === $this->settlement_asset() ) {
			wc_add_notice( esc_html__( 'KasGate Pay is not available right now. Please choose another payment method.', 'kasgate-pay-for-woocommerce' ), 'error' );
			return $failure;
		}
		$amount = kasgate_pay_format_fiat_amount( $order->get_total(), $payment_currency );
		if ( null === $amount ) {
			if ( 'USD' === $payment_currency ) {
				wc_add_notice( esc_html__( 'This order total cannot be paid with KasGate Pay (supported range: 0.01 to 10,000.00 USD).', 'kasgate-pay-for-woocommerce' ), 'error' );
			} else {
				wc_add_notice(
					esc_html(
						sprintf(
							/* translators: %s: order currency */
							__( 'This order total cannot be paid with KasGate Pay. The order must have a positive amount in %s without extra decimal places. Please choose another payment method.', 'kasgate-pay-for-woocommerce' ),
							$payment_currency
						)
					),
					'error'
				);
			}
			return $failure;
		}
		$gateway_url  = $this->gateway_url();
		$checkout_url = $this->checkout_base_url();
		if ( null === $gateway_url || null === $checkout_url ) {
			wc_add_notice( esc_html__( 'KasGate Pay is not configured correctly. Please contact the store.', 'kasgate-pay-for-woocommerce' ), 'error' );
			return $failure;
		}

		// Reuse the order's existing link when the buyer retries payment for the same amount.
		$existing_slug   = (string) $order->get_meta( self::META_SLUG, true );
		$existing_amount = (string) $order->get_meta( self::META_AMOUNT, true );
		$existing_asset  = (string) $order->get_meta( '_kasgate_pay_settlement_asset', true );
		$existing_net    = (string) $order->get_meta( self::META_NETWORK, true );
		$existing_currency = (string) $order->get_meta( self::META_CURRENCY, true );
		if ( '' === $existing_currency ) {
			$existing_currency = 'USD'; // Links created before local currency support.
		}
		if ( $existing_currency === $payment_currency && self::can_reuse_link( $existing_slug, $existing_amount, $amount, $existing_asset, $this->settlement_asset(), $existing_net, $this->expected_network() ) && ! $order->is_paid() ) {
			return array(
				'result'   => 'success',
				'redirect' => $checkout_url . '/pay/' . rawurlencode( $existing_slug ),
			);
		}

		try {
			$client = new KasGate_Pay_Api_Client( $gateway_url, (string) $this->get_option( 'merchant_api_key', '' ) );
		} catch ( InvalidArgumentException $e ) {
			wc_add_notice( esc_html__( 'KasGate Pay is not configured correctly. Please contact the store.', 'kasgate-pay-for-woocommerce' ), 'error' );
			return $failure;
		}

		$order_number = preg_replace( '/[^0-9a-z]/', '', strtolower( (string) $order->get_order_number() ) ) ?? '';
		$order_number = substr( '' === $order_number ? (string) $order->get_id() : $order_number, 0, 20 );
		$slug         = 'wc-' . $order_number . '-' . bin2hex( random_bytes( 6 ) );
		$store_name   = wp_specialchars_decode( (string) get_bloginfo( 'name' ), ENT_QUOTES );

		$arguments = array(
			$slug,
			sprintf( 'Order %s at %s', (string) $order->get_order_number(), $store_name ),
			self::link_description( (string) $order->get_order_number(), $store_name ),
			$amount,
			$this->settlement_asset(),
		);
		if ( 'USD' !== $payment_currency ) {
			$arguments[] = $payment_currency;
		}
		$result = $client->create_payment_link( ...$arguments );

		if ( ! $result['ok'] || ! is_array( $result['data'] ) ) {
			$this->log( 'payment link creation failed: HTTP ' . $result['status'] . ' ' . $result['error'] );
			wc_add_notice( esc_html__( 'KasGate Pay could not start the checkout. Please try again or choose another payment method.', 'kasgate-pay-for-woocommerce' ), 'error' );
			return $failure;
		}

		$data          = $result['data'];
		$returned_slug = isset( $data['slug'] ) && is_string( $data['slug'] ) ? $data['slug'] : '';
		$link_id       = isset( $data['id'] ) && is_string( $data['id'] ) ? $data['id'] : '';
		if ( $returned_slug !== $slug || 1 !== preg_match( '/^[0-9a-fA-F-]{36}$/D', $link_id ) ) {
			$this->log( 'payment link response did not match the request' );
			wc_add_notice( esc_html__( 'KasGate Pay could not start the checkout. Please try again or choose another payment method.', 'kasgate-pay-for-woocommerce' ), 'error' );
			return $failure;
		}

		if ( 'USD' !== $payment_currency ) {
			$link_amount = isset( $data['fiat_amount'] ) && is_string( $data['fiat_amount'] ) ? kasgate_pay_format_fiat_amount( $data['fiat_amount'], $payment_currency ) : null;
			$link_currency = isset( $data['fiat_currency'] ) ? $data['fiat_currency'] : null;
			if ( $link_currency !== $payment_currency || null === $link_amount || 0 !== kasgate_pay_compare_decimal( $link_amount, $amount )
				|| ( isset( $data['settlement_asset'] ) && $data['settlement_asset'] !== $this->settlement_asset() ) ) {
				$this->log( 'payment link response did not match the requested currency, amount or settlement asset' );
				$client->deactivate_payment_link( $link_id );
				wc_add_notice( esc_html__( 'KasGate Pay could not start the checkout. Please try again or choose another payment method.', 'kasgate-pay-for-woocommerce' ), 'error' );
				return $failure;
			}
		}

		$previous_link = (string) $order->get_meta( self::META_LINK_ID, true );
		$order->update_meta_data( self::META_SLUG, $slug );
		$order->update_meta_data( self::META_LINK_ID, $link_id );
		$order->update_meta_data( self::META_AMOUNT, $amount );
		$order->update_meta_data( self::META_CURRENCY, $payment_currency );
		$order->update_meta_data( self::META_NETWORK, $this->expected_network() );
		$order->update_meta_data( '_kasgate_pay_settlement_asset', $this->settlement_asset() );
		$order->set_payment_method( $this->id );
		$order->set_payment_method_title( $this->title );
		$order->update_status( 'pending', __( 'Awaiting KasGate Pay payment.', 'kasgate-pay-for-woocommerce' ) );
		$order->save();

		if ( '' !== $previous_link && $previous_link !== $link_id ) {
			$client->deactivate_payment_link( $previous_link );
		}

		return array(
			'result'   => 'success',
			'redirect' => $checkout_url . '/pay/' . rawurlencode( $slug ),
		);
	}

	/**
	 * Webhook receiver: /?wc-api=kasgate_pay_webhook
	 */
	public function handle_webhook(): void {
		nocache_headers();
		$method = isset( $_SERVER['REQUEST_METHOD'] ) ? strtoupper( sanitize_text_field( wp_unslash( $_SERVER['REQUEST_METHOD'] ) ) ) : '';
		if ( 'POST' !== $method ) {
			$this->respond( 405, 'method_not_allowed' );
		}

		$secret = trim( (string) $this->get_option( 'webhook_secret', '' ) );
		if ( '' === $secret ) {
			$this->respond( 503, 'webhook_not_configured' );
		}

		$length = isset( $_SERVER['CONTENT_LENGTH'] ) ? (int) $_SERVER['CONTENT_LENGTH'] : 0;
		if ( $length > self::MAX_WEBHOOK_BYTES ) {
			$this->respond( 413, 'payload_too_large' );
		}
		$body = file_get_contents( 'php://input', false, null, 0, self::MAX_WEBHOOK_BYTES + 1 ); // phpcs:ignore WordPress.WP.AlternativeFunctions.file_get_contents_file_get_contents
		if ( ! is_string( $body ) || '' === $body ) {
			$this->respond( 400, 'empty_body' );
		}
		if ( strlen( $body ) > self::MAX_WEBHOOK_BYTES ) {
			$this->respond( 413, 'payload_too_large' );
		}

		$headers = array();
		foreach ( array( 'HTTP_X_KASGATE_SIGNATURE', 'HTTP_X_KASGATE_TIMESTAMP', 'HTTP_X_KASGATE_EVENT_ID', 'HTTP_X_KASGATE_EVENT_TYPE', 'HTTP_X_KASGATE_DELIVERY_ID', 'HTTP_X_KASGATE_NETWORK' ) as $key ) {
			if ( isset( $_SERVER[ $key ] ) && is_string( $_SERVER[ $key ] ) ) {
				$headers[ $key ] = substr( trim( wp_unslash( $_SERVER[ $key ] ) ), 0, 1024 ); // phpcs:ignore WordPress.Security.ValidatedSanitizedInput.InputNotSanitized
			}
		}

		$verified = KasGate_Pay_Webhook_Verifier::verify( $secret, $headers, $body, $this->expected_network() );
		if ( ! $verified['ok'] || ! is_array( $verified['event'] ) ) {
			$this->log( 'webhook rejected: ' . $verified['reason'] );
			$status = self::webhook_rejection_status( (string) $verified['reason'] );
			$this->respond( $status, 401 === $status ? 'unauthorized' : 'invalid_request' );
		}

		$event = $verified['event'];
		$type  = (string) $event['type'];
		if ( 'webhook.test' === $type ) {
			$this->respond( 200, 'ok' );
		}

		$this->currency_retry = false;
		$this->apply_event( (string) $event['id'], $type, $event['data'] );
		if ( $this->currency_retry ) {
			$this->respond( 503, 'currency_verification_unavailable' );
		}
		$this->respond( 200, 'ok' );
	}

	/**
	 * Send a JSON response and stop.
	 */
	private function respond( int $status, string $code ): void {
		status_header( $status );
		header( 'Content-Type: application/json; charset=utf-8' );
		echo wp_json_encode( array( 'status' => $code ) ); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped
		exit;
	}

	/**
	 * Map a verified event to the matching order.
	 *
	 * @param string               $event_id Event id (evt_...).
	 * @param string               $type     Event type.
	 * @param array<string, mixed> $data     Event data.
	 */
	private function apply_event( string $event_id, string $type, array $data ): void {
		$order = $this->find_order_for_event( $data );
		if ( ! $order instanceof WC_Order || $this->id !== $order->get_payment_method() ) {
			return; // Not a WooCommerce KasGate Pay order (e.g. a dashboard payment link).
		}

		global $wpdb;
		if ( ! is_object( $wpdb ) || ! method_exists( $wpdb, 'prepare' ) || ! method_exists( $wpdb, 'query' ) || ! method_exists( $order, 'get_id' ) || $order->get_id() <= 0 ) {
			$this->apply_event_to_order( $order, $event_id, $type, $data );
			return;
		}

		$order_id = (int) $order->get_id();
		$lock     = 'kasgate_pay_webhook_lock_' . $order_id;
		$token    = time() . ':' . bin2hex( random_bytes( 8 ) );
		if ( ! $this->acquire_order_lock( $lock, $token ) ) {
			$this->log( 'webhook delayed: another event is processing order #' . $order_id );
			$this->respond( 503, 'order_busy' );
			return;
		}

		try {
			$fresh = $this->reload_order( $order );
			if ( $fresh instanceof WC_Order ) {
				if ( $this->id === $fresh->get_payment_method() ) {
					$this->apply_event_to_order( $fresh, $event_id, $type, $data );
				}
			} else {
				$this->apply_event_to_order( $order, $event_id, $type, $data );
			}
		} finally {
			// phpcs:ignore WordPress.DB.DirectDatabaseQuery.DirectQuery, WordPress.DB.DirectDatabaseQuery.NoCaching -- Release only the lock owned by this request.
			$wpdb->delete(
				$wpdb->options,
				array(
					'option_name'  => $lock,
					'option_value' => $token,
				),
				array( '%s', '%s' )
			);
		}
	}

	/**
	 * Serialize webhook processing for one order.
	 *
	 * @param string $lock  Lock option name.
	 * @param string $token Unique lock value: timestamp and random suffix.
	 */
	private function acquire_order_lock( string $lock, string $token ): bool {
		global $wpdb;

		$suppressed = $wpdb->suppress_errors( true );
		try {
			for ( $attempt = 0; $attempt < 50; $attempt++ ) {
				// phpcs:ignore WordPress.DB.DirectDatabaseQuery.DirectQuery, WordPress.DB.DirectDatabaseQuery.NoCaching, WordPress.DB.PreparedSQL.InterpolatedNotPrepared -- Atomic insert; the options table name comes from WordPress.
				$created = $wpdb->query( $wpdb->prepare( "INSERT IGNORE INTO {$wpdb->options} (option_name, option_value, autoload) VALUES (%s, %s, 'no')", $lock, $token ) );
				if ( 1 === (int) $created ) {
					return true;
				}

				// phpcs:ignore WordPress.DB.DirectDatabaseQuery.DirectQuery, WordPress.DB.DirectDatabaseQuery.NoCaching, WordPress.DB.PreparedSQL.InterpolatedNotPrepared -- Read the current lock owner directly; the options table name comes from WordPress.
				$current = $wpdb->get_var( $wpdb->prepare( "SELECT option_value FROM {$wpdb->options} WHERE option_name = %s", $lock ) );
				if ( null === $current ) {
					usleep( 100000 );
					continue;
				}
				$started = (int) explode( ':', (string) $current )[0];
				if ( $started < time() - 120 ) {
					// phpcs:ignore WordPress.DB.DirectDatabaseQuery.DirectQuery, WordPress.DB.DirectDatabaseQuery.NoCaching -- Remove only the stale lock that was read.
					$wpdb->delete(
						$wpdb->options,
						array(
							'option_name'  => $lock,
							'option_value' => (string) $current,
						),
						array( '%s', '%s' )
					);
					continue;
				}
				usleep( 100000 );
			}
		} finally {
			$wpdb->suppress_errors( $suppressed );
		}
		return false;
	}

	/**
	 * Reload an order from the database after acquiring its webhook lock.
	 *
	 * @param WC_Order $order Previously loaded order.
	 */
	private function reload_order( WC_Order $order ): ?WC_Order {
		$order_id = (int) $order->get_id();
		$store    = $order->get_data_store();
		if ( is_object( $store ) && is_callable( array( $store, 'clear_cached_data' ) ) ) {
			$store->clear_cached_data( array( $order_id ) );
		}
		if ( function_exists( 'wp_cache_delete' ) ) {
			wp_cache_delete( $order_id, 'post_meta' );
			wp_cache_delete( $order_id, 'posts' );
		}
		try {
			$class = get_class( $order );
			$fresh = new $class( $order_id );
			$fresh->read_meta_data( true );
			return $fresh;
		} catch ( \Exception $e ) {
			$this->log( 'Could not reload order #' . $order_id . ' for webhook.' );
			return null;
		}
	}

	/**
	 * Map a verified event to a loaded order.
	 *
	 * @param WC_Order             $order    Order.
	 * @param string               $event_id Event id (evt_...).
	 * @param string               $type     Event type.
	 * @param array<string, mixed> $data     Event data.
	 */
	private function apply_event_to_order( WC_Order $order, string $event_id, string $type, array $data ): void {
		$seen = $order->get_meta( self::META_EVENTS, true );
		$seen = is_array( $seen ) ? $seen : array();
		if ( in_array( $event_id, $seen, true ) ) {
			return; // Duplicate delivery.
		}

		$session_id = isset( $data['session_id'] ) && is_string( $data['session_id'] ) && 1 === preg_match( '/^pay_[0-9a-f]{32}$/D', $data['session_id'] ) ? $data['session_id'] : '';
		$known      = (string) $order->get_meta( self::META_SESSION, true );
		if ( '' !== $session_id ) {
			if ( '' === $known ) {
				$order->update_meta_data( self::META_SESSION, $session_id );
				$known = $session_id;
			} elseif ( $known !== $session_id && ! in_array( $type, array( 'payment.confirmed', 'pay.kas_confirmed', 'settlement.completed', 'pay.reconciled' ), true ) ) {
				// A different checkout session on the same single-use link: ignore non-final events.
				return;
			}
		}

		$demo = ! empty( $data['demo'] );
		$tx   = $this->transaction_reference( $data );

		switch ( $type ) {
			case 'payment.detected':
				if ( ! $order->is_paid() ) {
					$order->add_order_note( __( 'KasGate Pay: payment detected on Kaspa, waiting for confirmation.', 'kasgate-pay-for-woocommerce' ) );
				}
				break;

			case 'payment.confirmed':
			case 'settlement.completed':
			case 'pay.stablecoin_settled':
			case 'pay.reconciled':
				$this->complete_order( $order, $data, $tx, $demo, $type );
				break;

			case 'pay.kas_confirmed':
				if ( self::event_completes_order( $type, $data ) ) {
					$this->complete_order( $order, $data, $tx, $demo, $type );
				} elseif ( ! $order->is_paid() ) {
					$order->add_order_note( __( 'KasGate Pay: payment detected on Kaspa, waiting for the stablecoin settlement to complete.', 'kasgate-pay-for-woocommerce' ) );
				}
				break;

			case 'payment.expired':
				if ( $order->has_status( array( 'pending', 'failed' ) ) && ! $order->is_paid() ) {
					$order->add_order_note( __( 'KasGate Pay: the checkout quote expired before payment. The buyer can refresh the quote on the checkout page or retry payment from the store.', 'kasgate-pay-for-woocommerce' ) );
				}
				break;

			case 'pay.refund_created':
			case 'pay.refund_completed':
				$order->add_order_note( 'pay.refund_completed' === $type
					? __( 'KasGate Pay: a refund for this payment was completed.', 'kasgate-pay-for-woocommerce' )
					: __( 'KasGate Pay: a refund for this payment was created.', 'kasgate-pay-for-woocommerce' ) );
				break;
		}

		if ( $this->currency_retry ) {
			return; // Do not record the event, so a redelivery can verify it.
		}
		$seen[] = $event_id;
		$order->update_meta_data( self::META_EVENTS, array_slice( $seen, -self::MAX_STORED_EVENTS ) );
		$order->save();
	}

	/**
	 * Mark an order paid after reconciling amount and currency.
	 *
	 * @param WC_Order             $order Order.
	 * @param array<string, mixed> $data  Event data.
	 * @param string               $tx    Transaction reference.
	 * @param bool                 $demo  Sandbox / simulated payment.
	 * @param string               $type  Event type.
	 */
	private function complete_order( WC_Order $order, array $data, string $tx, bool $demo, string $type ): void {
		$recorded     = (string) $order->get_transaction_id();
		$same_payment = false;
		if ( '' !== $recorded ) {
			$references = array( $tx );
			foreach ( array( 'kas_tx_id', 'settlement_tx_hash', 'session_id' ) as $key ) {
				if ( isset( $data[ $key ] ) && is_string( $data[ $key ] ) ) {
					$references[] = $data[ $key ];
				}
			}
			$same_payment = in_array( $recorded, $references, true );
		}
		if ( $order->is_paid() || $same_payment || $order->has_status( array( 'processing', 'completed' ) ) ) {
			if ( '' === (string) $order->get_meta( '_kasgate_pay_duplicate_logged', true ) ) {
				$order->update_meta_data( '_kasgate_pay_duplicate_logged', 'yes' );
				if ( function_exists( 'wc_get_logger' ) ) {
					wc_get_logger()->debug( 'Skipped ' . $type . ': order already paid.', array( 'source' => 'kasgate-pay' ) );
				}
			}
			return; // Already completed by an earlier event.
		}
		if ( $order->has_status( 'refunded' ) || '' !== (string) $order->get_meta( self::META_PAID, true ) ) {
			return; // Refunded, or a KasGate payment was already recorded (is_paid() is false for refunded orders).
		}
		if ( 'yes' === $order->get_meta( self::META_MISMATCH, true ) ) {
			$order->add_order_note( __( 'KasGate Pay: confirmation ignored because an earlier payment for this order did not match. Please review the order manually.', 'kasgate-pay-for-woocommerce' ) );
			return;
		}
		if ( $demo && 'mainnet' === $this->network ) {
			$order->add_order_note( __( 'KasGate Pay: ignored a simulated (demo) payment on Mainnet.', 'kasgate-pay-for-woocommerce' ) );
			return;
		}
		if ( isset( $data['status'] ) && is_string( $data['status'] ) && in_array( $data['status'], array( 'failed', 'refunded', 'expired' ), true ) ) {
			$order->add_order_note( __( 'KasGate Pay: confirmation ignored because the payment status is not settled.', 'kasgate-pay-for-woocommerce' ) );
			return;
		}

		$price_currency = (string) $order->get_meta( self::META_CURRENCY, true );
		if ( '' === $price_currency ) {
			$price_currency = 'USD'; // Orders created before local currency support.
		}
		$reported_currency = 'USD';

		if ( 'USD' === $price_currency ) {
			$expected = (string) $order->get_meta( self::META_AMOUNT, true );
			if ( '' === $expected ) {
				$expected = (string) self::format_usd_amount( $order->get_total() );
			}
			$current  = self::format_usd_amount( $order->get_total() );
			$reported = isset( $data['amount_usd'] ) && is_scalar( $data['amount_usd'] ) ? trim( (string) $data['amount_usd'] ) : '';
			$reported = 1 === preg_match( '/^(0|[1-9][0-9]{0,15})(\.[0-9]{1,2})?$/D', $reported ) ? self::format_usd_amount( $reported ) : null;
	
			$mismatch = 'USD' !== $order->get_currency()
				|| null === $reported
				|| '' === $expected
				|| null === $current
				|| 0 !== kasgate_pay_compare_decimal( $reported, $expected )
				|| 0 !== kasgate_pay_compare_decimal( $reported, $current );
		} else {
			$expected = (string) $order->get_meta( self::META_AMOUNT, true );
			$current  = kasgate_pay_format_fiat_amount( $order->get_total(), $price_currency );
			$reported = null;
			$price    = null;

			if ( array_key_exists( 'fiat_currency', $data ) || array_key_exists( 'fiat_amount', $data ) ) {
				$price = $data;
			} else {
				$link_id     = (string) $order->get_meta( self::META_LINK_ID, true );
				$gateway_url = $this->gateway_url();
				$network_ok  = (string) $order->get_meta( self::META_NETWORK, true ) === $this->expected_network();
				try {
					if ( null === $gateway_url || ! $network_ok ) {
						throw new \RuntimeException( 'Gateway configuration does not match the order.' );
					}
					$client = new KasGate_Pay_Api_Client( $gateway_url, (string) $this->get_option( 'merchant_api_key', '' ) );
					$lookup = $client->get_payment_link( $link_id );
				} catch ( \RuntimeException $e ) {
					$lookup = array( 'ok' => false, 'status' => 0, 'data' => null, 'error' => 'configuration' );
				} catch ( \InvalidArgumentException $e ) {
					$lookup = array( 'ok' => false, 'status' => 0, 'data' => null, 'error' => 'configuration' );
				}
				if ( ! $lookup['ok'] || ! is_array( $lookup['data'] ) ) {
					$this->log( 'Could not verify local currency payment link: HTTP ' . $lookup['status'] . ' ' . $lookup['error'] );
					$this->currency_retry = true;
					return;
				}
				$link = $lookup['data'];
				$slug = (string) $order->get_meta( self::META_SLUG, true );
				$asset = (string) $order->get_meta( '_kasgate_pay_settlement_asset', true );
				if (
					( isset( $link['id'] ) ? $link['id'] : null ) === $link_id
					&& '' !== $slug
					&& ( isset( $link['slug'] ) ? $link['slug'] : null ) === $slug
					&& ( isset( $data['order_id'] ) ? $data['order_id'] : null ) === 'link-' . $slug
					&& ( isset( $link['amount_mode'] ) ? $link['amount_mode'] : null ) === 'fixed'
					&& ( isset( $link['settlement_asset'] ) ? $link['settlement_asset'] : null ) === $asset
				) {
					$price = $link;
				}
			}

			$reported_currency = is_array( $price ) && isset( $price['fiat_currency'] ) && is_string( $price['fiat_currency'] ) ? $price['fiat_currency'] : '?';
			if ( is_array( $price ) && $reported_currency === $price_currency && isset( $price['fiat_amount'] ) && is_string( $price['fiat_amount'] ) ) {
				$reported = kasgate_pay_format_fiat_amount( $price['fiat_amount'], $price_currency );
			}
			$usd = isset( $data['amount_usd'] ) && is_scalar( $data['amount_usd'] ) ? self::format_usd_amount( trim( (string) $data['amount_usd'] ) ) : null;
			$settlement_asset = (string) $order->get_meta( '_kasgate_pay_settlement_asset', true );
			$bad_settlement = isset( $data['settlement_currency'] )
				&& in_array( $settlement_asset, array( 'USDC', 'USDT' ), true )
				&& 'USD' !== $data['settlement_currency'];

			$mismatch = ! self::is_supported_currency( $price_currency )
				|| $price_currency !== $order->get_currency()
				|| null === $reported
				|| null === $usd
				|| '' === $expected
				|| null === $current
				|| $bad_settlement
				|| 0 !== kasgate_pay_compare_decimal( $reported, $expected )
				|| 0 !== kasgate_pay_compare_decimal( $reported, $current );
		}

		if ( $mismatch ) {
			$order->update_meta_data( self::META_MISMATCH, 'yes' );
			$order->update_status(
				'on-hold',
				sprintf(
					/* translators: 1: amount reported by KasGate, 2: order total */
					__( 'KasGate Pay: payment received but the amount or currency does not match this order (KasGate reported %1$s %4$s, order total %2$s %3$s). Please review before fulfilling.', 'kasgate-pay-for-woocommerce' ),
					null === $reported ? '?' : $reported,
					wc_format_decimal( $order->get_total(), 'JPY' === $order->get_currency() ? 0 : 2 ),
					$order->get_currency(),
					$reported_currency
				)
			);
			return;
		}

		if ( $order->has_status( 'cancelled' ) ) {
			$order->update_status( 'on-hold', __( 'KasGate Pay: payment received for a cancelled order. Please review.', 'kasgate-pay-for-woocommerce' ) );
			return;
		}

		$order->update_meta_data( self::META_PAID, '' !== $tx ? $tx : 'paid' );
		$order->payment_complete( $tx );
		$order->add_order_note(
			sprintf(
				/* translators: 1: event type, 2: amount */
				__( 'KasGate Pay: payment confirmed (%1$s) for %2$s %3$s.', 'kasgate-pay-for-woocommerce' ),
				$type,
				$reported,
				$price_currency
			)
		);
	}

	/**
	 * Transaction reference for the order (Kaspa tx id, else settlement hash, else session id).
	 *
	 * @param array<string, mixed> $data Event data.
	 */
	private function transaction_reference( array $data ): string {
		foreach ( array( 'kas_tx_id', 'settlement_tx_hash', 'session_id' ) as $key ) {
			if ( isset( $data[ $key ] ) && is_string( $data[ $key ] ) && 1 === preg_match( '/^[A-Za-z0-9_:-]{1,128}$/D', $data[ $key ] ) ) {
				return $data[ $key ];
			}
		}
		return '';
	}

	/**
	 * Find the order a Pay event belongs to. Sessions opened from a payment link carry
	 * order_id "link-<slug>"; the plugin names its slugs "wc-<order>-<random>".
	 *
	 * @param array<string, mixed> $data Event data.
	 */
	private function find_order_for_event( array $data ): ?WC_Order {
		$reference = isset( $data['order_id'] ) && is_string( $data['order_id'] ) ? $data['order_id'] : '';
		if ( 0 !== strpos( $reference, 'link-' ) ) {
			return null;
		}
		$slug = substr( $reference, 5 );
		if ( 1 !== preg_match( '/^wc-[a-z0-9]{1,20}-[0-9a-f]{12}$/D', $slug ) ) {
			return null;
		}
		$orders = wc_get_orders(
			array(
				'limit'      => 2,
				'type'       => 'shop_order',
				'meta_query' => array( // phpcs:ignore WordPress.DB.SlowDBQuery.slow_db_query_meta_query
					array(
						'key'   => self::META_SLUG,
						'value' => $slug,
					),
				),
			)
		);
		if ( ! is_array( $orders ) || 1 !== count( $orders ) || ! $orders[0] instanceof WC_Order ) {
			return null;
		}
		return $orders[0];
	}

	/**
	 * Log without secrets.
	 */
	private function log( string $message ): void {
		if ( function_exists( 'wc_get_logger' ) ) {
			wc_get_logger()->info( $message, array( 'source' => 'kasgate-pay' ) );
		}
	}
}

<?php
/**
 * Plugin Name:       KasGate Pay for WooCommerce
 * Plugin URI:        https://kasgate.app/pay
 * Description:       Accept KAS, USDC, and USDT payments in WooCommerce through the hosted KasGate Pay checkout with direct wallet settlement, and signed HMAC SHA256 webhooks for automatic order fulfilment.
 * Version:           1.0.0
 * Requires at least: 6.2
 * Requires PHP:      8.1
 * WC requires at least: 8.2
 * WC tested up to:   11.4
 * Author:            KasGate
 * Author URI:        https://kasgate.app
 * License:           GPLv2 or later
 * License URI:       https://www.gnu.org/licenses/gpl-2.0.html
 * Text Domain:       kasgate-pay-for-woocommerce
 *
 * @package KasGate_Pay_For_WooCommerce
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

define( 'KASGATE_PAY_WC_VERSION', '1.0.0' );
define( 'KASGATE_PAY_WC_FILE', __FILE__ );
define( 'KASGATE_PAY_WC_DIR', plugin_dir_path( __FILE__ ) );

require_once KASGATE_PAY_WC_DIR . 'includes/class-kasgate-decimal.php';
require_once KASGATE_PAY_WC_DIR . 'includes/class-kasgate-webhook-verifier.php';
require_once KASGATE_PAY_WC_DIR . 'includes/class-kasgate-api-client.php';

/**
 * Declare compatibility with WooCommerce High-Performance Order Storage and the Cart and Checkout blocks.
 */
function kasgate_pay_wc_declare_compatibility(): void {
	if ( class_exists( '\Automattic\WooCommerce\Utilities\FeaturesUtil' ) ) {
		\Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility( 'custom_order_tables', KASGATE_PAY_WC_FILE, true );
		\Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility( 'cart_checkout_blocks', KASGATE_PAY_WC_FILE, true );
	}
}

/**
 * Register KasGate Pay with the WooCommerce Cart and Checkout blocks.
 *
 * @param mixed $registry Payment method registry supplied by WooCommerce Blocks.
 */
function kasgate_pay_wc_register_blocks_integration( $registry ): void {
	if ( ! class_exists( '\Automattic\WooCommerce\Blocks\Payments\Integrations\AbstractPaymentMethodType' ) || ! class_exists( 'KasGate_Pay_WC_Gateway' ) ) {
		return;
	}
	if ( ! is_object( $registry ) || ! method_exists( $registry, 'register' ) ) {
		return;
	}
	require_once KASGATE_PAY_WC_DIR . 'includes/class-kasgate-blocks-integration.php';
	$registry->register( new KasGate_Pay_Blocks_Integration() );
}
if ( function_exists( 'add_action' ) ) {
	add_action( 'woocommerce_blocks_payment_method_type_registration', 'kasgate_pay_wc_register_blocks_integration' );
}
add_action( 'before_woocommerce_init', 'kasgate_pay_wc_declare_compatibility' );

/**
 * Migrate legacy option and transient names to the kasgate_pay_ prefix on upgrade.
 */
function kasgate_pay_wc_maybe_migrate_options(): void {
	if ( ! function_exists( 'get_option' ) || ! function_exists( 'update_option' ) ) {
		return;
	}
	$installed = (string) get_option( 'kasgate_pay_db_version', '' );
	if ( KASGATE_PAY_WC_VERSION === $installed ) {
		return;
	}
	if ( class_exists( 'KasGate_Pay_Pairing' ) ) {
		KasGate_Pay_Pairing::migrate_legacy_transients();
	}
	update_option( 'kasgate_pay_db_version', KASGATE_PAY_WC_VERSION );
}

/**
 * Register the gateway once WooCommerce is loaded.
 */
function kasgate_pay_wc_init(): void {
	if ( ! class_exists( 'WC_Payment_Gateway' ) ) {
		add_action( 'admin_notices', 'kasgate_pay_wc_missing_woocommerce_notice' );
		return;
	}
	require_once KASGATE_PAY_WC_DIR . 'includes/class-wc-gateway-kasgate-pay.php';
	require_once KASGATE_PAY_WC_DIR . 'includes/class-kasgate-pairing.php';
	kasgate_pay_wc_maybe_migrate_options();
	KasGate_Pay_Pairing::register();

	add_filter(
		'woocommerce_payment_gateways',
		static function ( $gateways ) {
			$gateways[] = 'KasGate_Pay_WC_Gateway';
			return $gateways;
		}
	);
}
add_action( 'plugins_loaded', 'kasgate_pay_wc_init', 11 );

/**
 * Load the contrast aware checkout badge assets, only on the checkout page.
 */
function kasgate_pay_wc_enqueue_checkout_badge(): void {
	if ( ! function_exists( 'is_checkout' ) || ! is_checkout() ) {
		return;
	}
	if ( ! function_exists( 'wp_enqueue_style' ) || ! function_exists( 'wp_enqueue_script' ) || ! function_exists( 'plugins_url' ) ) {
		return;
	}
	wp_enqueue_style(
		'kasgate-pay-checkout-badge',
		plugins_url( 'assets/kasgate-checkout-badge.css', KASGATE_PAY_WC_FILE ),
		array(),
		KASGATE_PAY_WC_VERSION
	);
	wp_enqueue_script(
		'kasgate-pay-checkout-badge',
		plugins_url( 'assets/kasgate-checkout-badge.js', KASGATE_PAY_WC_FILE ),
		array(),
		KASGATE_PAY_WC_VERSION,
		true
	);
}
if ( function_exists( 'add_action' ) ) {
	add_action( 'wp_enqueue_scripts', 'kasgate_pay_wc_enqueue_checkout_badge' );
}

/**
 * Admin notice when WooCommerce is not active.
 */
function kasgate_pay_wc_missing_woocommerce_notice(): void {
	if ( ! current_user_can( 'activate_plugins' ) ) {
		return;
	}
	echo '<div class="notice notice-error"><p>' . esc_html__( 'KasGate Pay for WooCommerce requires WooCommerce to be installed and active.', 'kasgate-pay-for-woocommerce' ) . '</p></div>';
}

/**
 * "Settings" link on the Plugins screen.
 *
 * @param string[] $links Existing links.
 * @return string[]
 */
function kasgate_pay_wc_plugin_action_links( array $links ): array {
	$url  = admin_url( 'admin.php?page=wc-settings&tab=checkout&section=kasgate_pay' );
	$link = '<a href="' . esc_url( $url ) . '">' . esc_html__( 'Settings', 'kasgate-pay-for-woocommerce' ) . '</a>';
	array_unshift( $links, $link );
	return $links;
}
add_filter( 'plugin_action_links_' . plugin_basename( __FILE__ ), 'kasgate_pay_wc_plugin_action_links' );

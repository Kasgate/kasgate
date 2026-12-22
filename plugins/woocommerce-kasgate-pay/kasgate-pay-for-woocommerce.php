<?php
/**
 * Plugin Name:       KasGate Pay for WooCommerce
 * Plugin URI:        https://kasgate.app/pay
 * Description:       Accept Kaspa (KAS) payments in WooCommerce through the hosted, non-custodial KasGate Pay checkout, with signed HMAC-SHA256 webhooks for automatic order fulfilment.
 * Version:           1.0.0
 * Requires at least: 6.2
 * Requires PHP:      8.1
 * WC requires at least: 8.2
 * WC tested up to:   9.6
 * Author:            KasGate
 * Author URI:        https://kasgate.app
 * License:           GPL-2.0-or-later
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
 * Declare compatibility with WooCommerce High-Performance Order Storage and Cart/Checkout blocks.
 */
function kasgate_pay_wc_declare_compatibility(): void {
	if ( class_exists( '\Automattic\WooCommerce\Utilities\FeaturesUtil' ) ) {
		\Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility( 'custom_order_tables', KASGATE_PAY_WC_FILE, true );
		\Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility( 'cart_checkout_blocks', KASGATE_PAY_WC_FILE, true );
	}
}
add_action( 'before_woocommerce_init', 'kasgate_pay_wc_declare_compatibility' );

/**
 * Register the gateway once WooCommerce is loaded.
 */
function kasgate_pay_wc_init(): void {
	if ( ! class_exists( 'WC_Payment_Gateway' ) ) {
		add_action( 'admin_notices', 'kasgate_pay_wc_missing_woocommerce_notice' );
		return;
	}
	require_once KASGATE_PAY_WC_DIR . 'includes/class-wc-gateway-kasgate-pay.php';

	add_filter(
		'woocommerce_payment_gateways',
		static function ( $gateways ) {
			$gateways[] = 'WC_Gateway_KasGate_Pay';
			return $gateways;
		}
	);
}
add_action( 'plugins_loaded', 'kasgate_pay_wc_init', 11 );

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

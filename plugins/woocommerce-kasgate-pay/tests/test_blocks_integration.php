<?php
/**
 * Standalone tests for the WooCommerce Cart and Checkout Blocks integration. No WordPress or WooCommerce required.
 *
 * Run: php plugins/woocommerce-kasgate-pay/tests/test_blocks_integration.php
 *
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

define( 'ABSPATH', __DIR__ . '/' );

$passed = 0;
$failed = 0;

function check( string $name, bool $condition ): void {
	global $passed, $failed;
	if ( $condition ) {
		$passed++;
		echo "PASS  {$name}\n";
	} else {
		$failed++;
		echo "FAIL  {$name}\n";
	}
}

$GLOBALS['kg_actions']  = array();
$GLOBALS['kg_scripts']  = array();
$GLOBALS['kg_options']  = array();
$GLOBALS['kg_currency'] = 'USD';
$GLOBALS['kg_compat']   = array();

function add_action( string $hook, $callback, int $priority = 10, int $accepted_args = 1 ): void {
	$GLOBALS['kg_actions'][ $hook ][] = array( $callback, $accepted_args );
}

function do_action_stub( string $hook, ...$args ): void {
	foreach ( $GLOBALS['kg_actions'][ $hook ] ?? array() as $entry ) {
		call_user_func_array( $entry[0], array_slice( $args, 0, $entry[1] ) );
	}
}

function add_filter( string $hook, $callback, int $priority = 10, int $accepted_args = 1 ): void {}

function __( string $text, string $domain = 'default' ): string {
	return $text;
}

function esc_html__( string $text, string $domain = 'default' ): string {
	return htmlspecialchars( $text, ENT_QUOTES, 'UTF-8' );
}

function esc_html( string $text ): string {
	return htmlspecialchars( $text, ENT_QUOTES, 'UTF-8' );
}

function esc_url_raw( string $url ): string {
	return preg_match( '#^https?://#', $url ) ? $url : '';
}

function home_url( string $path = '' ): string {
	return 'https://store.example' . $path;
}

function plugins_url( string $path = '', string $plugin = '' ): string {
	return 'https://store.example/wp-content/plugins/kasgate-pay-for-woocommerce/' . ltrim( $path, '/' );
}

function plugin_dir_path( string $file ): string {
	return dirname( $file ) . '/';
}

function plugin_basename( string $file ): string {
	return basename( dirname( $file ) ) . '/' . basename( $file );
}

function get_option( string $key, $default = false ) {
	return $GLOBALS['kg_options'][ $key ] ?? $default;
}

function wp_parse_url( string $url, int $component = -1 ) {
	return parse_url( $url, $component ); // phpcs:ignore WordPress.WP.AlternativeFunctions.parse_url_parse_url
}

function get_woocommerce_currency(): string {
	return $GLOBALS['kg_currency'];
}

function wp_register_script( string $handle, string $src = '', array $deps = array(), $ver = false, $in_footer = false ): bool {
	$GLOBALS['kg_scripts'][ $handle ] = array(
		'src'       => $src,
		'deps'      => $deps,
		'ver'       => $ver,
		'in_footer' => $in_footer,
	);
	return true;
}

function wp_script_is( string $handle, string $list = 'enqueued' ): bool {
	return isset( $GLOBALS['kg_scripts'][ $handle ] );
}

class WC_Payment_Gateway {
	/** @var array<string, mixed> */
	public $form_fields = array();
	/** @var array<string, mixed> */
	public $settings = array();

	public function init_settings(): void {
		$this->settings = $GLOBALS['kg_options']['woocommerce_kasgate_pay_settings'] ?? array();
		$this->enabled  = $this->settings['enabled'] ?? 'no';
	}

	/**
	 * @param string $key     Option key.
	 * @param mixed  $default Default value.
	 * @return mixed
	 */
	public function get_option( $key, $default = '' ) {
		return $this->settings[ $key ] ?? $default;
	}

	public function get_title() {
		return (string) $this->get_option( 'title', 'KasGate Pay' );
	}

	public function get_description() {
		return (string) $this->get_option( 'description', '' );
	}

	public function is_available() {
		return 'yes' === $this->enabled;
	}
}

class KasGate_Test_Payment_Gateways {
	/** @var array<string, object> */
	public $items = array();

	public function payment_gateways(): array {
		return $this->items;
	}
}

class KasGate_Test_WC {
	public KasGate_Test_Payment_Gateways $gateways;

	public function __construct() {
		$this->gateways = new KasGate_Test_Payment_Gateways();
	}

	public function payment_gateways(): KasGate_Test_Payment_Gateways {
		return $this->gateways;
	}
}

function WC(): KasGate_Test_WC {
	return $GLOBALS['kg_wc'];
}

class KasGate_Test_Registry {
	/** @var object[] */
	public $registered = array();

	public function register( $integration ): void {
		$this->registered[] = $integration;
	}
}

$plugin = dirname( __DIR__ );

// --- Without WooCommerce Blocks: nothing is registered and nothing breaks -------------------
require_once $plugin . '/kasgate-pay-for-woocommerce.php';
check( 'registration hook is attached', isset( $GLOBALS['kg_actions']['woocommerce_blocks_payment_method_type_registration'] ) );
$registry = new KasGate_Test_Registry();
do_action_stub( 'woocommerce_blocks_payment_method_type_registration', $registry );
check( 'no registration when WooCommerce Blocks classes are absent', array() === $registry->registered );
check( 'blocks integration file not loaded without Blocks', ! class_exists( 'KasGate_Pay_Blocks_Integration' ) );

// --- With WooCommerce Blocks ---------------------------------------------------------------
require_once $plugin . '/includes/class-kasgate-decimal.php';
require_once $plugin . '/includes/class-kasgate-api-client.php';
require_once $plugin . '/includes/class-wc-gateway-kasgate-pay.php';

eval( 'namespace Automattic\WooCommerce\Blocks\Payments\Integrations; abstract class AbstractPaymentMethodType { protected $name = ""; protected $settings = array(); protected function get_setting( $name, $default = "" ) { return isset( $this->settings[ $name ] ) ? $this->settings[ $name ] : $default; } public function get_name() { return $this->name; } public function is_active() { return true; } public function get_payment_method_script_handles() { return array(); } public function get_supported_features() { return array( "products" ); } }' );
eval( 'namespace Automattic\WooCommerce\Utilities; class FeaturesUtil { public static function declare_compatibility( $feature, $file, $compatible = true ) { $GLOBALS["kg_compat"][ $feature ] = array( basename( $file ), $compatible ); } }' );

$configured = array(
	'enabled'          => 'yes',
	'title'            => 'KasGate Pay',
	'description'      => 'Pay with KAS, USDC, or USDT via the hosted KasGate Pay checkout.',
	'network'          => 'mainnet',
	'merchant_api_key' => 'kg_' . str_repeat( 'a', 24 ),
	'webhook_secret'   => 'whsec_' . str_repeat( 'b', 24 ),
	'settlement_asset' => 'KAS',
);
$GLOBALS['kg_options']['woocommerce_kasgate_pay_settings'] = $configured;
$GLOBALS['kg_wc'] = new KasGate_Test_WC();
$gateway          = new KasGate_Pay_WC_Gateway();
$GLOBALS['kg_wc']->gateways->items['kasgate_pay'] = $gateway;

do_action_stub( 'woocommerce_blocks_payment_method_type_registration', $registry );
check( 'integration registered with Blocks', 1 === count( $registry->registered ) && $registry->registered[0] instanceof KasGate_Pay_Blocks_Integration );
check( 'integration extends AbstractPaymentMethodType', is_subclass_of( KasGate_Pay_Blocks_Integration::class, '\Automattic\WooCommerce\Blocks\Payments\Integrations\AbstractPaymentMethodType' ) );

$integration = $registry->registered[0];
$integration->initialize();
check( 'payment method name is the gateway id kasgate_pay', 'kasgate_pay' === $integration->get_name() );

$handles = $integration->get_payment_method_script_handles();
check( 'script handle is kasgate-pay-blocks', array( 'kasgate-pay-blocks' ) === $handles );
$script = $GLOBALS['kg_scripts']['kasgate-pay-blocks'] ?? array();
check( 'script is the bundled local file', isset( $script['src'] ) && str_ends_with( $script['src'], '/assets/kasgate-pay-blocks.js' ) && is_file( $plugin . '/assets/kasgate-pay-blocks.js' ) );
check( 'script depends on Blocks registry, settings, element and html entities', isset( $script['deps'] ) && array() === array_diff( array( 'wc-blocks-registry', 'wc-settings', 'wp-element', 'wp-html-entities' ), $script['deps'] ) );
check( 'admin script handles match frontend', $integration->get_payment_method_script_handles_for_admin() === $handles );

// is_active mirrors the classic gateway availability.
check( 'active when classic gateway is available', $gateway->is_available() && $integration->is_active() );
$GLOBALS['kg_currency'] = 'THB';
check( 'inactive when classic gateway is unavailable (unsupported currency)', ! $gateway->is_available() && ! $integration->is_active() );
$GLOBALS['kg_currency'] = 'USD';
$gateway->settings['enabled'] = 'no';
$gateway->enabled             = 'no';
check( 'inactive when classic gateway is disabled', ! $gateway->is_available() && ! $integration->is_active() );
$gateway->settings['enabled'] = 'yes';
$gateway->enabled             = 'yes';
$saved_key        = $gateway->settings['merchant_api_key'];
$gateway->settings['merchant_api_key'] = '';
check( 'inactive when merchant API key is missing', ! $gateway->is_available() && ! $integration->is_active() );
$gateway->settings['merchant_api_key'] = $saved_key;
check( 'active again once configured', $gateway->is_available() && $integration->is_active() );

$data = $integration->get_payment_method_data();
check( 'data has title and description from the gateway', 'KasGate Pay' === $data['title'] && $gateway->get_description() === $data['description'] );
check( 'data supports products', in_array( 'products', $data['supports'], true ) && ! in_array( 'refunds', $data['supports'], true ) );
check( 'data lists both bundled logos', 2 === count( $data['icons'] ) && str_ends_with( $data['icons'][0]['src'], '/assets/kasgate-icon.png' ) && str_ends_with( $data['icons'][1]['src'], '/assets/kaspa-icon.png' ) );
check( 'data never exposes keys or secrets', false === stripos( (string) json_encode( $data ), 'kg_' ) && false === stripos( (string) json_encode( $data ), 'whsec_' ) );

// Compatibility declarations.
kasgate_pay_wc_declare_compatibility();
check( 'declares cart_checkout_blocks compatibility', isset( $GLOBALS['kg_compat']['cart_checkout_blocks'] ) && true === $GLOBALS['kg_compat']['cart_checkout_blocks'][1] && 'kasgate-pay-for-woocommerce.php' === $GLOBALS['kg_compat']['cart_checkout_blocks'][0] );
check( 'keeps HPOS compatibility', isset( $GLOBALS['kg_compat']['custom_order_tables'] ) && true === $GLOBALS['kg_compat']['custom_order_tables'][1] );

// Frontend script source checks.
$js = (string) file_get_contents( $plugin . '/assets/kasgate-pay-blocks.js' );
check( 'script calls wc.wcBlocksRegistry.registerPaymentMethod', false !== strpos( $js, 'registry.registerPaymentMethod(' ) && false !== strpos( $js, 'window.wc.wcBlocksRegistry' ) );
foreach ( array( "name: 'kasgate_pay'", 'label:', 'content:', 'edit:', 'canMakePayment:', 'ariaLabel:' ) as $needle ) {
	check( "script defines {$needle}", false !== strpos( $js, $needle ) );
}
check( 'script uses wp.element and wc.wcSettings globals', false !== strpos( $js, 'window.wp.element' ) && false !== strpos( $js, 'window.wc.wcSettings' ) && false !== strpos( $js, 'window.wp.htmlEntities' ) );
check( 'script loads no remote code', false === strpos( $js, 'http://' ) && false === strpos( $js, 'https://' ) && false === strpos( $js, 'import(' ) );
check( 'script is readable and unminified', substr_count( $js, "\n" ) > 40 );

// Blocks payment goes through the same classic process_payment redirect.
$gw_src = (string) file_get_contents( $plugin . '/includes/class-wc-gateway-kasgate-pay.php' );
check( 'classic process_payment returns hosted checkout redirect', false !== strpos( $gw_src, "'redirect' => \$checkout_url . '/pay/' . rawurlencode( \$slug )" ) );

echo "\n{$passed} passed, {$failed} failed\n";
exit( $failed > 0 ? 1 : 0 );

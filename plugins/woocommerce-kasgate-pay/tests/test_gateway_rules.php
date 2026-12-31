<?php
/**
 * Standalone tests for the WooCommerce gateway rules. No WordPress or WooCommerce required.
 *
 * Run: php plugins/woocommerce-kasgate-pay/tests/test_gateway_rules.php
 *
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

define( 'ABSPATH', __DIR__ . '/' );

class WC_Payment_Gateway {
	/** @var array<string, mixed> */
	public $form_fields = array();

	public function init_settings(): void {}

	/**
	 * @param string $key     Option key.
	 * @param mixed  $default Default value.
	 * @return mixed
	 */
	public function get_option( $key, $default = '' ) {
		return $default;
	}
}

function home_url( string $path = '' ): string {
	return 'https://store.example' . $path;
}

function esc_html( string $text ): string {
	return htmlspecialchars( $text, ENT_QUOTES, 'UTF-8' );
}

function add_action( string $hook, $callback, int $priority = 10, int $accepted_args = 1 ): void {}

function __( string $text, string $domain = 'default' ): string {
	return $text;
}

$plugin = dirname( __DIR__ );
require_once $plugin . '/includes/class-kasgate-decimal.php';
require_once $plugin . '/includes/class-wc-gateway-kasgate-pay.php';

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

$G = 'KasGate_Pay_WC_Gateway';

// --- M1: legacy pay.kas_confirmed only completes strictly native KAS payments -------------
$native = array( 'rail' => 'kas:kaspa', 'amount_usd' => '10.00' );
check( 'M1 native KAS pay.kas_confirmed completes', $G::event_completes_order( 'pay.kas_confirmed', $native ) );
check( 'M1 pay.kas_confirmed without rail completes (legacy native)', $G::event_completes_order( 'pay.kas_confirmed', array() ) );
check( 'M1 pay.kas_confirmed with null rail completes', $G::event_completes_order( 'pay.kas_confirmed', array( 'rail' => null ) ) );
foreach ( array( 'usdc:base', 'usdt:base', 'usdt:bnb', 'usdt:solana', 'base:usdc' ) as $rail ) {
	check( "M1 stablecoin rail {$rail} pay.kas_confirmed does not complete", ! $G::event_completes_order( 'pay.kas_confirmed', array( 'rail' => $rail ) ) );
}
check(
	'M1 pay.kas_confirmed with stablecoin_settlement block does not complete even if rail missing',
	! $G::event_completes_order( 'pay.kas_confirmed', array( 'stablecoin_settlement' => array( 'status' => 'awaiting_deposit' ) ) )
);
check(
	'M1 pay.kas_confirmed with stablecoin_settlement block and KAS rail does not complete',
	! $G::event_completes_order( 'pay.kas_confirmed', array( 'rail' => 'kas:kaspa', 'stablecoin_settlement' => array( 'status' => 'settled' ) ) )
);
check( 'M1 pay.kas_confirmed with non-string rail does not complete', ! $G::event_completes_order( 'pay.kas_confirmed', array( 'rail' => array( 'kas' ) ) ) );
check( 'M1 pay.kas_confirmed with null stablecoin_settlement still completes native KAS', $G::event_completes_order( 'pay.kas_confirmed', array( 'rail' => 'kas:kaspa', 'stablecoin_settlement' => null ) ) );
foreach ( array( 'payment.confirmed', 'settlement.completed', 'pay.stablecoin_settled', 'pay.reconciled' ) as $type ) {
	check( "M1 {$type} completes a stablecoin payment", $G::event_completes_order( $type, array( 'rail' => 'usdc:base', 'stablecoin_settlement' => array( 'status' => 'settled' ) ) ) );
}
foreach ( array( 'payment.detected', 'payment.expired', 'pay.refund_created', 'pay.refund_completed', 'webhook.test' ) as $type ) {
	check( "M1 {$type} never completes", ! $G::event_completes_order( $type, $native ) );
}

// The switch in apply_event must route pay.kas_confirmed through the guard.
$src = (string) file_get_contents( $plugin . '/includes/class-wc-gateway-kasgate-pay.php' );
check( 'M1 apply_event guards pay.kas_confirmed with event_completes_order', 1 === preg_match( "/case 'pay\.kas_confirmed':\s*if \( self::event_completes_order\(/", $src ) );
check( 'M1 pay.kas_confirmed is not grouped with unconditional completion cases', 1 !== preg_match( "/case 'pay\.kas_confirmed':\s*case/", $src ) );

// --- M2: mismatch / cancelled orders cannot be restarted or auto-completed ----------------
check( 'M2 pending order without mismatch may pay', $G::order_allows_payment( 'pending', false, false, false ) );
check( 'M2 failed order without mismatch may retry', $G::order_allows_payment( 'failed', false, false, false ) );
check( 'M2 mismatch flag blocks payment', ! $G::order_allows_payment( 'on-hold', true, false, false ) );
check( 'M2 mismatch flag blocks payment even if status was reset to pending', ! $G::order_allows_payment( 'pending', true, false, false ) );
check( 'M2 cancelled order blocks payment', ! $G::order_allows_payment( 'cancelled', false, false, false ) );
check( 'M2 on-hold order blocks payment', ! $G::order_allows_payment( 'on-hold', false, false, false ) );
check( 'M2 refunded order blocks payment', ! $G::order_allows_payment( 'refunded', false, false, false ) );
check( 'M2 paid order blocks payment', ! $G::order_allows_payment( 'processing', false, true, false ) );
check( 'M2 recorded paid session blocks payment', ! $G::order_allows_payment( 'pending', false, false, true ) );
$pp = substr( $src, (int) strpos( $src, 'function process_payment' ), (int) strpos( $src, 'function handle_webhook' ) - (int) strpos( $src, 'function process_payment' ) );
$g1 = strpos( $pp, 'self::order_allows_payment(' );
$g2 = strpos( $pp, "update_status( 'pending'" );
check( 'M2 process_payment checks order_allows_payment before touching the order', false !== $g1 && false !== $g2 && $g1 < $g2 );
check( 'M2 complete_order refuses when META_MISMATCH is yes', 1 === preg_match( "/function complete_order.*?META_MISMATCH, true \) \)\s*\{.*?return;/s", $src ) );

// --- L1: webhook rejection status codes ---------------------------------------------------
foreach ( array( 'missing_signature', 'invalid_signature_or_timestamp', 'timestamp_header_mismatch', 'event_type_header_mismatch', 'event_id_header_mismatch', 'network_mismatch', 'unsupported_event_type', 'invalid_event_id', 'invalid_event_data', 'missing_secret' ) as $reason ) {
	check( "L1 {$reason} -> 401", 401 === $G::webhook_rejection_status( $reason ) );
}
foreach ( array( 'invalid_json', 'invalid_body_size', 'invalid_envelope' ) as $reason ) {
	check( "L1 {$reason} -> 400", 400 === $G::webhook_rejection_status( $reason ) );
}
check( 'L1 handler uses webhook_rejection_status', false !== strpos( $src, 'self::webhook_rejection_status(' ) && false === strpos( $src, "respond( 400, 'invalid_signature' )" ) );
check( 'L1 blank secret still 503', false !== strpos( $src, "respond( 503, 'webhook_not_configured' )" ) );
check( 'L1 empty body still 400', false !== strpos( $src, "respond( 400, 'empty_body' )" ) );

// --- L3: reuse only on the same network ---------------------------------------------------
$slug = 'wc-1042-a1b2c3d4e5f6';
$tn   = 'kaspa:testnet-10';
$mn   = 'kaspa:mainnet';
check( 'L3 same network/amount/asset reuses link', $G::can_reuse_link( $slug, '10.00', '10.00', 'KAS', 'KAS', $tn, $tn ) );
check( 'L3 testnet link not reused on mainnet', ! $G::can_reuse_link( $slug, '10.00', '10.00', 'KAS', 'KAS', $tn, $mn ) );
check( 'L3 mainnet link not reused on testnet', ! $G::can_reuse_link( $slug, '10.00', '10.00', 'KAS', 'KAS', $mn, $tn ) );
check( 'L3 missing stored network not reused', ! $G::can_reuse_link( $slug, '10.00', '10.00', 'KAS', 'KAS', '', $tn ) );
check( 'L3 changed amount not reused', ! $G::can_reuse_link( $slug, '10.00', '12.00', 'KAS', 'KAS', $tn, $tn ) );
check( 'L3 changed asset not reused', ! $G::can_reuse_link( $slug, '10.00', '10.00', 'KAS', 'USDC', $tn, $tn ) );
check( 'L3 malformed slug not reused', ! $G::can_reuse_link( '../evil', '10.00', '10.00', 'KAS', 'KAS', $tn, $tn ) );
check( 'L3 no stored slug not reused', ! $G::can_reuse_link( '', '10.00', '10.00', 'KAS', 'KAS', $tn, $tn ) );

// --- L4: refunded orders / already recorded payments ---------------------------------------
check( 'L4 complete_order guards refunded status', 1 === preg_match( "/function complete_order.*?has_status\( 'refunded' \)/s", $src ) );
check( 'L4 complete_order guards recorded paid session', 1 === preg_match( "/function complete_order.*?META_PAID, true \)/s", $src ) );
$co = substr( $src, (int) strpos( $src, 'function complete_order' ) );
$p1 = strpos( $co, 'update_meta_data( self::META_PAID' );
$p2 = strpos( $co, 'payment_complete( $tx )' );
check( 'L4 payment_complete records paid session meta', false !== $p1 && false !== $p2 && $p1 < $p2 );

// --- L5: public link description leaks nothing -------------------------------------------
$desc = $G::link_description( '1042', 'My Store' );
check( 'L5 description format', 'Order #1042 at My Store' === $desc );
check( 'L5 description has no order key or URL', false === stripos( $desc, 'key=' ) && false === stripos( $desc, 'http' ) );
check( 'L5 description strips control characters', 'Order #10 42 at My Store' === $G::link_description( "10\n42", "My\tStore" ) );
check( 'L5 source never calls get_return_url', false === strpos( $src, 'get_return_url' ) );

// --- N1 / N2: direct access guards and compatibility claims -------------------------------
foreach ( array( 'class-kasgate-decimal.php', 'class-kasgate-webhook-verifier.php', 'class-kasgate-api-client.php' ) as $file ) {
	$code = (string) file_get_contents( $plugin . '/includes/' . $file );
	check( "N1 {$file} blocks direct web access", false !== strpos( $code, "if ( ! defined( 'ABSPATH' ) ) {" ) );
}
$boot = (string) file_get_contents( $plugin . '/kasgate-pay-for-woocommerce.php' );
check( 'N2 cart_checkout_blocks compatibility declared', false !== strpos( $boot, "'cart_checkout_blocks'" ) );
check( 'N2 HPOS compatibility kept', false !== strpos( $boot, "'custom_order_tables'" ) );

// --- B1: bundled KasGate checkout icon ----------------------------------------------------
$icon_file = $plugin . '/assets/kasgate-icon.png';
check( 'B1 bundled assets/kasgate-icon.png exists', is_file( $icon_file ) );
check( 'B1 bundled icon is non-empty', is_file( $icon_file ) && filesize( $icon_file ) > 0 );
$icon_size = is_file( $icon_file ) ? getimagesize( $icon_file ) : false;
check( 'B1 bundled icon is a PNG image', is_array( $icon_size ) && IMAGETYPE_PNG === $icon_size[2] );
check( 'B1 assets/index.php exists (directory hygiene)', is_file( $plugin . '/assets/index.php' ) );
check( 'B1 icon is bundled locally, not hotlinked', false === strpos( $src, "icon' ] = 'http" ) && false === strpos( $src, '$this->icon = \'http' ) && false !== strpos( $src, 'plugins_url( $asset, $plugin_file )' ) && false !== strpos( $src, "'assets/kasgate-icon.png'" ) );

$gateway = new KasGate_Pay_WC_Gateway();
check( 'B1 gateway icon points to assets/kasgate-icon.png', is_string( $gateway->icon ) && str_ends_with( $gateway->icon, 'assets/kasgate-icon.png' ) );
$icon_html = (string) $gateway->get_icon();
check( 'B1 get_icon renders an img tag', false !== strpos( $icon_html, '<img' ) );
check( 'B1 get_icon img uses the bundled icon', false !== strpos( $icon_html, 'assets/kasgate-icon.png' ) );
check( 'B1 get_icon img is capped at 24px height', false !== strpos( $icon_html, 'max-height:24px' ) && false !== strpos( $icon_html, 'width:auto' ) );

// --- B3: bundled official Kaspa coin mark beside the KasGate logo ---------------------------
$kaspa_file = $plugin . '/assets/kaspa-icon.png';
check( 'B3 bundled assets/kaspa-icon.png exists', is_file( $kaspa_file ) );
check( 'B3 bundled Kaspa mark is non-empty', is_file( $kaspa_file ) && filesize( $kaspa_file ) > 0 );
$kaspa_size = is_file( $kaspa_file ) ? getimagesize( $kaspa_file ) : false;
check( 'B3 bundled Kaspa mark is a PNG image', is_array( $kaspa_size ) && IMAGETYPE_PNG === $kaspa_size[2] );
check( 'B3 bundled Kaspa mark is at least 192px wide for crisp scaling', is_array( $kaspa_size ) && $kaspa_size[0] >= 192 );
check( 'B3 Kaspa mark is bundled locally, not hotlinked', false !== strpos( $src, "'assets/kaspa-icon.png'" ) && false === strpos( $src, 'kaspa.org' ) );
check( 'B3 gateway kaspa_icon points to assets/kaspa-icon.png', is_string( $gateway->kaspa_icon ) && str_ends_with( $gateway->kaspa_icon, 'assets/kaspa-icon.png' ) );
check( 'B3 get_icon renders two img tags', 2 === substr_count( $icon_html, '<img' ) );
check( 'B3 get_icon includes the bundled Kaspa mark', false !== strpos( $icon_html, 'assets/kaspa-icon.png' ) );
check( 'B3 get_icon shows the KasGate logo before the Kaspa mark', false !== strpos( $icon_html, 'assets/kasgate-icon.png' ) && strpos( $icon_html, 'assets/kasgate-icon.png' ) < strpos( $icon_html, 'assets/kaspa-icon.png' ) );
check( 'B3 get_icon Kaspa mark has alt="Kaspa"', false !== strpos( $icon_html, 'alt="Kaspa"' ) );
check( 'B3 both icons share the 24px inline sizing', 2 === substr_count( $icon_html, 'style="max-height:24px;width:auto;display:inline-block;vertical-align:middle;"' ) );
check( 'B1 get_icon img has alt="KasGate Pay"', false !== strpos( $icon_html, 'alt="KasGate Pay"' ) );
check( 'B1 get_icon keeps the standard woocommerce_gateway_icon filter', false !== strpos( $src, "apply_filters( 'woocommerce_gateway_icon', \$icon_html, \$this->id )" ) );
check( 'B1 default checkout title is KasGate Pay', 'KasGate Pay' === $gateway->title );

// --- B4: contrast aware checkout badge ----------------------------------------------------
foreach ( array( 'kasgate-checkout-badge.css', 'kasgate-checkout-badge.js' ) as $asset ) {
	$path = $plugin . '/assets/' . $asset;
	check( "B4 assets/{$asset} exists", is_file( $path ) );
	check( "B4 assets/{$asset} is non-empty", is_file( $path ) && filesize( $path ) > 0 );
}
$badge_css = (string) file_get_contents( $plugin . '/assets/kasgate-checkout-badge.css' );
$badge_js  = (string) file_get_contents( $plugin . '/assets/kasgate-checkout-badge.js' );
check( 'B4 css styles the light theme default dark pill', false !== strpos( $badge_css, '.kasgate-pay-badge' ) && false !== stripos( $badge_css, '#0b0f14' ) );
check( 'B4 css styles the dark theme elevated pill', false !== strpos( $badge_css, '[data-kasgate-theme="dark"]' ) && false !== stripos( $badge_css, '#1a222d' ) );
check( 'B4 css keeps logos crisp and auto width', false !== strpos( $badge_css, 'width: auto' ) && 1 === preg_match( '/max-height:\s*2[0-4]px/', $badge_css ) );
check( 'B4 css and js load no external resources', 0 === preg_match( '#https?://|@import|url\(#i', $badge_css . $badge_js ) );
check( 'B4 js reads data-kasgate-pay-badge and sets data-kasgate-theme', false !== strpos( $badge_js, '[data-kasgate-pay-badge]' ) && false !== strpos( $badge_js, 'data-kasgate-theme' ) );
check( 'B4 js uses the 0.4 luminance threshold', false !== strpos( $badge_js, '0.4' ) );
check( 'B4 js listens to updated_checkout and guards jQuery', false !== strpos( $badge_js, 'updated_checkout' ) && false !== strpos( $badge_js, 'window.jQuery' ) );
check( 'B4 js observes DOM changes for dynamic checkouts', false !== strpos( $badge_js, 'MutationObserver' ) );
check( 'B4 js runs on DOMContentLoaded or immediately', false !== strpos( $badge_js, 'DOMContentLoaded' ) && false !== strpos( $badge_js, "document.readyState === 'loading'" ) );

check( 'B4 get_icon wraps logos in the kasgate-pay-badge pill', false !== strpos( $icon_html, '<span class="kasgate-pay-badge"' ) && substr( rtrim( $icon_html ), -7 ) === '</span>' );
check( 'B4 pill has data-kasgate-pay-badge="1"', false !== strpos( $icon_html, 'data-kasgate-pay-badge="1"' ) );
check( 'B4 pill defaults to data-kasgate-theme="light"', false !== strpos( $icon_html, 'data-kasgate-theme="light"' ) );
check( 'B4 pill has dark inline fallback surface and white text', false !== strpos( $icon_html, 'background:#0B0F14' ) && false !== strpos( $icon_html, 'color:#FFFFFF' ) );
check( 'B4 pill is inline-flex with rounded corners', false !== strpos( $icon_html, 'display:inline-flex' ) && false !== strpos( $icon_html, 'border-radius:999px' ) );
check( 'B4 pill contains both bundled icons', false !== strpos( $icon_html, 'assets/kasgate-icon.png' ) && false !== strpos( $icon_html, 'assets/kaspa-icon.png' ) );
check( 'B4 pill contains no Powered by tagline', false === stripos( $icon_html, 'powered' ) );

$boot_src2 = (string) file_get_contents( $plugin . '/kasgate-pay-for-woocommerce.php' );
check( 'B4 badge assets are enqueued on wp_enqueue_scripts', false !== strpos( $boot_src2, "add_action( 'wp_enqueue_scripts', 'kasgate_pay_wc_enqueue_checkout_badge' )" ) );
check( 'B4 enqueue is limited to is_checkout()', 1 === preg_match( "/function kasgate_pay_wc_enqueue_checkout_badge.*?is_checkout\(\)/s", $boot_src2 ) );
check( 'B4 enqueue is guarded for missing WordPress helpers', 1 === preg_match( "/function kasgate_pay_wc_enqueue_checkout_badge.*?function_exists\( 'wp_enqueue_style' \).*?function_exists\( 'wp_enqueue_script' \)/s", $boot_src2 ) );
check( 'B4 enqueue loads the local css and js assets', false !== strpos( $boot_src2, "plugins_url( 'assets/kasgate-checkout-badge.css', KASGATE_PAY_WC_FILE )" ) && false !== strpos( $boot_src2, "plugins_url( 'assets/kasgate-checkout-badge.js', KASGATE_PAY_WC_FILE )" ) );
check( 'B4 hook registration guarded when add_action is missing', false !== strpos( $boot_src2, "if ( function_exists( 'add_action' ) ) {" ) );

// --- B2: checkout copy mentions KAS, USDC, and USDT with clean punctuation -----------------
$form_desc  = (string) ( $gateway->form_fields['description']['default'] ?? '' );
$form_title = (string) ( $gateway->form_fields['title']['default'] ?? '' );
check( 'B2 form title default is KasGate Pay', 'KasGate Pay' === $form_title );
$copy = array(
	'method_description'          => (string) $gateway->method_description,
	'default checkout description' => (string) $gateway->description,
	'form description default'    => $form_desc,
);
foreach ( $copy as $label => $text ) {
	foreach ( array( 'KAS', 'USDC', 'USDT' ) as $asset ) {
		check( "B2 {$label} mentions {$asset}", 1 === preg_match( '/\b' . $asset . '\b/', $text ) );
	}
	check( "B2 {$label} has zero hyphenated dashes", 0 === preg_match( '/[A-Za-z]-[A-Za-z]/', $text ) );
	check( "B2 {$label} has zero em or en dashes", false === strpos( $text, "\u{2014}" ) && false === strpos( $text, "\u{2013}" ) );
	check( "B2 {$label} has no version label", 0 === preg_match( '/\bv2\b/i', $text ) );
}
check( 'B2 constructor and form defaults use the same checkout description', $form_desc === (string) $gateway->description );
$boot_src = (string) file_get_contents( $plugin . '/kasgate-pay-for-woocommerce.php' );
check( 'B2 plugin header description mentions KAS, USDC, and USDT', 1 === preg_match( '/Description:.*\bKAS\b.*\bUSDC\b.*\bUSDT\b/', $boot_src ) );
check( 'B2 plugin header description has zero hyphenated dashes', 1 === preg_match( '/^ \* Description:\s*(.*)$/m', $boot_src, $hdr ) && 0 === preg_match( '/[A-Za-z]-[A-Za-z]/', $hdr[1] ) );


// WordPress.org readiness: non-custodial gateway does not declare automated WooCommerce refunds.
$gw_instance = new KasGate_Pay_WC_Gateway();
check( 'automated refunds are not declared', ! in_array( 'refunds', $gw_instance->supports, true ) );
check( 'products support is declared', in_array( 'products', $gw_instance->supports, true ) );
check( 'LICENSE file exists with GPLv2', is_file( dirname( __DIR__ ) . '/LICENSE' ) && false !== strpos( (string) file_get_contents( dirname( __DIR__ ) . '/LICENSE' ), 'GNU GENERAL PUBLIC LICENSE' ) );
$readme_txt = (string) file_get_contents( dirname( __DIR__ ) . '/readme.txt' );
check( 'readme.txt has External services section', false !== strpos( $readme_txt, '== External services ==' ) );
check( 'readme.txt discloses gw.kasgate.app and kasgate.app', false !== strpos( $readme_txt, 'gw.kasgate.app' ) && false !== strpos( $readme_txt, 'https://kasgate.app/legal/terms' ) && false !== strpos( $readme_txt, 'https://kasgate.app/legal/privacy' ) );

echo "\n{$passed} passed, {$failed} failed\n";
exit( $failed > 0 ? 1 : 0 );

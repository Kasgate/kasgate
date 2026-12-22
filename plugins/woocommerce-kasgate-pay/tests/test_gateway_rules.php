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

class WC_Payment_Gateway {}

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

$G = 'WC_Gateway_KasGate_Pay';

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
	check( "N1 {$file} blocks direct web access", false !== strpos( $code, "if ( ! defined( 'ABSPATH' ) && 'cli' !== PHP_SAPI ) {" ) );
}
$boot = (string) file_get_contents( $plugin . '/kasgate-pay-for-woocommerce.php' );
check( 'N2 no cart_checkout_blocks compatibility claim', false === strpos( $boot, 'cart_checkout_blocks' ) );
check( 'N2 HPOS compatibility kept', false !== strpos( $boot, "'custom_order_tables'" ) );

echo "\n{$passed} passed, {$failed} failed\n";
exit( $failed > 0 ? 1 : 0 );

<?php
/**
 * Standalone tests for the KasGate Pay for WooCommerce plugin (no WordPress required).
 *
 * Run: php plugins/woocommerce-kasgate-pay/tests/test_webhook_verifier.php
 *
 * Signature vectors are produced by the KasGate Gateway's own signer when Python 3 is available
 * (apps/gateway/app/webhooks.py compute_signature / signature_header), so the plugin is checked
 * against the live gateway scheme rather than a copy of it.
 *
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

if ( ! defined( 'ABSPATH' ) ) {
	define( 'ABSPATH', __DIR__ . '/' );
}

require_once dirname( __DIR__ ) . '/includes/class-kasgate-webhook-verifier.php';

if ( ! function_exists( 'wp_parse_url' ) ) {
	function wp_parse_url( $url, $component = -1 ) {
		return parse_url( $url, $component );
	}
}
require_once dirname( __DIR__ ) . '/includes/class-kasgate-api-client.php';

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

/** Canonical JSON like the gateway: sorted keys, compact separators. */
function canonical( array $payload ): string {
	ksort( $payload );
	foreach ( $payload as $k => $v ) {
		if ( is_array( $v ) && ! array_is_list( $v ) ) {
			$payload[ $k ] = json_decode( canonical( $v ), true );
			// Keep nested object key order canonical.
			$nested = $v;
			ksort( $nested );
			$payload[ $k ] = $nested;
		}
	}
	return json_encode( $payload, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE | JSON_FORCE_OBJECT );
}

$signer_source = 'formula';

/** Ask the gateway signer for a header (tests/gateway_sign.py), or fall back to the documented formula. */
function gateway_sign( string $secret, int $t, string $body, string $previous = '' ): string {
	global $signer_source;
	$fallback = static function () use ( $secret, $t, $body, $previous ): string {
		$parts = array( 't=' . $t, 'v1=' . hash_hmac( 'sha256', $t . '.' . $body, $secret ) );
		if ( '' !== $previous ) {
			$parts[] = 'v1=' . hash_hmac( 'sha256', $t . '.' . $body, $previous );
		}
		return implode( ',', $parts );
	};
	if ( null === shell_exec_path( 'python3' ) || ! function_exists( 'proc_open' ) ) {
		return $fallback();
	}
	$env = array(
		'KG_SECRET'   => $secret,
		'KG_T'        => (string) $t,
		'KG_BODY_B64' => base64_encode( $body ),
		'KG_PREV'     => $previous,
	);
	$descriptors = array( 0 => array( 'pipe', 'r' ), 1 => array( 'pipe', 'w' ), 2 => array( 'pipe', 'w' ) );
	$proc        = proc_open( array( 'python3', __DIR__ . '/gateway_sign.py' ), $descriptors, $pipes, __DIR__, array_merge( getenv(), $env ) );
	if ( ! is_resource( $proc ) ) {
		return $fallback();
	}
	fclose( $pipes[0] );
	$out = trim( (string) stream_get_contents( $pipes[1] ) );
	fclose( $pipes[1] );
	fclose( $pipes[2] );
	proc_close( $proc );
	$parts = explode( ' ', $out, 2 );
	if ( 2 !== count( $parts ) || ! in_array( $parts[0], array( 'gateway', 'formula' ), true ) ) {
		return $fallback();
	}
	$signer_source = $parts[0];
	return $parts[1];
}

function shell_exec_path( string $bin ): ?string {
	$paths = explode( PATH_SEPARATOR, (string) getenv( 'PATH' ) );
	foreach ( $paths as $p ) {
		if ( is_file( $p . '/' . $bin ) && is_executable( $p . '/' . $bin ) ) {
			return $p . '/' . $bin;
		}
	}
	return null;
}

function envelope( string $type, array $data, string $network = 'kaspa:testnet-10', ?string $id = null ): array {
	return array(
		'id'          => $id ?? 'evt_' . substr( hash( 'sha256', $type . json_encode( $data ) ), 0, 32 ),
		'type'        => $type,
		'api_version' => '2.12',
		'created_at'  => '2026-12-22T10:00:00+00:00',
		'merchant_id' => '3f0c6a52-8d0e-4c55-9a51-0f3d5a8f2b11',
		'network'     => $network,
		'livemode'    => 'kaspa:mainnet' === $network,
		'data'        => $data,
	);
}

function order_data( string $slug = 'wc-1042-a1b2c3d4e5f6' ): array {
	return array(
		'session_id'            => 'pay_' . str_repeat( 'ab', 16 ),
		'order_id'              => 'link-' . $slug,
		'invoice_id'            => null,
		'network'               => 'kaspa:testnet-10',
		'status'                => 'settled',
		'reconciliation_status' => 'kas_confirmed',
		'rail'                  => 'kas:kaspa',
		'demo'                  => false,
		'merchant_authenticated' => false,
		'amount_usd'            => '49.99',
		'kas_amount'            => '401.12345678',
		'kas_tx_id'             => str_repeat( 'cd', 32 ),
		'settlement_tx_hash'    => null,
		'receipt_id'            => 'rcpt_x',
	);
}

function headers_for( string $sig, int $t, string $type, string $id, string $network = 'kaspa:testnet-10' ): array {
	return array(
		'HTTP_X_KASGATE_SIGNATURE'  => $sig,
		'HTTP_X_KASGATE_TIMESTAMP'  => (string) $t,
		'HTTP_X_KASGATE_EVENT_ID'   => $id,
		'HTTP_X_KASGATE_EVENT_TYPE' => $type,
		'HTTP_X_KASGATE_DELIVERY_ID' => '6f1c2d3e-4a5b-4c6d-8e7f-9a0b1c2d3e4f',
		'HTTP_X_KASGATE_NETWORK'    => $network,
		'CONTENT_TYPE'              => 'application/json',
	);
}

$secret = 'whsec_' . 'TestSecret0123456789abcdefghijklmnopqrstu';
$now    = 1798000000;

// --- signature scheme -------------------------------------------------------------------
$body = canonical( envelope( 'payment.confirmed', order_data() ) );
$sig  = gateway_sign( $secret, $now, $body );
check( 'gateway signer produced a header', is_string( $sig ) && 1 === preg_match( '/^t=\d+,v1=[0-9a-f]{64}$/', (string) $sig ) );
check( 'plugin HMAC equals gateway signature', 'v1=' . KasGate_Pay_Webhook_Verifier::compute_signature( $secret, $now, $body ) === substr( (string) $sig, strlen( 't=' . $now . ',' ) ) );
check( 'valid signature accepted', KasGate_Pay_Webhook_Verifier::verify_signature( $secret, (string) $sig, $body, $now ) );
check( 'tampered body rejected', ! KasGate_Pay_Webhook_Verifier::verify_signature( $secret, (string) $sig, $body . ' ', $now ) );
check( 'wrong secret rejected', ! KasGate_Pay_Webhook_Verifier::verify_signature( $secret . 'x', (string) $sig, $body, $now ) );
check( 'missing header rejected', ! KasGate_Pay_Webhook_Verifier::verify_signature( $secret, '', $body, $now ) );
check( 'empty secret rejected', ! KasGate_Pay_Webhook_Verifier::verify_signature( '', (string) $sig, $body, $now ) );
check( 'header without t rejected', ! KasGate_Pay_Webhook_Verifier::verify_signature( $secret, substr( (string) $sig, strpos( (string) $sig, ',' ) + 1 ), $body, $now ) );
check( 'header without v1 rejected', ! KasGate_Pay_Webhook_Verifier::verify_signature( $secret, 't=' . $now, $body, $now ) );

// Replay window.
check( 'timestamp 300 s old accepted', KasGate_Pay_Webhook_Verifier::verify_signature( $secret, (string) gateway_sign( $secret, $now - 300, $body ), $body, $now ) );
check( 'timestamp 301 s old rejected', ! KasGate_Pay_Webhook_Verifier::verify_signature( $secret, (string) gateway_sign( $secret, $now - 301, $body ), $body, $now ) );
check( 'timestamp 300 s in future accepted', KasGate_Pay_Webhook_Verifier::verify_signature( $secret, (string) gateway_sign( $secret, $now + 300, $body ), $body, $now ) );
check( 'timestamp 301 s in future rejected', ! KasGate_Pay_Webhook_Verifier::verify_signature( $secret, (string) gateway_sign( $secret, $now + 301, $body ), $body, $now ) );
check( 'non-digit timestamp rejected', ! KasGate_Pay_Webhook_Verifier::verify_signature( $secret, 't=-' . $now . ',v1=' . KasGate_Pay_Webhook_Verifier::compute_signature( $secret, $now, $body ), $body, $now ) );
check( 'unicode digit timestamp rejected', ! KasGate_Pay_Webhook_Verifier::verify_signature( $secret, 't=١٧٩٨٠٠٠٠٠٠,v1=' . KasGate_Pay_Webhook_Verifier::compute_signature( $secret, $now, $body ), $body, $now ) );

// Secret rotation: gateway sends current and previous v1 values.
$prev    = 'whsec_previousSecretValue000000000000000000';
$rotated = (string) gateway_sign( $secret, $now, $body, $prev );
check( 'rotation header has two v1 values', 2 === substr_count( $rotated, 'v1=' ) );
check( 'rotation: current secret verifies', KasGate_Pay_Webhook_Verifier::verify_signature( $secret, $rotated, $body, $now ) );
check( 'rotation: previous secret verifies', KasGate_Pay_Webhook_Verifier::verify_signature( $prev, $rotated, $body, $now ) );
check( 'rotation: unrelated secret rejected', ! KasGate_Pay_Webhook_Verifier::verify_signature( 'whsec_other', $rotated, $body, $now ) );
$upper = preg_replace_callback( '/v1=([0-9a-f]+)/', static fn( $m ) => 'v1=' . strtoupper( $m[1] ), (string) $sig );
check( 'uppercase hex rejected (gateway emits lowercase)', ! KasGate_Pay_Webhook_Verifier::verify_signature( $secret, (string) $upper, $body, $now ) );

// --- full delivery verification ----------------------------------------------------------
$env  = envelope( 'payment.confirmed', order_data() );
$body = canonical( $env );
$sig  = (string) gateway_sign( $secret, $now, $body );
$h    = headers_for( $sig, $now, 'payment.confirmed', $env['id'] );
$r    = KasGate_Pay_Webhook_Verifier::verify( $secret, $h, $body, 'kaspa:testnet-10', $now );
check( 'full verification passes (' . $r['reason'] . ')', $r['ok'] && 'payment.confirmed' === $r['event']['type'] && '49.99' === $r['event']['data']['amount_usd'] );

$lower = array();
foreach ( $h as $k => $v ) {
	$lower[ strtolower( str_replace( '_', '-', substr( $k, 5 ) ) ) ] = $v;
}
check( 'plain header names accepted', KasGate_Pay_Webhook_Verifier::verify( $secret, $lower, $body, 'kaspa:testnet-10', $now )['ok'] );

$bad = $h;
$bad['HTTP_X_KASGATE_TIMESTAMP'] = (string) ( $now - 5 );
check( 'timestamp header mismatch rejected', 'timestamp_header_mismatch' === KasGate_Pay_Webhook_Verifier::verify( $secret, $bad, $body, 'kaspa:testnet-10', $now )['reason'] );

$bad = $h;
$bad['HTTP_X_KASGATE_EVENT_TYPE'] = 'payment.expired';
check( 'event type header mismatch rejected', 'event_type_header_mismatch' === KasGate_Pay_Webhook_Verifier::verify( $secret, $bad, $body, 'kaspa:testnet-10', $now )['reason'] );

$bad = $h;
unset( $bad['HTTP_X_KASGATE_SIGNATURE'] );
check( 'missing signature header rejected', 'missing_signature' === KasGate_Pay_Webhook_Verifier::verify( $secret, $bad, $body, 'kaspa:testnet-10', $now )['reason'] );

check( 'stale delivery rejected end-to-end', ! KasGate_Pay_Webhook_Verifier::verify( $secret, $h, $body, 'kaspa:testnet-10', $now + 301 )['ok'] );
check( 'testnet delivery rejected by mainnet store', 'network_mismatch' === KasGate_Pay_Webhook_Verifier::verify( $secret, $h, $body, 'kaspa:mainnet', $now )['reason'] );

$bad = $h;
unset( $bad['HTTP_X_KASGATE_NETWORK'] );
check( 'missing network header rejected when network enforced', 'network_mismatch' === KasGate_Pay_Webhook_Verifier::verify( $secret, $bad, $body, 'kaspa:testnet-10', $now )['reason'] );

$mn      = envelope( 'payment.confirmed', order_data(), 'kaspa:mainnet' );
$mn_body = canonical( $mn );
$mn_h    = headers_for( (string) gateway_sign( $secret, $now, $mn_body ), $now, 'payment.confirmed', $mn['id'], 'kaspa:mainnet' );
check( 'mainnet delivery accepted by mainnet store', KasGate_Pay_Webhook_Verifier::verify( $secret, $mn_h, $mn_body, 'kaspa:mainnet', $now )['ok'] );

$lie      = envelope( 'payment.confirmed', order_data(), 'kaspa:mainnet' );
$lie['livemode'] = false;
$lie_body = canonical( $lie );
$lie_h    = headers_for( (string) gateway_sign( $secret, $now, $lie_body ), $now, 'payment.confirmed', $lie['id'], 'kaspa:mainnet' );
check( 'livemode disagreeing with network rejected', 'network_mismatch' === KasGate_Pay_Webhook_Verifier::verify( $secret, $lie_h, $lie_body, 'kaspa:mainnet', $now )['reason'] );

// Event allowlist.
foreach ( array( 'payment.detected', 'payment.confirmed', 'settlement.completed', 'payment.expired', 'pay.kas_confirmed', 'pay.stablecoin_settled', 'pay.reconciled', 'pay.refund_created', 'pay.refund_completed', 'webhook.test' ) as $type ) {
	$e  = envelope( $type, order_data() );
	$b  = canonical( $e );
	$hh = headers_for( (string) gateway_sign( $secret, $now, $b ), $now, $type, $e['id'] );
	check( "allowlisted event {$type} accepted", KasGate_Pay_Webhook_Verifier::verify( $secret, $hh, $b, 'kaspa:testnet-10', $now )['ok'] );
}
foreach ( array( 'payment.settled', 'payment.refunded', 'prepaid.deposit', '' ) as $type ) {
	$e  = envelope( $type, order_data() );
	$b  = canonical( $e );
	$hh = headers_for( (string) gateway_sign( $secret, $now, $b ), $now, $type, $e['id'] );
	check( "non-allowlisted event '{$type}' rejected", 'unsupported_event_type' === KasGate_Pay_Webhook_Verifier::verify( $secret, $hh, $b, 'kaspa:testnet-10', $now )['reason'] );
}

$bad_json = '{"id":';
check( 'malformed JSON rejected', 'invalid_json' === KasGate_Pay_Webhook_Verifier::verify( $secret, headers_for( (string) gateway_sign( $secret, $now, $bad_json ), $now, 'x', 'y' ), $bad_json, null, $now )['reason'] );
check( 'oversized body rejected', 'invalid_body_size' === KasGate_Pay_Webhook_Verifier::verify( $secret, $h, str_repeat( 'a', KasGate_Pay_Webhook_Verifier::MAX_BODY_BYTES + 1 ), null, $now )['reason'] );

// --- API client URL guard ----------------------------------------------------------------
$ok_urls = array(
	'https://gw.kasgate.app'          => 'https://gw.kasgate.app',
	'https://gw-testnet.kasgate.app/' => 'https://gw-testnet.kasgate.app',
	'https://GW.KasGate.app:443'      => 'https://gw.kasgate.app',
	'https://gateway.example.com:8443/kasgate/' => 'https://gateway.example.com:8443/kasgate',
	'https://8.8.8.8'                 => 'https://8.8.8.8',
);
foreach ( $ok_urls as $in => $want ) {
	check( "URL accepted: {$in}", $want === KasGate_Pay_Api_Client::normalize_https_base_url( $in ) );
}
$bad_urls = array(
	'http://gw.kasgate.app', 'ftp://gw.kasgate.app', 'gw.kasgate.app', '//gw.kasgate.app',
	'https://localhost', 'https://localhost:8443', 'https://127.0.0.1', 'https://127.1.2.3', 'https://10.0.0.5',
	'https://192.168.1.1', 'https://172.16.0.1', 'https://169.254.169.254', 'https://0.0.0.0', 'https://[::1]',
	'https://[fd00::1]', 'https://[fe80::1]', 'https://100.64.0.1', 'https://240.0.0.1',
	'https://kasgate.local', 'https://gateway.internal', 'https://intranet.corp', 'https://metadata.google.internal',
	'https://user:pass@gw.kasgate.app', 'https://gw.kasgate.app?x=1', 'https://gw.kasgate.app#f',
	'https://gw.kasgate.app/../admin', "https://gw.kasgate.app/a\nb", 'https://gw kasgate.app', '', 'https://singlelabel',
);
foreach ( $bad_urls as $in ) {
	check( 'URL rejected: ' . json_encode( $in ), null === KasGate_Pay_Api_Client::normalize_https_base_url( $in ) );
}

$threw = false;
try {
	new KasGate_Pay_Api_Client( 'http://gw.kasgate.app', 'kg_' . str_repeat( 'a', 32 ) );
} catch ( InvalidArgumentException $e ) {
	$threw = true;
}
check( 'client refuses http gateway', $threw );
$threw = false;
try {
	new KasGate_Pay_Api_Client( 'https://gw.kasgate.app', 'not-a-key' );
} catch ( InvalidArgumentException $e ) {
	$threw = true;
}
check( 'client refuses malformed API key', $threw );
$client = new KasGate_Pay_Api_Client( 'https://gw-testnet.kasgate.app', 'kg_' . str_repeat( 'a', 32 ) );
check( 'client accepts valid config', $client instanceof KasGate_Pay_Api_Client );
check( 'client refuses bad slug', 'invalid_slug' === $client->create_payment_link( 'Bad_Slug', 't', 'd', '10.00', 'KAS' )['error'] );
check( 'client refuses bad amount', 'invalid_amount' === $client->create_payment_link( 'wc-1-abcdefabcdef', 't', 'd', '10.5', 'KAS' )['error'] );
check( 'client refuses bad asset', 'unsupported_asset' === $client->create_payment_link( 'wc-1-abcdefabcdef', 't', 'd', '10.50', 'BTC' )['error'] );


// JSON list envelope is rejected without relying on PHP/WP 6.5 array_is_list().
$list_body = '[1,2,3]';
$list_hdrs = array( 'HTTP_X_KASGATE_SIGNATURE' => (string) gateway_sign( $secret, $now, $list_body ) );
$list_res  = KasGate_Pay_Webhook_Verifier::verify( $secret, $list_hdrs, $list_body, null, $now );
check( 'JSON list envelope rejected as invalid_envelope', ! $list_res['ok'] && 'invalid_envelope' === $list_res['reason'] );

echo "\n{$passed} passed, {$failed} failed (signer: {$signer_source})\n";
exit( $failed > 0 ? 1 : 0 );

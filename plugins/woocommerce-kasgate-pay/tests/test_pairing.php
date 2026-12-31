<?php
/**
 * Standalone tests for guided store setup pairing. No WordPress or WooCommerce required.
 *
 * Run: php plugins/woocommerce-kasgate-pay/tests/test_pairing.php
 *
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

define( 'ABSPATH', __DIR__ . '/' );

$GLOBALS['kg_transients'] = array();
$GLOBALS['kg_options']    = array();

function set_transient( string $key, $value, int $ttl = 0 ): bool {
	$GLOBALS['kg_transients'][ $key ] = $value;
	return true;
}

function get_transient( string $key ) {
	return $GLOBALS['kg_transients'][ $key ] ?? false;
}

function delete_transient( string $key ): bool {
	unset( $GLOBALS['kg_transients'][ $key ] );
	return true;
}

function get_option( string $key, $default = false ) {
	return $GLOBALS['kg_options'][ $key ] ?? $default;
}

function update_option( string $key, $value ): bool {
	$GLOBALS['kg_options'][ $key ] = $value;
	return true;
}

function wp_unslash( $value ) {
	return $value;
}

require_once dirname( __DIR__ ) . '/includes/class-kasgate-pairing.php';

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

$nonce_counter = 0;

function signed( string $key, array $payload, int $ts, ?string $nonce = null ): array {
	global $nonce_counter;
	if ( null === $nonce ) {
		$nonce_counter++;
		$nonce = 'nonce' . str_pad( (string) $nonce_counter, 16, '0', STR_PAD_LEFT );
	}
	$raw = json_encode( $payload );
	return array( $raw, (string) $ts, hash_hmac( 'sha256', $ts . '.' . $nonce . '.' . $raw, $key ), $nonce );
}

$P   = 'KasGate_Pay_Pairing';
$sid = '0b9a3c1e-6d2f-4a55-9c1e-2f3a4b5c6d7e';
$now = time();

$code = $P::generate_code();
check( 'pairing code is 64 hex chars (32 random bytes)', 1 === preg_match( '/^[0-9a-f]{64}$/', $code ) );
check( 'only the hash of the code is stored', $code !== ( get_transient( 'kasgate_pay_pair_token' )['hash'] ?? '' ) && hash( 'sha256', $code ) === get_transient( 'kasgate_pay_pair_token' )['hash'] );

[ $raw, $ts, $sig, $nonce ] = signed( $code, array( 'action' => 'pair', 'session_id' => $sid, 'pairing_code' => $code ), $now - 301 );
check( 'timestamp outside 300 seconds is rejected', 403 === $P::process( $raw, $ts, $sig, $now, $nonce )['status'] );

[ $raw, $ts, $sig, $nonce ] = signed( 'wrong-key', array( 'action' => 'pair', 'session_id' => $sid, 'pairing_code' => $code ), $now );
check( 'bad signature is rejected', 403 === $P::process( $raw, $ts, $sig, $now, $nonce )['status'] );

[ $raw, $ts, $sig, $nonce ] = signed( $code, array( 'action' => 'pair', 'session_id' => $sid, 'pairing_code' => $code ), $now );
$res = $P::process( $raw, $ts, $sig, $now, $nonce );
check( 'valid pair succeeds', 200 === $res['status'] && true === $res['body']['ok'] );
$secret = (string) ( $res['body']['session_secret'] ?? '' );
check( 'session secret issued', 64 === strlen( $secret ) );
check( 'pairing code consumed', false === get_transient( 'kasgate_pay_pair_token' ) );
check( 'replay of the same pair request fails', 403 === $P::process( $raw, $ts, $sig, $now, $nonce )['status'] );

$GLOBALS['kg_options']['woocommerce_kasgate_pay_settings'] = array( 'enabled' => 'no', 'network' => 'mainnet', 'title' => 'KasGate Pay' );

[ $raw, $ts, $sig, $nonce ] = signed( $secret, array( 'action' => 'apply', 'session_id' => $sid, 'settings' => array( 'siteurl' => 'https://evil.example' ) ), $now );
check( 'apply rejects keys outside the allowlist', 'setting_not_allowed' === ( $P::process( $raw, $ts, $sig, $now, $nonce )['body']['error'] ?? '' ) );

[ $raw, $ts, $sig, $nonce ] = signed( $secret, array( 'action' => 'apply', 'session_id' => $sid, 'settings' => array( 'network' => 'mainnet' ) ), $now );
check( 'apply refuses to switch to mainnet', 'testnet_required' === ( $P::process( $raw, $ts, $sig, $now, $nonce )['body']['error'] ?? '' ) );

[ $raw, $ts, $sig, $nonce ] = signed( $secret, array( 'action' => 'apply', 'session_id' => '11111111-1111-4111-8111-111111111111', 'settings' => array( 'network' => 'testnet' ) ), $now );
check( 'another session id is rejected', 403 === $P::process( $raw, $ts, $sig, $now, $nonce )['status'] );

[ $raw, $ts, $sig, $nonce ] = signed( $code, array( 'action' => 'apply', 'session_id' => $sid, 'settings' => array( 'network' => 'testnet' ) ), $now );
check( 'the pairing code cannot sign apply', 403 === $P::process( $raw, $ts, $sig, $now, $nonce )['status'] );

[ $raw, $ts, $sig, $nonce ] = signed( $secret, array( 'action' => 'apply', 'session_id' => $sid, 'settings' => array( 'enabled' => 'yes', 'network' => 'testnet', 'webhook_secret' => 'whsec_abc' ) ), $now );
$res = $P::process( $raw, $ts, $sig, $now, $nonce );
$opt = get_option( 'woocommerce_kasgate_pay_settings' );
check( 'apply writes allowlisted settings only', 200 === $res['status'] && 'yes' === $opt['enabled'] && 'testnet' === $opt['network'] && 'KasGate Pay' === $opt['title'] );

[ $raw, $ts, $sig, $nonce ] = signed( $secret, array( 'action' => 'rollback', 'session_id' => $sid ), $now );
$res = $P::process( $raw, $ts, $sig, $now, $nonce );
$opt = get_option( 'woocommerce_kasgate_pay_settings' );
check( 'rollback restores the snapshot', 200 === $res['status'] && 'no' === $opt['enabled'] && 'mainnet' === $opt['network'] );
check( 'rollback revokes the session key', false === get_transient( 'kasgate_pay_pair_session' ) );

[ $raw, $ts, $sig, $nonce ] = signed( $secret, array( 'action' => 'apply', 'session_id' => $sid, 'settings' => array( 'network' => 'testnet' ) ), $now );
check( 'revoked session key cannot apply', 403 === $P::process( $raw, $ts, $sig, $now, $nonce )['status'] );

$code = $P::generate_code();
$GLOBALS['kg_transients']['kasgate_pay_pair_token']['expires_at'] = $now - 1;
[ $raw, $ts, $sig, $nonce ] = signed( $code, array( 'action' => 'pair', 'session_id' => $sid, 'pairing_code' => $code ), $now );
check( 'expired pairing code is rejected', 403 === $P::process( $raw, $ts, $sig, $now, $nonce )['status'] );


// Nonce replay protection.
$GLOBALS['kg_transients'] = array();
$code = $P::generate_code();
[ $raw, $ts, $sig, $nonce ] = signed( $code, array( 'action' => 'pair', 'session_id' => $sid, 'pairing_code' => $code ), $now, 'fixednonce0000001' );
check( 'missing nonce is rejected', 403 === $P::process( $raw, $ts, hash_hmac( 'sha256', $ts . '.' . $raw, $code ), $now, '' )['status'] );
$res = $P::process( $raw, $ts, $sig, $now, $nonce );
check( 'pair with nonce succeeds', 200 === $res['status'] );
$secret = (string) ( $res['body']['session_secret'] ?? '' );
[ $raw, $ts, $sig, $nonce ] = signed( $secret, array( 'action' => 'apply', 'session_id' => $sid, 'settings' => array( 'network' => 'testnet' ) ), $now, 'applynonce00000001' );
check( 'apply with fresh nonce succeeds', 200 === $P::process( $raw, $ts, $sig, $now, $nonce )['status'] );
check( 'replayed nonce is rejected', 'nonce_replayed' === ( $P::process( $raw, $ts, $sig, $now, $nonce )['body']['error'] ?? '' ) );
[ $raw, $ts, $sig, $nonce ] = signed( $secret, array( 'action' => 'rollback', 'session_id' => $sid ), $now, 'applynonce00000001' );
check( 'nonce reused across actions is rejected', 'nonce_replayed' === ( $P::process( $raw, $ts, $sig, $now, $nonce )['body']['error'] ?? '' ) );


// Legacy transient migration: read old, write new, delete old.
$GLOBALS['kg_transients'] = array(
	'kasgate_pair_token'   => array( 'hash' => 'legacy_hash', 'expires_at' => $now + 600 ),
	'kasgate_pair_session' => array( 'session_id' => 'legacy_sid', 'expires_at' => $now + 1200 ),
);
KasGate_Pay_Pairing::migrate_legacy_transients();
check( 'legacy pairing code migrated to kasgate_pay_pair_token', 'legacy_hash' === ( get_transient( 'kasgate_pay_pair_token' )['hash'] ?? '' ) );
check( 'legacy pairing code deleted', false === get_transient( 'kasgate_pair_token' ) );
check( 'legacy pairing session migrated to kasgate_pay_pair_session', 'legacy_sid' === ( get_transient( 'kasgate_pay_pair_session' )['session_id'] ?? '' ) );
check( 'legacy pairing session deleted', false === get_transient( 'kasgate_pair_session' ) );

// Migration does not overwrite an existing new transient.
$GLOBALS['kg_transients'] = array(
	'kasgate_pair_token'     => array( 'hash' => 'old_hash', 'expires_at' => $now + 600 ),
	'kasgate_pay_pair_token' => array( 'hash' => 'new_hash', 'expires_at' => $now + 600 ),
);
KasGate_Pay_Pairing::migrate_legacy_transients();
check( 'existing new transient preserved during migration', 'new_hash' === ( get_transient( 'kasgate_pay_pair_token' )['hash'] ?? '' ) );
check( 'legacy transient still cleaned up', false === get_transient( 'kasgate_pair_token' ) );

echo "\n{$passed} passed, {$failed} failed\n";
exit( $failed > 0 ? 1 : 0 );

<?php
/**
 * Guided store setup pairing for KasGate Pay for WooCommerce.
 *
 * A store admin generates a one time pairing code (valid 15 minutes). Only its SHA-256 hash is stored.
 * KasGate exchanges the code once through POST /?wc-api=kasgate_pair (action "pair"), signed with
 * HMAC-SHA256 keyed by the pairing code over "<timestamp>.<raw body>". The exchange deletes the code and
 * issues a session scoped key (valid 60 minutes) that can only read, change, or restore the
 * woocommerce_kasgate_pay_settings option. No WooCommerce REST API keys are used.
 *
 * @package KasGate_Pay_For_WooCommerce
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

/**
 * Pairing handshake and scoped settings writer.
 */
class KasGate_Pay_Pairing {

	public const OPTION_NAME       = 'woocommerce_kasgate_pay_settings';
	public const CODE_TRANSIENT           = 'kasgate_pay_pair_token';
	public const SESSION_TRANSIENT        = 'kasgate_pay_pair_session';
	public const LEGACY_CODE_TRANSIENT    = 'kasgate_pair_token';
	public const LEGACY_SESSION_TRANSIENT = 'kasgate_pair_session';
	public const CODE_TTL          = 900;
	public const SESSION_TTL       = 3600;
	public const REPLAY_WINDOW     = 300;
	public const MAX_BODY_BYTES    = 16384;
	public const NONCE_ACTION      = 'kasgate_pay_generate_pairing_code';
	public const ADMIN_ACTION      = 'kasgate_pay_generate_pairing_code';

	/** Settings keys the pairing session may write. Nothing else in WordPress can be touched. */
	public const ALLOWED_KEYS = array( 'enabled', 'network', 'gateway_url', 'checkout_url', 'merchant_api_key', 'webhook_secret', 'settlement_asset' );

	/**
	 * Register hooks.
	 */
	public static function register(): void {
		add_action( 'woocommerce_api_kasgate_pair', array( __CLASS__, 'handle_request' ) );
		add_action( 'woocommerce_api_kasgate_pay_pair', array( __CLASS__, 'handle_request' ) );
		add_action( 'admin_post_' . self::ADMIN_ACTION, array( __CLASS__, 'handle_generate' ) );
		add_action( 'woocommerce_settings_checkout', array( __CLASS__, 'render_admin_panel' ) );
	}

/**
	 * Safely migrate legacy pairing transients to the kasgate_pay_ prefix.
	 */
	public static function migrate_legacy_transients(): void {
		$migrations = array(
			self::LEGACY_CODE_TRANSIENT    => array( self::CODE_TRANSIENT, self::CODE_TTL ),
			self::LEGACY_SESSION_TRANSIENT => array( self::SESSION_TRANSIENT, self::SESSION_TTL ),
		);
		foreach ( $migrations as $old_key => $target ) {
			$old_value = get_transient( $old_key );
			if ( false !== $old_value ) {
				if ( false === get_transient( $target[0] ) ) {
					set_transient( $target[0], $old_value, $target[1] );
				}
				delete_transient( $old_key );
			}
		}
	}

	/**
	 * True when the current user may manage the store.
	 */
	public static function current_user_can_manage(): bool {
		return current_user_can( 'manage_woocommerce' ) || current_user_can( 'manage_options' );
	}

	/**
	 * Create a new pairing code. Returns the plain code, which is shown once and never stored.
	 */
	public static function generate_code(): string {
		$code = bin2hex( random_bytes( 32 ) );
		set_transient(
			self::CODE_TRANSIENT,
			array(
				'hash'       => hash( 'sha256', $code ),
				'expires_at' => time() + self::CODE_TTL,
			),
			self::CODE_TTL
		);
		return $code;
	}

	/**
	 * Admin post handler behind the "Generate 15 minute Pairing Code" button.
	 */
	public static function handle_generate(): void {
		if ( ! self::current_user_can_manage() ) {
			wp_die( esc_html__( 'You are not allowed to generate a KasGate pairing code.', 'kasgate-pay-for-woocommerce' ), '', array( 'response' => 403 ) );
		}
		check_admin_referer( self::NONCE_ACTION );
		$code = self::generate_code();
		set_transient( 'kasgate_pay_pair_display_' . get_current_user_id(), $code, 300 );
		wp_safe_redirect( admin_url( 'admin.php?page=wc-settings&tab=checkout&section=kasgate_pay&kasgate_pay_pairing=1' ) );
		exit;
	}

	/**
	 * Render the pairing panel on the KasGate Pay settings screen.
	 *
	 * @param mixed $gateway Current gateway, unused.
	 */
	public static function render_admin_panel( $gateway = null ): void {
		unset( $gateway );
		if ( ! self::current_user_can_manage() ) {
			return;
		}
		// phpcs:ignore WordPress.Security.NonceVerification.Recommended -- read only display flag.
		$section = isset( $_GET['section'] ) ? sanitize_key( wp_unslash( (string) $_GET['section'] ) ) : '';
		if ( 'kasgate_pay' !== $section ) {
			return;
		}
		$display_key = 'kasgate_pay_pair_display_' . get_current_user_id();
		$code        = get_transient( $display_key );
		echo '<div class="kasgate-pay-pairing-panel">';
		echo '<h3>' . esc_html__( 'Guided store setup', 'kasgate-pay-for-woocommerce' ) . '</h3>';
		if ( is_string( $code ) && '' !== $code ) {
			delete_transient( $display_key );
			echo '<p>' . esc_html__( 'Your one time pairing code is shown below. It expires in 15 minutes and works only once. Paste it into guided store setup in your KasGate dashboard.', 'kasgate-pay-for-woocommerce' ) . '</p>';
			echo '<p><code class="kasgate-pay-pairing-code">' . esc_html( $code ) . '</code></p>';
		} else {
			echo '<p>' . esc_html__( 'Generate a pairing code to let guided store setup in your KasGate dashboard configure KasGate Pay on this store. The code only allows changes to the KasGate Pay settings.', 'kasgate-pay-for-woocommerce' ) . '</p>';
		}
		echo '<form method="post" action="' . esc_url( admin_url( 'admin-post.php' ) ) . '">';
		echo '<input type="hidden" name="action" value="' . esc_attr( self::ADMIN_ACTION ) . '" />';
		wp_nonce_field( self::NONCE_ACTION );
		echo '<button type="submit" class="button button-secondary">' . esc_html__( 'Generate 15 minute Pairing Code', 'kasgate-pay-for-woocommerce' ) . '</button>';
		echo '</form></div>';
	}

	/**
	 * Send a JSON response and stop.
	 *
	 * @param int                  $status HTTP status.
	 * @param array<string, mixed> $body   Response body.
	 */
	public static function respond( int $status, array $body ): void {
		if ( ! headers_sent() ) {
			status_header( $status );
			header( 'Content-Type: application/json; charset=utf-8' );
			header( 'Cache-Control: no-store' );
		}
		echo wp_json_encode( $body ); // phpcs:ignore WordPress.Security.EscapeOutput.OutputNotEscaped
		exit;
	}

	/**
	 * Read a request header.
	 */
	public static function header( string $name ): string {
		$key = 'HTTP_' . strtoupper( str_replace( '-', '_', $name ) );
		// phpcs:ignore WordPress.Security.ValidatedSanitizedInput -- compared in constant time, never echoed.
		return isset( $_SERVER[ $key ] ) ? trim( (string) wp_unslash( $_SERVER[ $key ] ) ) : '';
	}

	/**
	 * Endpoint: GET returns a detection marker, POST runs a signed pairing action.
	 */
	public static function handle_request(): void {
		$method = isset( $_SERVER['REQUEST_METHOD'] ) ? strtoupper( sanitize_text_field( wp_unslash( $_SERVER['REQUEST_METHOD'] ) ) ) : 'GET';
		if ( 'GET' === $method ) {
			self::respond(
				200,
				array(
					'plugin'  => 'kasgate-pay-for-woocommerce',
					'pairing' => true,
					'version' => defined( 'KASGATE_PAY_WC_VERSION' ) ? KASGATE_PAY_WC_VERSION : '',
				)
			);
		}
		if ( 'POST' !== $method ) {
			self::respond( 405, array( 'ok' => false, 'error' => 'method_not_allowed' ) );
		}
		$raw = (string) file_get_contents( 'php://input', false, null, 0, self::MAX_BODY_BYTES + 1 );
		if ( strlen( $raw ) > self::MAX_BODY_BYTES ) {
			self::respond( 413, array( 'ok' => false, 'error' => 'body_too_large' ) );
		}
		$result = self::process(
			$raw,
			self::header( 'X-KasGate-Pair-Timestamp' ),
			self::header( 'X-KasGate-Pair-Signature' ),
			time(),
			self::header( 'X-KasGate-Pair-Nonce' )
		);
		self::respond( $result['status'], $result['body'] );
	}

	/**
	 * Verify the timestamp and HMAC signature with the given key.
	 */
	public static function verify_signature( string $key, string $timestamp, string $signature, string $raw, int $now, string $nonce = '' ): bool {
		if ( '' === $key || 1 !== preg_match( '/^[0-9]{1,12}$/', $timestamp ) || 1 !== preg_match( '/^[0-9a-f]{64}$/', $signature ) ) {
			return false;
		}
		if ( 1 !== preg_match( '/^[A-Za-z0-9]{16,64}$/', $nonce ) ) {
			return false;
		}
		if ( abs( $now - (int) $timestamp ) > self::REPLAY_WINDOW ) {
			return false;
		}
		$expected = hash_hmac( 'sha256', $timestamp . '.' . $nonce . '.' . $raw, $key );
		return hash_equals( $expected, $signature );
	}

	/**
	 * Current KasGate Pay settings.
	 *
	 * @return array<string, mixed>
	 */
	public static function read_settings(): array {
		$settings = get_option( self::OPTION_NAME, array() );
		return is_array( $settings ) ? $settings : array();
	}

	/**
	 * Whether HPOS is enabled, when WooCommerce exposes it.
	 */
	public static function hpos_enabled(): ?bool {
		if ( class_exists( '\Automattic\WooCommerce\Utilities\OrderUtil' ) && method_exists( '\Automattic\WooCommerce\Utilities\OrderUtil', 'custom_orders_table_usage_is_enabled' ) ) {
			return (bool) \Automattic\WooCommerce\Utilities\OrderUtil::custom_orders_table_usage_is_enabled();
		}
		return null;
	}

	/**
	 * Validate one settings value. Returns the clean value or null when invalid.
	 *
	 * @param mixed $value Posted value.
	 */
	public static function clean_value( string $key, $value ): ?string {
		if ( ! is_string( $value ) ) {
			return null;
		}
		$value = trim( $value );
		switch ( $key ) {
			case 'enabled':
				return in_array( $value, array( 'yes', 'no' ), true ) ? $value : null;
			case 'network':
				return in_array( $value, array( 'testnet', 'mainnet' ), true ) ? $value : null;
			case 'settlement_asset':
				return in_array( $value, array( 'KAS', 'USDC', 'USDT' ), true ) ? $value : null;
			case 'gateway_url':
			case 'checkout_url':
				if ( '' === $value ) {
					return '';
				}
				if ( strlen( $value ) > 300 || 1 !== preg_match( '#^https://[^\s/]+#i', $value ) ) {
					return null;
				}
				return $value;
			case 'merchant_api_key':
			case 'webhook_secret':
				if ( strlen( $value ) > 256 || 1 === preg_match( '/[\s\x00-\x1f\x7f]/', $value ) ) {
					return null;
				}
				return $value;
		}
		return null;
	}

	/**
	 * Process a signed request. Pure logic apart from WordPress option and transient helpers.
	 *
	 * @return array{status: int, body: array<string, mixed>}
	 */
	/**
	 * Record a nonce once. Returns false when the nonce was already seen inside the replay window.
	 */
	public static function consume_nonce( string $nonce ): bool {
		$key = 'kasgate_pay_pair_nonce_' . hash( 'sha256', $nonce );
		if ( false !== get_transient( $key ) ) {
			return false;
		}
		set_transient( $key, 1, self::REPLAY_WINDOW + 30 );
		return true;
	}

	public static function process( string $raw, string $timestamp, string $signature, int $now, string $nonce = '' ): array {
		$data = json_decode( $raw, true );
		if ( ! is_array( $data ) || ! isset( $data['action'] ) || ! is_string( $data['action'] ) ) {
			return array( 'status' => 400, 'body' => array( 'ok' => false, 'error' => 'invalid_request' ) );
		}
		$action     = $data['action'];
		$session_id = isset( $data['session_id'] ) && is_string( $data['session_id'] ) ? $data['session_id'] : '';
		if ( 1 !== preg_match( '/^[0-9a-fA-F-]{36}$/', $session_id ) ) {
			return array( 'status' => 400, 'body' => array( 'ok' => false, 'error' => 'invalid_session' ) );
		}

		if ( 'pair' === $action ) {
			$code   = isset( $data['pairing_code'] ) && is_string( $data['pairing_code'] ) ? trim( $data['pairing_code'] ) : '';
			$stored = get_transient( self::CODE_TRANSIENT );
			if ( '' === $code || ! is_array( $stored ) || empty( $stored['hash'] ) || (int) ( $stored['expires_at'] ?? 0 ) < $now ) {
				return array( 'status' => 403, 'body' => array( 'ok' => false, 'error' => 'pairing_code_invalid' ) );
			}
			if ( ! hash_equals( (string) $stored['hash'], hash( 'sha256', $code ) ) || ! self::verify_signature( $code, $timestamp, $signature, $raw, $now, $nonce ) ) {
				return array( 'status' => 403, 'body' => array( 'ok' => false, 'error' => 'pairing_code_invalid' ) );
			}
			if ( ! self::consume_nonce( $nonce ) ) {
				return array( 'status' => 403, 'body' => array( 'ok' => false, 'error' => 'nonce_replayed' ) );
			}
			// Single use: the first valid exchange removes the code.
			delete_transient( self::CODE_TRANSIENT );
			$secret = bin2hex( random_bytes( 32 ) );
			set_transient(
				self::SESSION_TRANSIENT,
				array(
					'session_id' => strtolower( $session_id ),
					'secret'     => $secret,
					'expires_at' => $now + self::SESSION_TTL,
					'snapshot'   => null,
				),
				self::SESSION_TTL
			);
			return array(
				'status' => 200,
				'body'   => array(
					'ok'             => true,
					'session_secret' => $secret,
					'expires_in'     => self::SESSION_TTL,
					'settings'       => self::read_settings(),
					'hpos_enabled'   => self::hpos_enabled(),
				),
			);
		}

		if ( ! in_array( $action, array( 'apply', 'rollback', 'complete', 'revoke' ), true ) ) {
			return array( 'status' => 400, 'body' => array( 'ok' => false, 'error' => 'unknown_action' ) );
		}
		$session = get_transient( self::SESSION_TRANSIENT );
		if ( ! is_array( $session ) || empty( $session['secret'] ) || (int) ( $session['expires_at'] ?? 0 ) < $now ) {
			return array( 'status' => 403, 'body' => array( 'ok' => false, 'error' => 'pairing_session_invalid' ) );
		}
		if ( ! hash_equals( (string) $session['session_id'], strtolower( $session_id ) ) || ! self::verify_signature( (string) $session['secret'], $timestamp, $signature, $raw, $now, $nonce ) ) {
			return array( 'status' => 403, 'body' => array( 'ok' => false, 'error' => 'pairing_session_invalid' ) );
		}
		if ( ! self::consume_nonce( $nonce ) ) {
			return array( 'status' => 403, 'body' => array( 'ok' => false, 'error' => 'nonce_replayed' ) );
		}

		if ( 'apply' === $action ) {
			$changes = isset( $data['settings'] ) && is_array( $data['settings'] ) ? $data['settings'] : null;
			if ( null === $changes ) {
				return array( 'status' => 400, 'body' => array( 'ok' => false, 'error' => 'invalid_settings' ) );
			}
			$clean = array();
			foreach ( $changes as $key => $value ) {
				if ( ! is_string( $key ) || ! in_array( $key, self::ALLOWED_KEYS, true ) ) {
					return array( 'status' => 400, 'body' => array( 'ok' => false, 'error' => 'setting_not_allowed' ) );
				}
				$cleaned = self::clean_value( $key, $value );
				if ( null === $cleaned ) {
					return array( 'status' => 400, 'body' => array( 'ok' => false, 'error' => 'invalid_setting_value' ) );
				}
				$clean[ $key ] = $cleaned;
			}
			if ( isset( $clean['network'] ) && 'testnet' !== $clean['network'] ) {
				return array( 'status' => 400, 'body' => array( 'ok' => false, 'error' => 'testnet_required' ) );
			}
			$before = self::read_settings();
			if ( null === $session['snapshot'] ) {
				$session['snapshot'] = $before;
				$remaining           = max( 1, (int) $session['expires_at'] - $now );
				set_transient( self::SESSION_TRANSIENT, $session, $remaining );
			}
			$after = array_merge( $before, $clean );
			update_option( self::OPTION_NAME, $after );
			return array( 'status' => 200, 'body' => array( 'ok' => true, 'before' => $before, 'after' => $after ) );
		}

		if ( 'rollback' === $action ) {
			if ( is_array( $session['snapshot'] ) ) {
				update_option( self::OPTION_NAME, $session['snapshot'] );
			}
			delete_transient( self::SESSION_TRANSIENT );
			return array( 'status' => 200, 'body' => array( 'ok' => true, 'settings' => self::read_settings() ) );
		}

		// complete or revoke: drop the session key.
		delete_transient( self::SESSION_TRANSIENT );
		return array( 'status' => 200, 'body' => array( 'ok' => true ) );
	}
}

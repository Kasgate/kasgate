<?php
/**
 * KasGate Pay webhook verifier (pure PHP, no WordPress dependency).
 *
 * KasGate Gateway signs every webhook delivery (apps/gateway/app/webhooks.py):
 *
 *   POST <merchant url>
 *   Content-Type: application/json
 *   X-KasGate-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>[,v1=<previous secret>]
 *   X-KasGate-Timestamp: <unix seconds>
 *   X-KasGate-Event-Id: evt_<32 hex>
 *   X-KasGate-Event-Type: <event type>
 *   X-KasGate-Delivery-Id: <uuid>
 *   X-KasGate-Network: kaspa:mainnet | kaspa:testnet-10
 *
 * The signed body is the canonical JSON envelope:
 *   {"id","type","api_version","created_at","merchant_id","network","livemode","data":{...}}
 *
 * @package KasGate_Pay_For_WooCommerce
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

if ( ! class_exists( 'KasGate_Pay_Webhook_Verifier' ) ) {

	/**
	 * Verifies HMAC-SHA256 signed KasGate webhook deliveries.
	 */
	final class KasGate_Pay_Webhook_Verifier {

		public const SIGNATURE_HEADER  = 'X-KasGate-Signature';
		public const TIMESTAMP_HEADER  = 'X-KasGate-Timestamp';
		public const EVENT_ID_HEADER   = 'X-KasGate-Event-Id';
		public const EVENT_TYPE_HEADER = 'X-KasGate-Event-Type';
		public const DELIVERY_HEADER   = 'X-KasGate-Delivery-Id';
		public const NETWORK_HEADER    = 'X-KasGate-Network';

		/** Replay window: reject deliveries whose timestamp is more than 300 s away from now (either direction). */
		public const TOLERANCE_SECONDS = 300;

		public const MAX_BODY_BYTES = 262144;

		public const NETWORK_MAINNET = 'kaspa:mainnet';
		public const NETWORK_TESTNET = 'kaspa:testnet-10';

		/** Pay v2 plain-language lifecycle events handled by the plugin. */
		public const PAY_EVENTS = array(
			'payment.detected',
			'payment.confirmed',
			'settlement.completed',
			'payment.expired',
		);

		/** Legacy pay.* events (same transitions, same payload shape) kept for backward compatibility. */
		public const LEGACY_PAY_EVENTS = array(
			'pay.kas_confirmed',
			'pay.stablecoin_settled',
			'pay.reconciled',
			'pay.refund_created',
			'pay.refund_completed',
		);

		/** Other signed KasGate events that are valid but not relevant to store orders. */
		public const OTHER_EVENTS = array( 'webhook.test' );

		/**
		 * Hex HMAC-SHA256 over "<timestamp>.<raw body>" keyed with the whole secret string.
		 */
		public static function compute_signature( string $secret, int $timestamp, string $body ): string {
			return hash_hmac( 'sha256', (string) $timestamp . '.' . $body, $secret );
		}

		/**
		 * Parse "t=<unix>,v1=<hex>[,v1=<hex>...]" into array( timestamp|null, list of v1 values ).
		 *
		 * @return array{0: int|null, 1: string[]}
		 */
		public static function parse_signature_header( string $header ): array {
			$timestamp  = null;
			$candidates = array();
			if ( strlen( $header ) > 1024 ) {
				return array( null, array() );
			}
			foreach ( explode( ',', $header ) as $part ) {
				$part = trim( $part );
				$pos  = strpos( $part, '=' );
				if ( false === $pos ) {
					continue;
				}
				$key   = substr( $part, 0, $pos );
				$value = substr( $part, $pos + 1 );
				if ( 't' === $key && 1 === preg_match( '/^[0-9]{1,12}$/D', $value ) ) {
					$timestamp = (int) $value;
				} elseif ( 'v1' === $key && 1 === preg_match( '/^[0-9a-f]{64}$/D', $value ) ) {
					$candidates[] = $value;
				}
			}
			return array( $timestamp, $candidates );
		}

		/**
		 * Verify signature and replay window over the raw request body.
		 *
		 * @param string   $secret           Webhook signing secret (whsec_...).
		 * @param string   $signature_header Value of X-KasGate-Signature.
		 * @param string   $body             Raw request body, byte for byte.
		 * @param int|null $now              Current unix time (defaults to time()).
		 * @param int      $tolerance        Allowed clock difference in seconds.
		 */
		public static function verify_signature( string $secret, string $signature_header, string $body, ?int $now = null, int $tolerance = self::TOLERANCE_SECONDS ): bool {
			if ( '' === $secret || '' === $signature_header ) {
				return false;
			}
			list( $timestamp, $candidates ) = self::parse_signature_header( $signature_header );
			if ( null === $timestamp || array() === $candidates ) {
				return false;
			}
			$current = null === $now ? time() : $now;
			if ( abs( $current - $timestamp ) > $tolerance ) {
				return false;
			}
			$expected = self::compute_signature( $secret, $timestamp, $body );
			$matched  = false;
			foreach ( $candidates as $candidate ) {
				// No early exit: every candidate is compared in constant time.
				if ( hash_equals( $expected, $candidate ) ) {
					$matched = true;
				}
			}
			return $matched;
		}

		/**
		 * Normalise request headers (PHP $_SERVER keys or plain names) to lower-case "x-kasgate-*" names.
		 *
		 * @param array<string, mixed> $headers Headers.
		 * @return array<string, string>
		 */
		public static function normalize_headers( array $headers ): array {
			$out = array();
			foreach ( $headers as $name => $value ) {
				if ( ! is_string( $name ) || ! is_scalar( $value ) ) {
					continue;
				}
				$name = strtolower( $name );
				if ( 0 === strpos( $name, 'http_' ) ) {
					$name = substr( $name, 5 );
				}
				$name         = str_replace( '_', '-', $name );
				$out[ $name ] = trim( (string) $value );
			}
			return $out;
		}

		/**
		 * Full verification of a delivery.
		 *
		 * @param string               $secret           Webhook signing secret.
		 * @param array<string, mixed> $headers          Request headers.
		 * @param string               $body             Raw request body.
		 * @param string|null          $expected_network Expected network ("kaspa:mainnet" / "kaspa:testnet-10") or null to skip.
		 * @param int|null             $now              Current unix time.
		 * @return array{ok: bool, reason: string, event: array<string, mixed>|null}
		 */
		public static function verify( string $secret, array $headers, string $body, ?string $expected_network = null, ?int $now = null ): array {
			$fail = static function ( string $reason ): array {
				return array(
					'ok'     => false,
					'reason' => $reason,
					'event'  => null,
				);
			};

			if ( '' === $secret ) {
				return $fail( 'missing_secret' );
			}
			if ( '' === $body || strlen( $body ) > self::MAX_BODY_BYTES ) {
				return $fail( 'invalid_body_size' );
			}

			$h         = self::normalize_headers( $headers );
			$signature = $h['x-kasgate-signature'] ?? '';
			if ( '' === $signature ) {
				return $fail( 'missing_signature' );
			}
			list( $signed_timestamp, ) = self::parse_signature_header( $signature );
			if ( ! self::verify_signature( $secret, $signature, $body, $now ) ) {
				return $fail( 'invalid_signature_or_timestamp' );
			}

			// X-KasGate-Timestamp repeats the signed "t"; a mismatch means the delivery was tampered with.
			if ( isset( $h['x-kasgate-timestamp'] ) && '' !== $h['x-kasgate-timestamp'] ) {
				if ( 1 !== preg_match( '/^[0-9]{1,12}$/D', $h['x-kasgate-timestamp'] ) || (int) $h['x-kasgate-timestamp'] !== $signed_timestamp ) {
					return $fail( 'timestamp_header_mismatch' );
				}
			}

			try {
				$event = json_decode( $body, true, 32, JSON_THROW_ON_ERROR );
			} catch ( \JsonException $e ) {
				return $fail( 'invalid_json' );
			}
			if ( ! is_array( $event ) || self::is_list_array( $event ) ) {
				return $fail( 'invalid_envelope' );
			}

			$id   = $event['id'] ?? null;
			$type = $event['type'] ?? null;
			if ( ! is_string( $id ) || 1 !== preg_match( '/^evt_[0-9a-f]{32}$/D', $id ) ) {
				return $fail( 'invalid_event_id' );
			}
			if ( ! is_string( $type ) || ! self::is_allowed_event( $type ) ) {
				return $fail( 'unsupported_event_type' );
			}
			if ( isset( $h['x-kasgate-event-type'] ) && '' !== $h['x-kasgate-event-type'] && ! hash_equals( $type, $h['x-kasgate-event-type'] ) ) {
				return $fail( 'event_type_header_mismatch' );
			}
			if ( isset( $h['x-kasgate-event-id'] ) && '' !== $h['x-kasgate-event-id'] && ! hash_equals( $id, $h['x-kasgate-event-id'] ) ) {
				return $fail( 'event_id_header_mismatch' );
			}
			if ( ! isset( $event['data'] ) || ! is_array( $event['data'] ) ) {
				return $fail( 'invalid_event_data' );
			}

			if ( null !== $expected_network ) {
				if ( ! self::network_matches( $event, $expected_network, $h['x-kasgate-network'] ?? null ) ) {
					return $fail( 'network_mismatch' );
				}
			}

			return array(
				'ok'     => true,
				'reason' => 'ok',
				'event'  => $event,
			);
		}

/**
		 * Check whether an array is a sequential list (compatible with WordPress 6.2+).
		 *
		 * @param array<mixed> $value Array to check.
		 */
		private static function is_list_array( array $value ): bool {
			if ( array() === $value ) {
				return true;
			}
			return array_keys( $value ) === range( 0, count( $value ) - 1 );
		}

		/**
		 * Event-type allowlist.
		 */
		public static function is_allowed_event( string $type ): bool {
			return in_array( $type, self::PAY_EVENTS, true )
				|| in_array( $type, self::LEGACY_PAY_EVENTS, true )
				|| in_array( $type, self::OTHER_EVENTS, true );
		}

		/**
		 * Cross-network replay protection: body network, livemode and the X-KasGate-Network header must all agree.
		 *
		 * @param array<string, mixed> $event          Decoded envelope.
		 * @param string               $expected       Expected network.
		 * @param string|null          $network_header X-KasGate-Network header value.
		 */
		public static function network_matches( array $event, string $expected, ?string $network_header ): bool {
			if ( self::NETWORK_MAINNET !== $expected && self::NETWORK_TESTNET !== $expected ) {
				return false;
			}
			if ( null === $network_header || ! hash_equals( $expected, $network_header ) ) {
				return false;
			}
			if ( ! isset( $event['network'] ) || ! is_string( $event['network'] ) || ! hash_equals( $expected, $event['network'] ) ) {
				return false;
			}
			$livemode = $event['livemode'] ?? null;
			return is_bool( $livemode ) && $livemode === ( self::NETWORK_MAINNET === $expected );
		}
	}
}

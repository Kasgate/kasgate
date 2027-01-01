<?php
/**
 * KasGate Pay API client (non-custodial).
 *
 * Talks to the KasGate Gateway over HTTPS with the merchant API key
 * ("Authorization: Bearer kg_<merchant API key>"). It never handles private keys,
 * seed phrases or funds: the plugin only creates single-use hosted payment links
 * (POST /v1/pay/links) that open an ordinary KasGate Pay checkout session, and reads
 * the merchant profile (GET /v1/merchants/me). Payments settle directly to the
 * merchant's own payout address on record with KasGate.
 *
 * @package KasGate_Pay_For_WooCommerce
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

if ( ! class_exists( 'KasGate_Pay_Api_Client' ) ) {

	/**
	 * Minimal HTTPS client for the KasGate Gateway.
	 */
	final class KasGate_Pay_Api_Client {

		public const DEFAULT_GATEWAY_MAINNET = 'https://gw.kasgate.app';
		public const DEFAULT_GATEWAY_TESTNET = 'https://gw-testnet.kasgate.app';
		public const DEFAULT_CHECKOUT_MAINNET = 'https://kasgate.app';
		public const DEFAULT_CHECKOUT_TESTNET = 'https://testnet.kasgate.app';

		private const TIMEOUT_SECONDS   = 20;
		private const MAX_RESPONSE_SIZE = 262144;

		/** @var string */
		private $gateway_url;

		/** @var string */
		private $api_key;

		/**
		 * @param string $gateway_url Gateway base URL (https).
		 * @param string $api_key     Merchant API key (kg_...).
		 * @throws InvalidArgumentException When the URL or key is not acceptable.
		 */
		public function __construct( string $gateway_url, string $api_key ) {
			$normalized = self::normalize_https_base_url( $gateway_url );
			if ( null === $normalized ) {
				throw new InvalidArgumentException( 'The KasGate Gateway URL must be a public https:// URL.' );
			}
			$api_key = trim( $api_key );
			if ( 1 !== preg_match( '/^kg_[A-Za-z0-9_\\-]{16,125}$/D', $api_key ) ) {
				throw new InvalidArgumentException( 'The KasGate merchant API key is missing or malformed.' );
			}
			$this->gateway_url = $normalized;
			$this->api_key     = $api_key;
		}

		/**
		 * Validate and normalise an https base URL, rejecting http://, credentials, IP literals in
		 * private/loopback/link-local/reserved ranges, and local hostnames (SSRF guard).
		 *
		 * @return string|null Normalised "https://host[:port][/path]" without trailing slash, or null when rejected.
		 */
		public static function normalize_https_base_url( string $url ): ?string {
			$url = trim( $url );
			if ( '' === $url || strlen( $url ) > 2048 || 1 === preg_match( '/[\x00-\x20\x7f\\\\]/', $url ) ) {
				return null;
			}
			$parts = wp_parse_url( $url );
			if ( ! is_array( $parts ) || ! isset( $parts['scheme'], $parts['host'] ) ) {
				return null;
			}
			if ( 'https' !== strtolower( (string) $parts['scheme'] ) ) {
				return null;
			}
			if ( isset( $parts['user'] ) || isset( $parts['pass'] ) || isset( $parts['query'] ) || isset( $parts['fragment'] ) ) {
				return null;
			}
			$host = strtolower( (string) $parts['host'] );
			if ( ! self::is_public_host( $host ) ) {
				return null;
			}
			$port = '';
			if ( isset( $parts['port'] ) ) {
				$p = (int) $parts['port'];
				if ( $p < 1 || $p > 65535 ) {
					return null;
				}
				$port = 443 === $p ? '' : ':' . $p;
			}
			$path = isset( $parts['path'] ) ? rtrim( (string) $parts['path'], '/' ) : '';
			if ( '' !== $path && ( false !== strpos( $path, '..' ) || 1 !== preg_match( '#^(/[A-Za-z0-9._~-]+)+$#D', $path ) ) ) {
				return null;
			}
			return 'https://' . $host . $port . $path;
		}

		/**
		 * True when the host is a public DNS name or public IP literal.
		 */
		public static function is_public_host( string $host ): bool {
			$host = strtolower( trim( $host, '[]' ) );
			if ( '' === $host || strlen( $host ) > 253 ) {
				return false;
			}
			// IP literal.
			if ( false !== filter_var( $host, FILTER_VALIDATE_IP ) ) {
				if ( false === filter_var( $host, FILTER_VALIDATE_IP, FILTER_FLAG_NO_PRIV_RANGE | FILTER_FLAG_NO_RES_RANGE ) ) {
					return false;
				}
				// Carrier-grade NAT (100.64.0.0/10) and IPv4-mapped IPv6 are not public destinations either.
				if ( false !== filter_var( $host, FILTER_VALIDATE_IP, FILTER_FLAG_IPV4 ) ) {
					$long = ip2long( $host );
					if ( false !== $long && ( $long & 0xffc00000 ) === ( ip2long( '100.64.0.0' ) & 0xffc00000 ) ) {
						return false;
					}
				}
				return ! str_starts_with( $host, '::ffff:' );
			}
			// Bracketed IPv6 that failed validation, or anything that is not a DNS name.
			if ( 1 !== preg_match( '/^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/D', $host ) ) {
				return false;
			}
			$blocked_suffixes = array( '.localhost', '.local', '.internal', '.lan', '.home', '.corp', '.intranet', '.localdomain', '.arpa' );
			foreach ( $blocked_suffixes as $suffix ) {
				if ( substr( $host, -strlen( $suffix ) ) === $suffix ) {
					return false;
				}
			}
			// Numeric-only TLDs do not exist; reject decimal/hex IP disguises.
			return true;
		}

		/**
		 * Resolve the host and make sure every address is public. Best effort: when DNS functions are
		 * unavailable the request still goes out over TLS with certificate verification.
		 */
		private function resolves_to_public_addresses(): bool {
			$host = (string) wp_parse_url( $this->gateway_url, PHP_URL_HOST );
			if ( false !== filter_var( trim( $host, '[]' ), FILTER_VALIDATE_IP ) ) {
				return self::is_public_host( $host );
			}
			if ( ! function_exists( 'dns_get_record' ) ) {
				return true;
			}
			$records = @dns_get_record( $host, DNS_A | DNS_AAAA ); // phpcs:ignore WordPress.PHP.NoSilencedErrors.Discouraged
			if ( ! is_array( $records ) || array() === $records ) {
				return true; // Let the HTTP layer report the resolution failure.
			}
			foreach ( $records as $record ) {
				$ip = $record['ip'] ?? ( $record['ipv6'] ?? null );
				if ( is_string( $ip ) && ! self::is_public_host( $ip ) ) {
					return false;
				}
			}
			return true;
		}

		/**
		 * Perform an authenticated JSON request.
		 *
		 * @param string                    $method GET or POST.
		 * @param string                    $path   Path beginning with "/".
		 * @param array<string, mixed>|null $body   JSON body for POST.
		 * @return array{ok: bool, status: int, data: array<string, mixed>|null, error: string}
		 */
		private function request( string $method, string $path, ?array $body = null ): array {
			$result = array(
				'ok'     => false,
				'status' => 0,
				'data'   => null,
				'error'  => '',
			);
			if ( ! $this->resolves_to_public_addresses() ) {
				$result['error'] = 'gateway_host_not_public';
				return $result;
			}
			$args = array(
				'method'              => $method,
				'timeout'             => self::TIMEOUT_SECONDS,
				'redirection'         => 0,
				'sslverify'           => true,
				'limit_response_size' => self::MAX_RESPONSE_SIZE,
				'headers'             => array(
					'Authorization' => 'Bearer ' . $this->api_key,
					'Accept'        => 'application/json',
					'User-Agent'    => 'KasGate-Pay-for-WooCommerce/' . ( defined( 'KASGATE_PAY_WC_VERSION' ) ? KASGATE_PAY_WC_VERSION : '0' ),
				),
			);
			if ( null !== $body ) {
				$args['headers']['Content-Type'] = 'application/json';
				$encoded                         = wp_json_encode( $body );
				if ( false === $encoded ) {
					$result['error'] = 'encode_failed';
					return $result;
				}
				$args['body'] = $encoded;
			}
			$response = wp_remote_request( $this->gateway_url . $path, $args );
			if ( is_wp_error( $response ) ) {
				$result['error'] = 'transport_error';
				return $result;
			}
			$status           = (int) wp_remote_retrieve_response_code( $response );
			$result['status'] = $status;
			$raw              = (string) wp_remote_retrieve_body( $response );
			$decoded          = '' === $raw ? null : json_decode( $raw, true, 32 );
			$result['data']   = is_array( $decoded ) ? $decoded : null;
			if ( $status >= 200 && $status < 300 && is_array( $decoded ) ) {
				$result['ok'] = true;
			} else {
				$code            = is_array( $decoded ) && isset( $decoded['code'] ) && is_string( $decoded['code'] ) ? $decoded['code'] : '';
				$result['error'] = '' !== $code ? substr( preg_replace( '/[^a-z0-9_]/', '', $code ) ?? '', 0, 64 ) : 'http_' . $status;
			}
			return $result;
		}

		/**
		 * Read the authenticated merchant profile.
		 *
		 * @return array{ok: bool, status: int, data: array<string, mixed>|null, error: string}
		 */
		public function get_merchant(): array {
			return $this->request( 'GET', '/v1/merchants/me' );
		}

		/**
		 * Create a single-use, fixed-price hosted payment link for one WooCommerce order.
		 *
		 * @param string $slug             Link slug (lowercase letters, digits, hyphens).
		 * @param string $title            Link title.
		 * @param string $description      Link description.
		 * @param string $amount_usd       Amount as a decimal string with the currency's minor units.
		 * @param string $settlement_asset KAS, USDC or USDT.
		 * @param string $fiat_currency    Currency of the price. Defaults to USD.
		 * @return array{ok: bool, status: int, data: array<string, mixed>|null, error: string}
		 */
		public function create_payment_link( string $slug, string $title, string $description, string $amount_usd, string $settlement_asset, string $fiat_currency = 'USD' ): array {
			$settlement_asset = strtoupper( $settlement_asset );
			if ( 1 !== preg_match( '/^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$/D', $slug ) ) {
				return array( 'ok' => false, 'status' => 0, 'data' => null, 'error' => 'invalid_slug' );
			}
			$fiat_currency = strtoupper( trim( $fiat_currency ) );
			if ( ! in_array( $fiat_currency, array( 'USD', 'EUR', 'GBP', 'CAD', 'AUD', 'JPY', 'CHF', 'NZD', 'SGD', 'HKD', 'SEK', 'NOK', 'DKK', 'RON' ), true ) ) {
				return array( 'ok' => false, 'status' => 0, 'data' => null, 'error' => 'unsupported_currency' );
			}
			if ( 'USD' === $fiat_currency ) {
				$valid_amount = 1 === preg_match( '/^(0|[1-9][0-9]{0,15})\.[0-9]{2}$/D', $amount_usd );
			} elseif ( 'JPY' === $fiat_currency ) {
				$valid_amount = 1 === preg_match( '/^[1-9][0-9]{0,11}$/D', $amount_usd );
			} else {
				$valid_amount = 1 === preg_match( '/^(0|[1-9][0-9]{0,11})\.[0-9]{2}$/D', $amount_usd );
			}
			if ( ! $valid_amount ) {
				return array( 'ok' => false, 'status' => 0, 'data' => null, 'error' => 'invalid_amount' );
			}
			if ( ! in_array( $settlement_asset, array( 'KAS', 'USDC', 'USDT' ), true ) ) {
				return array( 'ok' => false, 'status' => 0, 'data' => null, 'error' => 'unsupported_asset' );
			}
			$body = array(
				'slug'             => $slug,
				'title'            => self::clip( $title, 120 ),
				'description'      => self::clip( $description, 500 ),
				'amount_mode'      => 'fixed',
				'fiat_amount'      => $amount_usd,
				'fiat_currency'    => $fiat_currency,
				'settlement_asset' => $settlement_asset,
				'reusable'         => false,
			);
			return $this->request( 'POST', '/v1/pay/links', $body );
		}

		/**
		 * Read a payment link owned by the authenticated merchant.
		 *
		 * @param string $link_id Payment link ID.
		 * @return array{ok: bool, status: int, data: array<string, mixed>|null, error: string}
		 */
		public function get_payment_link( string $link_id ): array {
			if ( 1 !== preg_match( '/^[0-9a-fA-F-]{36}$/D', $link_id ) ) {
				return array( 'ok' => false, 'status' => 0, 'data' => null, 'error' => 'invalid_link_id' );
			}
			return $this->request( 'GET', '/v1/pay/links/' . rawurlencode( $link_id ) );
		}

		/**
		 * Deactivate a payment link of this merchant (soft delete).
		 *
		 * @return array{ok: bool, status: int, data: array<string, mixed>|null, error: string}
		 */
		public function deactivate_payment_link( string $link_id ): array {
			if ( 1 !== preg_match( '/^[0-9a-fA-F-]{36}$/D', $link_id ) ) {
				return array( 'ok' => false, 'status' => 0, 'data' => null, 'error' => 'invalid_link_id' );
			}
			return $this->request( 'DELETE', '/v1/pay/links/' . rawurlencode( $link_id ) );
		}

		/**
		 * Strip control characters and clip to a maximum length.
		 */
		private static function clip( string $text, int $max ): string {
			$text = preg_replace( '/[\x00-\x1f\x7f]/', ' ', $text ) ?? '';
			$text = trim( $text );
			if ( function_exists( 'mb_substr' ) ) {
				$text = mb_substr( $text, 0, $max );
			} else {
				$text = substr( $text, 0, $max );
			}
			return '' === $text ? 'Order' : $text;
		}
	}
}

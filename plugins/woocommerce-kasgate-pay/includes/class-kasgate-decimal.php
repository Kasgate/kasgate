<?php
/**
 * Exact decimal-string comparison (no floats).
 *
 * @package KasGate_Pay_For_WooCommerce
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

if ( ! function_exists( 'kasgate_pay_compare_decimal' ) ) {
	/**
	 * Compare two non-negative decimal strings exactly (no floats).
	 */
	function kasgate_pay_compare_decimal( string $a, string $b ): int {
		$norm = static function ( string $v ): array {
			$parts = explode( '.', $v, 2 );
			return array( ltrim( $parts[0], '0' ), rtrim( str_pad( $parts[1] ?? '', 8, '0' ), '' ) );
		};
		list( $ai, $af ) = $norm( $a );
		list( $bi, $bf ) = $norm( $b );
		if ( strlen( $ai ) !== strlen( $bi ) ) {
			return strlen( $ai ) < strlen( $bi ) ? -1 : 1;
		}
		if ( $ai !== $bi ) {
			return strcmp( $ai, $bi ) < 0 ? -1 : 1;
		}
		return strcmp( $af, $bf ) <=> 0;
	}
}

if ( ! function_exists( 'kasgate_pay_format_fiat_amount' ) ) {
	/**
	 * Format a local currency amount with the exact minor units of that currency.
	 *
	 * JPY has no decimal places; the other supported currencies have two. Amounts with extra
	 * precision are rejected rather than rounded.
	 *
	 * @param mixed  $total    Amount.
	 * @param string $currency ISO currency code.
	 */
	function kasgate_pay_format_fiat_amount( $total, string $currency ): ?string {
		if ( 'USD' === $currency ) {
			return KasGate_Pay_WC_Gateway::format_usd_amount( $total );
		}
		if ( ! in_array( $currency, array( 'EUR', 'GBP', 'CAD', 'AUD', 'JPY', 'CHF', 'NZD', 'SGD', 'HKD', 'SEK', 'NOK', 'DKK', 'RON' ), true ) ) {
			return null;
		}
		if ( is_float( $total ) ) {
			$total = number_format( $total, 8, '.', '' );
		}
		if ( ! is_string( $total ) && ! is_int( $total ) ) {
			return null;
		}
		$raw = trim( (string) $total );
		if ( 1 !== preg_match( '/^(0|[1-9][0-9]{0,11})(?:\.([0-9]+))?$/D', $raw, $m ) ) {
			return null;
		}
		$decimals = 'JPY' === $currency ? 0 : 2;
		$fraction = $m[2] ?? '';
		if ( '' !== trim( substr( $fraction, $decimals ), '0' ) ) {
			return null;
		}
		$amount = 0 === $decimals ? $m[1] : $m[1] . '.' . str_pad( substr( $fraction, 0, 2 ), 2, '0' );
		return kasgate_pay_compare_decimal( $amount, '0' ) > 0 ? $amount : null;
	}
}

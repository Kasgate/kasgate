<?php
/**
 * Exact decimal-string comparison (no floats).
 *
 * @package KasGate_Pay_For_WooCommerce
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

if ( ! defined( 'ABSPATH' ) && 'cli' !== PHP_SAPI ) {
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

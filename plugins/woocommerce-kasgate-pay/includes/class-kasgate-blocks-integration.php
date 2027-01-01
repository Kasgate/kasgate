<?php
/**
 * WooCommerce Cart and Checkout Blocks integration for KasGate Pay.
 *
 * Registers KasGate Pay as a payment method on the block based Cart and Checkout pages.
 * Payment processing itself stays in the classic gateway: the Store API calls the legacy
 * gateway path, which runs KasGate_Pay_WC_Gateway::process_payment() and returns the same
 * redirect to the hosted KasGate Pay checkout.
 *
 * @package KasGate_Pay_For_WooCommerce
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

if ( ! class_exists( '\Automattic\WooCommerce\Blocks\Payments\Integrations\AbstractPaymentMethodType' ) || class_exists( 'KasGate_Pay_Blocks_Integration' ) ) {
	return;
}

/**
 * Blocks payment method type for the KasGate Pay gateway.
 */
final class KasGate_Pay_Blocks_Integration extends \Automattic\WooCommerce\Blocks\Payments\Integrations\AbstractPaymentMethodType {

	public const SCRIPT_HANDLE = 'kasgate-pay-blocks';

	/**
	 * Payment method name. Must match the gateway id.
	 *
	 * @var string
	 */
	protected $name = 'kasgate_pay';

	/**
	 * Load the gateway settings.
	 */
	public function initialize(): void {
		$settings       = get_option( 'woocommerce_kasgate_pay_settings', array() );
		$this->settings = is_array( $settings ) ? $settings : array();
	}

	/**
	 * The classic gateway instance, or null when it is not registered.
	 */
	private function gateway(): ?KasGate_Pay_WC_Gateway {
		if ( ! function_exists( 'WC' ) || ! class_exists( 'KasGate_Pay_WC_Gateway' ) ) {
			return null;
		}
		$wc = WC();
		if ( ! is_object( $wc ) || ! method_exists( $wc, 'payment_gateways' ) ) {
			return null;
		}
		$gateways = $wc->payment_gateways();
		if ( ! is_object( $gateways ) || ! method_exists( $gateways, 'payment_gateways' ) ) {
			return null;
		}
		$all = $gateways->payment_gateways();
		return is_array( $all ) && isset( $all[ $this->name ] ) && $all[ $this->name ] instanceof KasGate_Pay_WC_Gateway ? $all[ $this->name ] : null;
	}

	/**
	 * Active only when the classic gateway would be available at checkout: enabled, store currency
	 * a supported currency, a supported settlement asset, merchant API key and webhook secret set, and valid URLs.
	 */
	public function is_active(): bool {
		$gateway = $this->gateway();
		if ( null !== $gateway ) {
			return $gateway->is_available();
		}
		return 'yes' === $this->get_setting( 'enabled', 'no' );
	}

	/**
	 * Register and return the frontend script handle.
	 *
	 * @return string[]
	 */
	public function get_payment_method_script_handles(): array {
		if ( ! wp_script_is( self::SCRIPT_HANDLE, 'registered' ) ) {
			wp_register_script(
				self::SCRIPT_HANDLE,
				plugins_url( 'assets/kasgate-pay-blocks.js', KASGATE_PAY_WC_FILE ),
				array( 'wc-blocks-registry', 'wc-settings', 'wp-element', 'wp-html-entities' ),
				KASGATE_PAY_WC_VERSION,
				true
			);
		}
		return array( self::SCRIPT_HANDLE );
	}

	/**
	 * Use the same script in the editor.
	 *
	 * @return string[]
	 */
	public function get_payment_method_script_handles_for_admin(): array {
		return $this->get_payment_method_script_handles();
	}

	/**
	 * Features supported by the gateway.
	 *
	 * @return string[]
	 */
	public function get_supported_features(): array {
		$gateway = $this->gateway();
		if ( null !== $gateway && is_array( $gateway->supports ) ) {
			return array_values( array_map( 'strval', $gateway->supports ) );
		}
		return array( 'products' );
	}

	/**
	 * Data passed to the frontend script.
	 *
	 * @return array<string, mixed>
	 */
	public function get_payment_method_data(): array {
		$gateway     = $this->gateway();
		$title       = null !== $gateway ? (string) $gateway->get_title() : (string) $this->get_setting( 'title', __( 'KasGate Pay', 'kasgate-pay-for-woocommerce' ) );
		$description = null !== $gateway ? (string) $gateway->get_description() : (string) $this->get_setting( 'description', '' );

		return array(
			'title'       => $title,
			'description' => $description,
			'icons'       => $this->icons( $gateway ),
			'supports'    => $this->get_supported_features(),
		);
	}

	/**
	 * Bundled logo URLs shown beside the payment method label, same logos as classic checkout.
	 *
	 * @param KasGate_Pay_WC_Gateway|null $gateway Gateway instance.
	 * @return array<int, array{src: string, alt: string}>
	 */
	private function icons( ?KasGate_Pay_WC_Gateway $gateway ): array {
		$kasgate = null !== $gateway && '' !== (string) $gateway->icon ? (string) $gateway->icon : (string) plugins_url( 'assets/kasgate-icon.png', KASGATE_PAY_WC_FILE );
		$kaspa   = null !== $gateway && '' !== (string) $gateway->kaspa_icon ? (string) $gateway->kaspa_icon : (string) plugins_url( 'assets/kaspa-icon.png', KASGATE_PAY_WC_FILE );
		$icons   = array();
		foreach ( array( array( $kasgate, __( 'KasGate Pay', 'kasgate-pay-for-woocommerce' ) ), array( $kaspa, __( 'Kaspa', 'kasgate-pay-for-woocommerce' ) ) ) as $logo ) {
			$src = esc_url_raw( $logo[0] );
			if ( '' !== $src ) {
				$icons[] = array(
					'src' => $src,
					'alt' => $logo[1],
				);
			}
		}
		return $icons;
	}
}

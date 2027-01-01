<?php
/**
 * Standalone tests for WooCommerce store currency support.
 *
 * Run: php plugins/woocommerce-kasgate-pay/tests/test_store_currency.php
 *
 * @license GPL-2.0-or-later
 */

declare(strict_types=1);

define( 'ABSPATH', __DIR__ . '/' );

$passed = 0;
$failed = 0;

function check( string $name, bool $condition ): void {
	global $passed, $failed;
	if ( $condition ) {
		++$passed;
		echo "PASS  {$name}\n";
	} else {
		++$failed;
		echo "FAIL  {$name}\n";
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
function wc_format_decimal( $value, int $decimals = 2 ): string {
	return number_format( (float) $value, $decimals, '.', '' );
}
function wc_get_orders( array $args ): array {
	return array( $GLOBALS['kg_order'] );
}
function wc_get_logger(): KasGate_Test_Logger {
	return $GLOBALS['kg_logger'];
}

class KasGate_Test_Logger {
	public array $debug = array();
	public function debug( string $message, array $context = array() ): void {
		$this->debug[] = $message;
	}
	public function info( string $message, array $context = array() ): void {}
}

class WC_Payment_Gateway {
	public array $form_fields = array();
	public function init_settings(): void {}
	public function get_option( $key, $default = '' ) {
		return $GLOBALS['kg_settings'][ $key ] ?? $default;
	}
	public function is_available(): bool {
		return true;
	}
	public function get_description() {
		return 'Base description.';
	}
	public function admin_options() {
		echo 'settings';
	}
}

class WC_Order {
	public string $status = 'pending';
	public string $transaction = '';
	public array $meta = array();
	public array $notes = array();
	public int $completions = 0;
	public int $emails = 0;
	public ?bool $paid_override = null;
	public string $currency = 'USD';
	public string $total = '10.00';
	public string $method = 'kasgate_pay';

	public function get_payment_method(): string {
		return $this->method;
	}
	public function set_payment_method( string $method ): void {
		$this->method = $method;
	}
	public function set_payment_method_title( $title ): void {}
	public function get_order_id(): int {
		return 42;
	}
	public function get_order_number(): string {
		return '42';
	}
	public function get_status(): string {
		return $this->status;
	}
	public function get_meta( string $key, bool $single = true ) {
		return $this->meta[ $key ] ?? '';
	}
	public function update_meta_data( string $key, $value ): void {
		$this->meta[ $key ] = $value;
	}
	public function is_paid(): bool {
		return $this->paid_override ?? in_array( $this->status, array( 'processing', 'completed' ), true );
	}
	public function has_status( $statuses ): bool {
		return in_array( $this->status, (array) $statuses, true );
	}
	public function get_transaction_id(): string {
		return $this->transaction;
	}
	public function get_total(): string {
		return $this->total;
	}
	public function get_currency(): string {
		return $this->currency;
	}
	public function add_order_note( string $note ): void {
		$this->notes[] = $note;
	}
	public function payment_complete( $transaction_id = '' ): bool {
		++$this->completions;
		++$this->emails;
		$this->transaction = (string) $transaction_id;
		$this->status      = 'processing';
		$this->notes[]     = 'WooCommerce payment complete.';
		return true;
	}
	public function update_status( string $status, string $note = '' ): void {
		$this->status = $status;
		if ( '' !== $note ) {
			$this->notes[] = $note;
		}
	}
	public function save(): void {}
}


$GLOBALS['kg_notices'] = array();
$GLOBALS['kg_requests'] = array();
$GLOBALS['kg_links'] = array();
$GLOBALS['kg_currency'] = 'USD';
$GLOBALS['kg_logger'] = new KasGate_Test_Logger();

function get_woocommerce_currency(): string {
	return $GLOBALS['kg_currency'];
}
function wc_get_order( $id ) {
	return $GLOBALS['kg_order'];
}
function wc_add_notice( string $message, string $type = 'success' ): void {
	$GLOBALS['kg_notices'][] = $message;
}
function esc_html__( string $text, string $domain = 'default' ): string {
	return htmlspecialchars( $text, ENT_QUOTES, 'UTF-8' );
}
function wp_parse_url( string $url, int $component = -1 ) {
	return -1 === $component ? parse_url( $url ) : parse_url( $url, $component );
}
function get_bloginfo( string $key ): string {
	return 'Test Store';
}
function wp_specialchars_decode( string $text ): string {
	return $text;
}
function wp_json_encode( $data ) {
	return json_encode( $data );
}
function is_wp_error( $value ): bool {
	return false;
}
function wp_remote_retrieve_response_code( array $response ): int {
	return $response['code'];
}
function wp_remote_retrieve_body( array $response ): string {
	return json_encode( $response['body'] );
}
function wp_remote_request( string $url, array $args ): array {
	$body = isset( $args['body'] ) ? json_decode( $args['body'], true ) : null;
	$GLOBALS['kg_requests'][] = array( 'method' => $args['method'], 'url' => $url, 'body' => $body );
	if ( 'POST' === $args['method'] ) {
		$id = sprintf( '00000000-0000-4000-8000-%012d', count( $GLOBALS['kg_links'] ) + 1 );
		$link = array_merge( $body, array( 'id' => $id ) );
		if ( ! empty( $GLOBALS['kg_wrong_response'] ) ) {
			$link['fiat_currency'] = 'USD';
		}
		$GLOBALS['kg_links'][ $id ] = $link;
		return array( 'code' => 201, 'body' => $link );
	}
	$id = basename( (string) parse_url( $url, PHP_URL_PATH ) );
	if ( 'GET' === $args['method'] ) {
		if ( ! empty( $GLOBALS['kg_lookup_fail'] ) ) {
			return array( 'code' => 503, 'body' => array( 'code' => 'service_unavailable' ) );
		}
		return array( 'code' => 200, 'body' => $GLOBALS['kg_links'][ $id ] ?? array() );
	}
	return array( 'code' => 200, 'body' => array() );
}

$plugin = dirname( __DIR__ );
require_once $plugin . '/includes/class-kasgate-decimal.php';
require_once $plugin . '/includes/class-kasgate-webhook-verifier.php';
require_once $plugin . '/includes/class-kasgate-api-client.php';
require_once $plugin . '/includes/class-wc-gateway-kasgate-pay.php';

function reset_case( string $currency, string $total, string $asset = 'KAS' ): KasGate_Pay_WC_Gateway {
	$o           = new WC_Order();
	$o->currency = $currency;
	$o->total    = $total;
	$GLOBALS['kg_order']    = $o;
	$GLOBALS['kg_currency'] = $currency;
	$GLOBALS['kg_notices']  = array();
	$GLOBALS['kg_requests'] = array();
	$GLOBALS['kg_links']    = array();
	$GLOBALS['kg_wrong_response'] = false;
	$GLOBALS['kg_lookup_fail']    = false;
	$GLOBALS['kg_settings'] = array(
		'enabled'          => 'yes',
		'network'          => 'testnet',
		'gateway_url'      => 'https://8.8.8.8',
		'merchant_api_key' => 'kg_' . str_repeat( 'a', 32 ),
		'webhook_secret'   => 'whsec_test',
		'settlement_asset' => $asset,
	);
	return new KasGate_Pay_WC_Gateway();
}
function posts(): array {
	return array_values( array_filter( $GLOBALS['kg_requests'], static function ( $r ) { return 'POST' === $r['method']; } ) );
}
function send_event( KasGate_Pay_WC_Gateway $gateway, string $id, array $extra = array(), string $type = 'payment.confirmed' ): void {
	$o    = $GLOBALS['kg_order'];
	$data = array_merge(
		array(
			'order_id'   => 'link-' . $o->get_meta( KasGate_Pay_WC_Gateway::META_SLUG, true ),
			'session_id' => 'pay_' . str_repeat( 'a', 32 ),
			'amount_usd' => 'USD' === $o->currency ? $o->total : '11.25',
			'kas_tx_id'  => 'txid-one',
		),
		$extra
	);
	( new ReflectionMethod( $gateway, 'apply_event' ) )->invoke( $gateway, $id, $type, $data );
}

// Existing USD behaviour.
$gw = reset_case( 'USD', '10' );
check( 'USD gateway is available', $gw->is_available() );
$r = $gw->process_payment( 42 );
check( 'USD checkout still sends USD', 'success' === $r['result'] && '10.00' === posts()[0]['body']['fiat_amount'] && 'USD' === posts()[0]['body']['fiat_currency'] );
check( 'USD description is unchanged', 'Base description.' === $gw->get_description() );
send_event( $gw, 'evt_usd' );
check( 'USD webhook still verifies amount_usd', 1 === $GLOBALS['kg_order']->completions );
check( 'USD webhook does not read the payment link', 1 === count( $GLOBALS['kg_requests'] ) );

// Every supported currency.
$supported = array( 'USD', 'EUR', 'GBP', 'CAD', 'AUD', 'JPY', 'CHF', 'NZD', 'SGD', 'HKD', 'SEK', 'NOK', 'DKK', 'RON' );
check( 'supported currency list matches the gateway', $supported === KasGate_Pay_WC_Gateway::SUPPORTED_CURRENCIES );
foreach ( $supported as $currency ) {
	$total    = 'JPY' === $currency ? '1500' : '12.5';
	$expected = 'JPY' === $currency ? '1500' : '12.50';
	$gw       = reset_case( $currency, $total );
	$available = $gw->is_available();
	$r        = $gw->process_payment( 42 );
	$p        = posts();
	check(
		"$currency checkout sends the store currency and exact amount",
		$available && 'success' === $r['result'] && 1 === count( $p )
		&& $currency === $p[0]['body']['fiat_currency'] && $expected === $p[0]['body']['fiat_amount']
		&& 'KAS' === $p[0]['body']['settlement_asset']
		&& ! array_key_exists( 'rate_lock_seconds', $p[0]['body'] )
	);
	check( "$currency is stored on the order", $currency === $GLOBALS['kg_order']->get_meta( KasGate_Pay_WC_Gateway::META_CURRENCY, true ) );
	send_event( $gw, 'evt_1' );
	check( "$currency webhook completes the matching order", 1 === $GLOBALS['kg_order']->completions && 'processing' === $GLOBALS['kg_order']->status );
	check( "$currency has no admin warning", '' === KasGate_Pay_WC_Gateway::unsupported_currency_message() );
}

// Unsupported currency: preserve the previous USD only behaviour.
$gw = reset_case( 'THB', '350.00' );
check( 'unsupported store currency keeps KasGate Pay hidden', ! $gw->is_available() );
check( 'unsupported currency falls back to USD', 'USD' === KasGate_Pay_WC_Gateway::payment_currency() );
$r = $gw->process_payment( 42 );
check( 'unsupported currency is not converted or sent', 'failure' === $r['result'] && array() === posts() );
check( 'unsupported currency shows a buyer error at payment', 1 === count( $GLOBALS['kg_notices'] ) && false !== strpos( $GLOBALS['kg_notices'][0], 'THB' ) );
$admin = KasGate_Pay_WC_Gateway::unsupported_currency_message();
check( 'admin notice names the unsupported and supported currencies', false !== strpos( $admin, 'THB' ) && false !== strpos( $admin, 'EUR' ) && false !== strpos( $admin, 'USD' ) );
ob_start();
$gw->admin_options();
$html = (string) ob_get_clean();
check( 'settings page displays the admin notice', false !== strpos( $html, 'notice-warning' ) && false !== strpos( $html, 'THB' ) );
ob_start();
$gw->currency_checkout_notice();
$classic = (string) ob_get_clean();
$block   = $gw->currency_checkout_block_notice( '<div>block</div>' );
check( 'classic and block checkout show the buyer note', false !== strpos( $classic, 'KasGate Pay is not available for THB' ) && false !== strpos( $block, 'KasGate Pay is not available for THB' ) );
$GLOBALS['kg_settings']['enabled'] = 'no';
check( 'disabled gateway shows no buyer note', '' === $gw->unsupported_currency_buyer_message() );

$gw = reset_case( 'THB', '10.00' );
$GLOBALS['kg_order']->currency = 'USD';
$r = $gw->process_payment( 42 );
check( 'existing USD order still uses USD in an unsupported store', 'success' === $r['result'] && 'USD' === posts()[0]['body']['fiat_currency'] );

$gw = reset_case( 'EUR', '10.00' );
check( 'supported currency shows no unsupported buyer note', '' === $gw->unsupported_currency_buyer_message() && '<div>block</div>' === $gw->currency_checkout_block_notice( '<div>block</div>' ) );
$GLOBALS['kg_order']->currency = 'GBP';
$r = $gw->process_payment( 42 );
check( 'order in a different currency is not relabelled', 'failure' === $r['result'] && array() === posts() );

// Zero decimal currency.
check( 'JPY whole amount', '1500' === kasgate_pay_format_fiat_amount( '1500', 'JPY' ) );
check( 'JPY trailing zero decimals are normalized', '1500' === kasgate_pay_format_fiat_amount( '1500.00', 'JPY' ) );
check( 'JPY fractional amount is rejected', null === kasgate_pay_format_fiat_amount( '1500.5', 'JPY' ) );
check( 'JPY zero is rejected', null === kasgate_pay_format_fiat_amount( '0', 'JPY' ) );
check( 'EUR extra precision is rejected', null === kasgate_pay_format_fiat_amount( '1.001', 'EUR' ) );
check( 'EUR exact cents', '1.01' === kasgate_pay_format_fiat_amount( '1.0100', 'EUR' ) );
check( 'unsupported currency cannot be formatted', null === kasgate_pay_format_fiat_amount( '10', 'THB' ) );

$gw = reset_case( 'JPY', '1500.25' );
$r  = $gw->process_payment( 42 );
check( 'fractional JPY order creates no payment link', 'failure' === $r['result'] && array() === posts() );

$client = new KasGate_Pay_Api_Client( 'https://8.8.8.8', 'kg_' . str_repeat( 'a', 32 ) );
check( 'API client rejects fractional JPY', 'invalid_amount' === $client->create_payment_link( 'wc-1', 'Title', 'Description', '12.00', 'KAS', 'JPY' )['error'] );
check( 'API client rejects unsupported currency', 'unsupported_currency' === $client->create_payment_link( 'wc-1', 'Title', 'Description', '12.00', 'KAS', 'THB' )['error'] );

// Stablecoins: send the original local price; the gateway settles in USD.
foreach ( array( 'USDC', 'USDT' ) as $asset ) {
	$gw = reset_case( 'JPY', '150000', $asset );
	$r  = $gw->process_payment( 42 );
	$p  = posts();
	check(
		"$asset receives the unconverted local price",
		'success' === $r['result'] && $asset === $p[0]['body']['settlement_asset']
		&& '150000' === $p[0]['body']['fiat_amount'] && 'JPY' === $p[0]['body']['fiat_currency']
		&& ! array_key_exists( 'settlement_currency', $p[0]['body'] )
	);
	$description = $gw->get_description();
	check( "$asset description mentions currency, 900 seconds and USD", false !== strpos( $description, 'JPY' ) && false !== strpos( $description, '900 seconds' ) && false !== strpos( $description, 'pegged to USD' ) );
	send_event( $gw, 'evt_stable', array( 'amount_usd' => '1000.00', 'settlement_currency' => 'USD' ), 'settlement.completed' );
	$o = $GLOBALS['kg_order'];
	check( "$asset settlement completes against the local price", 1 === $o->completions && false !== strpos( end( $o->notes ), '150000 JPY' ) );

	$gw = reset_case( 'EUR', '10.00', $asset );
	$gw->process_payment( 42 );
	send_event( $gw, 'evt_bad_settlement', array( 'settlement_currency' => 'EUR' ) );
	check( "$asset settlement in another currency is held", 'on-hold' === $GLOBALS['kg_order']->status && 0 === $GLOBALS['kg_order']->completions );
}

// Mismatches.
$gw = reset_case( 'EUR', '10.00' );
$gw->process_payment( 42 );
$o = $GLOBALS['kg_order'];
$id = $o->get_meta( KasGate_Pay_WC_Gateway::META_LINK_ID, true );
$GLOBALS['kg_links'][ $id ]['fiat_currency'] = 'GBP';
send_event( $gw, 'evt_1' );
check( 'payment link currency mismatch holds the order', 'on-hold' === $o->status && 0 === $o->completions );

$gw = reset_case( 'EUR', '10.00' );
$gw->process_payment( 42 );
$GLOBALS['kg_order']->total = '11.00';
send_event( $gw, 'evt_1' );
check( 'changed order total holds the order', 'on-hold' === $GLOBALS['kg_order']->status && 0 === $GLOBALS['kg_order']->completions );

$gw = reset_case( 'EUR', '10.00' );
$gw->process_payment( 42 );
send_event( $gw, 'evt_1', array( 'fiat_currency' => 'EUR', 'fiat_amount' => '10.00' ) );
check( 'webhook with matching local currency fields completes the order', 1 === $GLOBALS['kg_order']->completions && 1 === count( $GLOBALS['kg_requests'] ) );

$gw = reset_case( 'EUR', '10.00' );
$gw->process_payment( 42 );
send_event( $gw, 'evt_1', array( 'fiat_currency' => 'EUR', 'fiat_amount' => '9.99' ) );
check( 'webhook with a different local amount holds the order', 'on-hold' === $GLOBALS['kg_order']->status );

$gw = reset_case( 'EUR', '10.00' );
$GLOBALS['kg_wrong_response'] = true;
$r = $gw->process_payment( 42 );
check( 'checkout stops if the gateway returns a different currency', 'failure' === $r['result'] && 'DELETE' === $GLOBALS['kg_requests'][1]['method'] );

// Temporary lookup failure leaves the event retryable.
$gw = reset_case( 'EUR', '10.00' );
$gw->process_payment( 42 );
$GLOBALS['kg_lookup_fail'] = true;
send_event( $gw, 'evt_retry' );
$o = $GLOBALS['kg_order'];
check( 'lookup failure does not complete or hold the order', 0 === $o->completions && 'pending' === $o->status && '' === $o->get_meta( KasGate_Pay_WC_Gateway::META_EVENTS, true ) );
$retry = new ReflectionProperty( $gw, 'currency_retry' );
check( 'lookup failure requests a webhook retry', true === $retry->getValue( $gw ) );
$retry->setValue( $gw, false );
$GLOBALS['kg_lookup_fail'] = false;
send_event( $gw, 'evt_retry' );
check( 'redelivered webhook completes after lookup recovers', 1 === $o->completions );

// Reuse requires the same currency.
$gw = reset_case( 'EUR', '10.00' );
$gw->process_payment( 42 );
$gw->process_payment( 42 );
check( 'same currency and amount reuse the payment link', 1 === count( posts() ) );
$o = $GLOBALS['kg_order'];
$o->currency = 'GBP';
$GLOBALS['kg_currency'] = 'GBP';
$gw->process_payment( 42 );
$p = posts();
check( 'different currency with the same amount creates a new link', 2 === count( $p ) && 'GBP' === $p[1]['body']['fiat_currency'] );

echo "\n{$passed} passed, {$failed} failed\n";
exit( $failed > 0 ? 1 : 0 );

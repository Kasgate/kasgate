<?php
/**
 * Standalone tests for idempotent WooCommerce payment webhooks.
 *
 * Run: php plugins/woocommerce-kasgate-pay/tests/test_webhook_idempotency.php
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
		return $default;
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

	public function __construct() {
		$this->meta[ KasGate_Pay_WC_Gateway::META_AMOUNT ] = '10.00';
	}
	public function get_payment_method(): string {
		return 'kasgate_pay';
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
		return '10.00';
	}
	public function get_currency(): string {
		return 'USD';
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

$plugin = dirname( __DIR__ );
require_once $plugin . '/includes/class-kasgate-decimal.php';
require_once $plugin . '/includes/class-wc-gateway-kasgate-pay.php';

$GLOBALS['kg_logger'] = new KasGate_Test_Logger();
$gateway = new KasGate_Pay_WC_Gateway();
$apply   = new ReflectionMethod( $gateway, 'apply_event' );

function reset_order(): WC_Order {
	$GLOBALS['kg_order']        = new WC_Order();
	$GLOBALS['kg_logger']->debug = array();
	return $GLOBALS['kg_order'];
}

function deliver( string $id, string $type, array $extra = array() ): void {
	global $gateway, $apply;
	$data = array_merge(
		array(
			'order_id'   => 'link-wc-42-abcdef123456',
			'session_id' => 'pay_' . str_repeat( 'a', 32 ),
			'amount_usd' => '10.00',
		),
		$extra
	);
	if ( 'payment.confirmed' === $type ) {
		$data = array_merge( array( 'kas_tx_id' => 'txid-one' ), $data );
	} elseif ( 'settlement.completed' === $type ) {
		// A settlement may identify the payment by a different hash.
		$data = array_merge( array( 'settlement_tx_hash' => 'settlement-two' ), $data );
	}
	$apply->invoke( $gateway, $id, $type, $data );
}

$orderings = array(
	array( 'payment.confirmed', 'settlement.completed' ),
	array( 'settlement.completed', 'payment.confirmed' ),
);
foreach ( $orderings as $ordering ) {
	list( $first, $second ) = $ordering;
	$label = $first . ' then ' . $second;
	$o     = reset_order();

	deliver( 'evt_1', $first );
	check( $label . ': first event completes the order', 1 === $o->completions && 'processing' === $o->status && 1 === $o->emails );
	$notes = $o->notes;
	$tx    = $o->transaction;

	deliver( 'evt_2', $second );
	check( $label . ': second event does not complete the order again', 1 === $o->completions && 1 === $o->emails );
	check( $label . ': second event does not add a note or change the transaction', $notes === $o->notes && $tx === $o->transaction );

	deliver( 'evt_1', $first );
	deliver( 'evt_2', $second );
	deliver( 'evt_3', $first );
	deliver( 'evt_4', $second );
	check( $label . ': identical and new-id replays complete only once', 1 === $o->completions && 1 === $o->emails );
	check( $label . ': replays do not add notes', $notes === $o->notes );
	check( $label . ': duplicate is logged at debug level only once', 1 === count( $GLOBALS['kg_logger']->debug ) );

	deliver( 'evt_5', 'payment.detected' );
	deliver( 'evt_6', 'payment.expired' );
	check( $label . ': late detected and expired events leave paid order unchanged', $notes === $o->notes && 'processing' === $o->status );

	deliver( 'evt_7', 'pay.refund_created' );
	deliver( 'evt_8', 'pay.refund_completed' );
	check(
		$label . ': refund events still add their notes',
		count( $o->notes ) === count( $notes ) + 2
		&& false !== strpos( $o->notes[ count( $notes ) ], 'refund for this payment was created' )
		&& false !== strpos( $o->notes[ count( $notes ) + 1 ], 'refund for this payment was completed' )
	);
}

foreach ( array( 'payment.confirmed', 'settlement.completed' ) as $type ) {
	$o = reset_order();
	deliver( 'evt_same', $type );
	deliver( 'evt_same', $type );
	deliver( 'evt_other', $type );
	check( $type . ': replay completes once', 1 === $o->completions && 1 === $o->emails && 2 === count( $o->notes ) );

	foreach ( array( 'processing', 'completed' ) as $status ) {
		$o                = reset_order();
		$o->status        = $status;
		$o->paid_override = false; // Also cover a filtered is_paid() result.
		deliver( 'evt_1', $type );
		check( $type . ': skips an order with status ' . $status, 0 === $o->completions && array() === $o->notes && $status === $o->status );
	}

	$o                = reset_order();
	$o->status        = 'on-hold';
	$o->paid_override = true;
	deliver( 'evt_1', $type );
	check( $type . ': skips an order WooCommerce reports as paid', 0 === $o->completions && array() === $o->notes );

	$o              = reset_order();
	$o->status      = 'on-hold';
	$o->transaction = 'txid-one';
	deliver( 'evt_1', $type, array( 'kas_tx_id' => 'txid-one' ) );
	check( $type . ': skips an order with a matching transaction id', 0 === $o->completions && array() === $o->notes && 'txid-one' === $o->transaction );
}

// Other event handling remains intact.
$o = reset_order();
deliver( 'evt_1', 'payment.detected' );
check( 'payment.detected adds a waiting note', 1 === count( $o->notes ) && 0 === $o->completions );
deliver( 'evt_2', 'pay.kas_confirmed', array( 'rail' => 'usdc:base' ) );
check( 'stablecoin pay.kas_confirmed waits for settlement', 2 === count( $o->notes ) && 0 === $o->completions );
deliver( 'evt_3', 'payment.expired' );
check( 'payment.expired adds an expiry note to a pending order', 3 === count( $o->notes ) && 'pending' === $o->status );

$o = reset_order();
deliver( 'evt_1', 'payment.confirmed', array( 'amount_usd' => '9.00' ) );
check( 'amount mismatch still puts the order on hold', 'on-hold' === $o->status && 0 === $o->completions );

$o         = reset_order();
$o->status = 'cancelled';
deliver( 'evt_1', 'settlement.completed' );
check( 'payment for a cancelled order still requires review', 'on-hold' === $o->status && 0 === $o->completions );

$o         = reset_order();
$o->status = 'refunded';
deliver( 'evt_1', 'payment.confirmed' );
check( 'refunded order is not completed', 'refunded' === $o->status && 0 === $o->completions && array() === $o->notes );

$o = reset_order();
deliver( 'evt_1', 'pay.stablecoin_settled' );
deliver( 'evt_2', 'pay.reconciled' );
deliver( 'evt_3', 'pay.kas_confirmed', array( 'rail' => 'kas' ) );
check( 'legacy completion events still complete an order once', 1 === $o->completions && 2 === count( $o->notes ) );

echo "\n{$passed} passed, {$failed} failed\n";
exit( $failed > 0 ? 1 : 0 );

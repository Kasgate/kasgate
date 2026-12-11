<?php
declare(strict_types=1);

/**
 * 3-step KasGate HTTP 402 flow, PHP 8.1+ with no Composer packages:
 *   KASGATE_PREPAID_TOKEN='<X-KasGate-Prepaid value>' php example.php
 * Optional: KASGATE_GATEWAY_URL, KASGATE_ENDPOINT_PATH, KASGATE_ENCRYPTED=1, KASGATE_REQUEST_TARGET,
 * KASGATE_TIMEOUT_SECONDS. Exit codes: 0 ok, 1 request/protocol failure, 2 configuration error (including a missing
 * KASGATE_PREPAID_TOKEN).
 */

require_once __DIR__ . '/kasgate402.php';

use KasGate402\Config;
use KasGate402\KasGateError;

use function KasGate402\challengeSchemes;
use function KasGate402\fetchReceipt;
use function KasGate402\parseChallenge;
use function KasGate402\payWithPrepaid;
use function KasGate402\receiptTxid;
use function KasGate402\requestChallenge;

function main(): int
{
    try {
        $cfg = Config::fromEnv();
        $url = $cfg->endpointUrl();

        // Step 1: unpaid call -> 402 + PAYMENT-REQUIRED
        $first = requestChallenge($cfg);
        echo "[1/3] GET $url -> {$first->status}\n";
        if ($first->status !== 402) {
            throw new KasGateError("expected 402 Payment Required, got HTTP {$first->status}");
        }
        [$challenge, $source] = parseChallenge($first);
        $version = $challenge['x402Version'] ?? '?';
        echo "      PAYMENT-REQUIRED ($source): x402Version=$version schemes=" . implode(',', challengeSchemes($challenge)) . "\n";
        if (!$cfg->hasToken()) {
            throw new KasGateError('set KASGATE_PREPAID_TOKEN (a signed X-KasGate-Prepaid value) to run steps 2-3', 2);
        }

        // Step 2: retry with X-KasGate-Prepaid (+ optional Private 402 headers)
        $paid = payWithPrepaid($cfg);
        echo "[2/3] GET $url + X-KasGate-Prepaid -> {$paid->status}\n";
        if ($paid->status < 200 || $paid->status > 299) {
            throw new KasGateError("paid retry failed with HTTP {$paid->status}");
        }
        echo '      body: ' . trim(substr($paid->body, 0, 200)) . "\n";
        $txid = receiptTxid($paid);
        echo "      txid: $txid\n";

        // Step 3: fetch + check the signed receipt
        [$receipt, $receiptUrl] = fetchReceipt($cfg, $txid, $paid);
        echo "[3/3] GET $receiptUrl -> 200\n";
        echo "      receipt: scheme={$receipt['scheme']} txid={$receipt['txid']}\n";
        echo "      note: gateway_signature not verified here; see packages/buyer-sdk verify_receipt\n";
        echo "OK\n";
        return 0;
    } catch (KasGateError $e) {
        fwrite(STDERR, 'error: ' . $e->getMessage() . "\n");
        return $e->exitCode;
    }
}

exit(main());

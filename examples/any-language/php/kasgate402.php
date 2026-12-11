<?php
declare(strict_types=1);

/**
 * Thin KasGate HTTP 402 helper: PHP 8.1+, built-in stream wrapper only (no Composer packages, no ext-curl), testnet-10.
 *
 * 1. GET <gateway><endpoint>                      -> 402 + PAYMENT-REQUIRED (Base64 JSON) / JSON challenge body
 * 2. retry + X-KasGate-Prepaid: <token>           -> 200 + X-KasGate-Prepaid-Receipt (Base64 JSON with debitId)
 * 3. GET /v1/receipts/{txid}   (prepaid:<debitId>) -> signed kasgate-receipt-v1
 *
 * The token is the whole X-KasGate-Prepaid header value, Base64(JSON{nonce, signature}). Its signature covers a
 * single-use per-call debit challenge, so a fresh token is needed for every paid call (the Python SDK in
 * packages/buyer-sdk, KasGateClient.prepaid_request, signs it for you). This helper only sends the token: it never
 * signs, stores or prints it. HTTPS needs PHP's openssl extension (enabled in standard builds).
 */

namespace KasGate402;

const DEFAULT_GATEWAY_URL = 'https://gw-kasgate.dagvault.io';
const DEFAULT_ENDPOINT_PATH = '/p/kas-price';
const HEADER_PAYMENT_REQUIRED = 'PAYMENT-REQUIRED';
const HEADER_PREPAID = 'X-KasGate-Prepaid';
const HEADER_PREPAID_RECEIPT = 'X-KasGate-Prepaid-Receipt';
const HEADER_RESPONSE_HASH = 'X-KasGate-Response-Hash';
const HEADER_ENCRYPTED = 'X-KasGate-Encrypted'; // Private 402: exactly "1"
const HEADER_REQUEST_TARGET = 'X-KasGate-Request-Target'; // Private 402: optional routing hint
const RECEIPT_SCHEME = 'kasgate-receipt-v1';
// 64-hex on-chain txid, or prepaid:<uuid>: the only ids spliced into /v1/receipts/{txid}.
const TXID_PATTERN = '/\A(?:[0-9a-f]{64}|prepaid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\z/';

/** Failure with a process exit code: 1 = request/protocol failure, 2 = configuration error. */
final class KasGateError extends \RuntimeException
{
    public function __construct(string $message, public readonly int $exitCode = 1)
    {
        parent::__construct($message);
    }
}

/** Never print the token: it is excluded from var_dump/print_r and from __toString. */
final class Config
{
    public function __construct(
        public readonly string $gatewayUrl,
        public readonly string $endpointPath,
        private readonly ?string $prepaidToken,
        public readonly bool $encrypted,
        public readonly ?string $requestTarget,
        public readonly float $timeout,
    ) {
    }

    public function endpointUrl(): string
    {
        return $this->gatewayUrl . $this->endpointPath;
    }

    public function hasToken(): bool
    {
        return $this->prepaidToken !== null;
    }

    public function token(): string
    {
        return $this->prepaidToken ?? throw new KasGateError('KASGATE_PREPAID_TOKEN is not set', 2);
    }

    public function __debugInfo(): array
    {
        return ['endpoint' => $this->endpointUrl()];
    }

    /** @param array<string, string|false>|null $env */
    public static function fromEnv(?array $env = null): self
    {
        $get = static function (string $name) use ($env): string {
            $value = $env === null ? getenv($name) : ($env[$name] ?? false);
            return $value === false ? '' : trim((string) $value);
        };
        $base = rtrim($get('KASGATE_GATEWAY_URL') ?: DEFAULT_GATEWAY_URL, '/');
        $path = $get('KASGATE_ENDPOINT_PATH') ?: DEFAULT_ENDPOINT_PATH;
        if ($path[0] !== '/') {
            $path = '/' . $path;
        }
        // The token rides in a header: never send it over cleartext HTTP to a remote host.
        if (!str_starts_with($base, 'https://') && !preg_match('#\Ahttp://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?(/|\z)#', $base)) {
            throw new KasGateError('KASGATE_GATEWAY_URL must be https:// (http:// is only allowed for localhost)', 2);
        }
        $target = $get('KASGATE_REQUEST_TARGET');
        if (preg_match('/[[:cntrl:]]/', $target)) {
            throw new KasGateError('KASGATE_REQUEST_TARGET contains control characters', 2);
        }
        $timeoutText = $get('KASGATE_TIMEOUT_SECONDS') ?: '20';
        if (!is_numeric($timeoutText) || (float) $timeoutText <= 0) {
            throw new KasGateError('KASGATE_TIMEOUT_SECONDS must be a positive number', 2);
        }
        $token = $get('KASGATE_PREPAID_TOKEN');
        return new self(
            $base,
            $path,
            $token === '' ? null : $token,
            in_array(strtolower($get('KASGATE_ENCRYPTED')), ['1', 'true', 'yes'], true),
            $target === '' ? null : $target,
            (float) $timeoutText,
        );
    }
}

/** A finished HTTP response; header names are lower-cased. */
final class Reply
{
    /** @param array<string, string> $headers */
    public function __construct(public readonly int $status, public readonly array $headers, public readonly string $body)
    {
    }

    public function header(string $name): string
    {
        return $this->headers[strtolower($name)] ?? '';
    }
}

/**
 * GET with an explicit timeout; redirects are never followed (a 3xx must not carry the token elsewhere).
 *
 * @param array<string, string> $headers
 */
function httpGet(string $url, array $headers, float $timeout): Reply
{
    $lines = [];
    foreach ($headers as $name => $value) {
        $lines[] = $name . ': ' . $value;
    }
    $context = stream_context_create(['http' => [
        'method' => 'GET',
        'header' => implode("\r\n", $lines),
        'timeout' => $timeout,
        'follow_location' => 0,
        'ignore_errors' => true, // keep the body of 4xx/5xx responses
        'protocol_version' => 1.1,
    ]]);
    $body = @file_get_contents($url, false, $context);
    /** @var list<string> $responseHeaders set by file_get_contents in this scope */
    $responseHeaders = $http_response_header ?? [];
    if ($body === false || $responseHeaders === []) {
        throw new KasGateError("GET $url failed: no response (timeout or connection error)");
    }
    $status = 0;
    $parsed = [];
    foreach ($responseHeaders as $line) {
        if (preg_match('#^HTTP/\S+\s+(\d{3})#', $line, $m)) {
            $status = (int) $m[1];
            $parsed = []; // keep only the last response block
        } elseif (($pos = strpos($line, ':')) !== false) {
            $parsed[strtolower(substr($line, 0, $pos))] = trim(substr($line, $pos + 1));
        }
    }
    return new Reply($status, $parsed, $body);
}

/**
 * Optional Private 402 headers; sent on the 402 probe and on the paid retry.
 *
 * @return array<string, string>
 */
function private402Headers(Config $cfg): array
{
    $headers = [];
    if ($cfg->encrypted) {
        $headers[HEADER_ENCRYPTED] = '1';
    }
    if ($cfg->requestTarget !== null) {
        $headers[HEADER_REQUEST_TARGET] = $cfg->requestTarget;
    }
    return $headers;
}

/** Step 1: unpaid call; a payment-gated endpoint answers 402. */
function requestChallenge(Config $cfg): Reply
{
    return httpGet($cfg->endpointUrl(), private402Headers($cfg), $cfg->timeout);
}

/**
 * The PAYMENT-REQUIRED header is Base64 JSON (raw JSON is tolerated); prepaid-only endpoints send no header, so fall
 * back to the JSON body.
 *
 * @return array{0: array<string, mixed>, 1: string} [challenge, "header"|"body"]
 */
function parseChallenge(Reply $reply): array
{
    $header = trim($reply->header(HEADER_PAYMENT_REQUIRED));
    $json = $header === '' ? $reply->body : (str_starts_with($header, '{') ? $header : base64_decode($header, true));
    $challenge = is_string($json) ? json_decode($json, true) : null;
    if (!is_array($challenge) || array_is_list($challenge) && $challenge !== []) {
        throw new KasGateError('402 response carries no readable PAYMENT-REQUIRED header or JSON challenge');
    }
    return [$challenge, $header === '' ? 'body' : 'header'];
}

/**
 * @param array<string, mixed> $challenge
 * @return list<string>
 */
function challengeSchemes(array $challenge): array
{
    $entries = isset($challenge['accepts']) && is_array($challenge['accepts']) ? $challenge['accepts'] : [$challenge];
    $schemes = [];
    foreach ($entries as $entry) {
        if (is_array($entry) && isset($entry['scheme']) && is_string($entry['scheme'])) {
            $schemes[] = $entry['scheme'];
        }
    }
    return $schemes;
}

/** Step 2: retry the same request with the prepaid debit header. */
function payWithPrepaid(Config $cfg): Reply
{
    return httpGet($cfg->endpointUrl(), private402Headers($cfg) + [HEADER_PREPAID => $cfg->token()], $cfg->timeout);
}

/** Reject anything but a 64-hex txid or prepaid:<uuid>: the id is spliced into a URL path. */
function validateTxid(mixed $txid): string
{
    if (!is_string($txid) || !preg_match(TXID_PATTERN, $txid)) {
        throw new KasGateError('receipt id from the gateway has an unexpected format; refusing to use it in a URL');
    }
    return $txid;
}

/** prepaid:<debitId> from X-KasGate-Prepaid-Receipt. */
function receiptTxid(Reply $paid): string
{
    $header = trim($paid->header(HEADER_PREPAID_RECEIPT));
    if ($header === '') {
        throw new KasGateError('paid response has no ' . HEADER_PREPAID_RECEIPT . ' header');
    }
    $decoded = base64_decode($header, true);
    $receipt = $decoded === false ? null : json_decode($decoded, true);
    if (!is_array($receipt)) {
        throw new KasGateError(HEADER_PREPAID_RECEIPT . ' header is malformed');
    }
    if (($receipt['status'] ?? null) !== 'debited') {
        throw new KasGateError('prepaid debit status is ' . json_encode($receipt['status'] ?? null) . ', expected "debited"');
    }
    $debitId = $receipt['debitId'] ?? null;
    return validateTxid(is_string($debitId) ? 'prepaid:' . $debitId : null);
}

function receiptUrl(Config $cfg, string $txid): string
{
    return $cfg->gatewayUrl . '/v1/receipts/' . rawurlencode(validateTxid($txid));
}

/**
 * Step 3: GET /v1/receipts/{txid} and run the checks that need no key material: scheme, txid and, when the paid
 * response carried X-KasGate-Response-Hash, the response hash. gateway_signature is NOT verified here; use
 * verify_receipt from packages/buyer-sdk (or verifyReceipt from packages/js-client) for that.
 *
 * @return array{0: array<string, mixed>, 1: string} [receipt, url]
 */
function fetchReceipt(Config $cfg, string $txid, ?Reply $paid = null): array
{
    $url = receiptUrl($cfg, $txid);
    $reply = httpGet($url, [], $cfg->timeout);
    if ($reply->status !== 200) {
        throw new KasGateError("GET $url -> {$reply->status} (receipt not available)");
    }
    $receipt = json_decode($reply->body, true);
    if (!is_array($receipt)) {
        throw new KasGateError('receipt response is not JSON');
    }
    if (($receipt['scheme'] ?? null) !== RECEIPT_SCHEME) {
        throw new KasGateError('receipt scheme is not ' . RECEIPT_SCHEME);
    }
    if (($receipt['txid'] ?? null) !== $txid) {
        throw new KasGateError('receipt txid does not match the requested txid');
    }
    $expected = $paid === null ? '' : strtolower($paid->header(HEADER_RESPONSE_HASH));
    if ($expected !== '' && ($receipt['response_sha256'] ?? null) !== $expected) {
        throw new KasGateError('receipt response_sha256 does not match X-KasGate-Response-Hash');
    }
    return [$receipt, $url];
}

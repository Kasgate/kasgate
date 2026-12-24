/** Typed errors. Every error this SDK raises on purpose derives from KasGateError. */

export class KasGateError extends Error {
  constructor(message: string, options?: ErrorOptions) {
    super(message, options);
    this.name = new.target.name;
    Object.setPrototypeOf(this, new.target.prototype);
  }
}

export class ConfigurationError extends KasGateError {
}

export class InvalidChallengeError extends KasGateError {
}

export class ProtocolMismatchError extends InvalidChallengeError {
}

export class NetworkMismatchError extends InvalidChallengeError {
}

export class FeeSplitMismatchError extends InvalidChallengeError {
}

export class ChallengeExpiredError extends InvalidChallengeError {
}

export class UnexpectedRecipientError extends InvalidChallengeError {
}

export interface PriceDriftDetails {
  quotedPriceSompi?: number;
  expectedPriceSompi?: number | null;
  maxAllowedPriceSompi?: number;
  status?: number;
}

export class PriceDriftExceededError extends KasGateError {
  readonly quotedPriceSompi?: number;
  readonly expectedPriceSompi?: number | null;
  readonly maxAllowedPriceSompi?: number;
  readonly status?: number;

  constructor(message: string, details: PriceDriftDetails = {}) {
    super(message);
    this.name = "PriceDriftExceededError";
    this.quotedPriceSompi = details.quotedPriceSompi;
    this.expectedPriceSompi = details.expectedPriceSompi;
    this.maxAllowedPriceSompi = details.maxAllowedPriceSompi;
    this.status = details.status;
  }
}

export class PriceCapExceededError extends KasGateError {
  readonly amountSompi: bigint;
  readonly capSompi: bigint;
  constructor(amountSompi: bigint, capSompi: bigint) {
    super(`quoted price ${amountSompi} sompi exceeds the spend cap of ${capSompi} sompi`);
    this.amountSompi = amountSompi;
    this.capSompi = capSompi;
  }
}

export type LocalSpendCapCode = "max_per_call" | "daily_limit";

export interface LocalSpendCapErrorDetails {
  code: LocalSpendCapCode;
  amountSompi: bigint;
  capSompi: bigint;
  spentTodaySompi?: bigint | null;
}

function sompiToKasText(sompi: bigint): string {
  const whole = sompi / 100_000_000n;
  const frac = sompi % 100_000_000n;
  if (frac === 0n) return whole.toString();
  return `${whole.toString()}.${frac.toString().padStart(8, "0").replace(/0+$/, "")}`;
}

/** Client-side local spend cap exceeded (KASGATE_MAX_PER_CALL_KAS or KASGATE_DAILY_LIMIT_KAS). Nothing was signed. */
export class LocalSpendCapError extends KasGateError {
  readonly code: LocalSpendCapCode;
  readonly amountSompi: bigint;
  readonly capSompi: bigint;
  readonly spentTodaySompi: bigint | null;
  readonly amountKas: string;
  readonly capKas: string;
  readonly spentTodayKas: string | null;

  constructor(details: LocalSpendCapErrorDetails) {
    const amountKas = sompiToKasText(details.amountSompi);
    const capKas = sompiToKasText(details.capSompi);
    const spentTodaySompi = details.spentTodaySompi ?? null;
    const spentTodayKas = spentTodaySompi !== null ? sompiToKasText(spentTodaySompi) : null;
    const message =
      details.code === "max_per_call"
        ? `local spend cap exceeded (max_per_call): payment ${amountKas} KAS (${details.amountSompi} sompi) exceeds max per-call limit of ${capKas} KAS (${details.capSompi} sompi)`
        : `local spend cap exceeded (daily_limit): payment ${amountKas} KAS (${details.amountSompi} sompi) plus spent today ${spentTodayKas ?? "0"} KAS exceeds UTC daily limit of ${capKas} KAS (${details.capSompi} sompi)`;
    super(message);
    this.code = details.code;
    this.amountSompi = details.amountSompi;
    this.capSompi = details.capSompi;
    this.spentTodaySompi = spentTodaySompi;
    this.amountKas = amountKas;
    this.capKas = capKas;
    this.spentTodayKas = spentTodayKas;
  }
}

/** Session budget cap (MCP SpendBudget / BudgetError). */
export class BudgetExceededError extends KasGateError {
  readonly amountSompi: bigint;
  readonly remainingSompi: bigint;
  constructor(amountSompi: bigint, remainingSompi: bigint) {
    super(
      `quoted price ${amountSompi} sompi exceeds the remaining session budget of ${remainingSompi} sompi`,
    );
    this.amountSompi = amountSompi;
    this.remainingSompi = remainingSompi;
  }
}

export class InsufficientFundsError extends KasGateError {
}

export class DustChangeError extends InsufficientFundsError {
}

export class TransactionBuildError extends KasGateError {
}

export class ChannelProtocolError extends KasGateError {}

/** The network is not testnet-10 (kasgate-channels-v1 has no mainnet contract). */
export class ChannelNetworkError extends ChannelProtocolError {}

/** A capacity or spend circuit breaker refused the channel before any coin moved. */
export class ChannelCapacityError extends KasGateError {}

/** Local channel state is missing, inconsistent with the chain, or blocks a second funding. */
export class ChannelStateError extends KasGateError {}

/** The gateway answered a channel request with a non-success status (`GET /v1/channels/params` or `POST /v1/channels`). */
export class ChannelGatewayError extends ChannelProtocolError {
  readonly status: number;
  readonly code: string;
  readonly detail: string;
  constructor(status: number, code: string, detail: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

export class ChannelTransactionError extends TransactionBuildError {}

/** The injected `ChannelSigner` returned a transaction that is not exactly the one it was given (plus valid signatures). */
export class ChannelSignerError extends ChannelTransactionError {}

export class NetworkFeeTooHighError extends TransactionBuildError {
  readonly feeSompi: bigint;
  readonly capSompi: bigint;
  constructor(feeSompi: bigint, capSompi: bigint) {
    super(`network fee ${feeSompi} sompi exceeds max_network_fee_sompi=${capSompi}`);
    this.feeSompi = feeSompi;
    this.capSompi = capSompi;
  }
}

export class RpcError extends KasGateError {
}

export class PaymentRejectedError extends KasGateError {
  readonly statusCode: number;
  readonly code: string;
  readonly response: Response | undefined;
  constructor(statusCode: number, code: string, message: string, response?: Response) {
    super(`payment rejected (${statusCode} ${code}): ${message}`);
    this.statusCode = statusCode;
    this.code = code;
    this.response = response;
  }
}

export class PaymentReplayedError extends PaymentRejectedError {
}

export class PaymentExpiredError extends PaymentRejectedError {
}

export class InsufficientPrepaidBalanceError extends PaymentRejectedError {
}

export class InvalidBalanceSignatureError extends PaymentRejectedError {
}

export class PaymentStatusUnknownError extends KasGateError {
  readonly txId: string;
  constructor(message: string, txId: string) {
    super(message);
    this.txId = txId;
  }

  static afterSignedRequest(txId: string): PaymentStatusUnknownError {
    return new PaymentStatusUnknownError(
      `paid request failed after the payment may have been sent (txid ${txId}). The gateway may still settle and deliver; recover the result with GET /v1/receipts/${txId} or by retrying the same request (idempotent for this txid).`,
      txId,
    );
  }
}

export class PaymentReceiptError extends KasGateError {
  readonly response: Response | undefined;
  readonly txId: string | undefined;
  constructor(message: string, response?: Response, txId?: string) {
    super(message);
    this.response = response;
    this.txId = txId;
  }
}

export class ResponseHashMismatchError extends KasGateError {
  readonly responseSha256: string;
  readonly responseHashHeader: string;
  constructor(responseSha256: string, responseHashHeader: string) {
    super(
      `X-KasGate-Response-Hash ${JSON.stringify(responseHashHeader)} does not match SHA-256 of the response body ${responseSha256}`,
    );
    this.responseSha256 = responseSha256;
    this.responseHashHeader = responseHashHeader;
  }
}

export class ReceiptInvalid extends KasGateError {
  constructor(message = "kasgate-receipt-v1 is invalid") {
    super(message);
  }
}

export class ReceiptMissing extends KasGateError {
  constructor(message = "kasgate-receipt-v1 is missing from the header, trailer, and GET /v1/receipts/{txid}") {
    super(message);
  }
}

/** Base class for kasgate-private-402-v1 (Private 402) failures. */
export class PrivateModeError extends KasGateError {}

/**
 * privateMode is on but the endpoint publishes no usable private402 key, or the
 * method cannot be encrypted (HEAD, OPTIONS). Nothing was sent in plaintext.
 */
export class PrivateModeUnavailable extends PrivateModeError {}

/**
 * Two visible copies of private402 (PAYMENT-REQUIRED, the 402 body, the directory,
 * the catalog) differ, or a pinned seller_pub/kid differs from the gateway's copy.
 * The call fails closed before anything is paid.
 */
export class PrivateKeyMismatch extends PrivateModeError {}

/**
 * The request was encrypted, and a non-402 response either lacks
 * `X-KasGate-Encrypted: 1` or fails decryption or AAD verification. The body is
 * never returned as data. `status` is the HTTP status; `code` is the gateway
 * error code from a plaintext JSON error body, or null.
 */
export class PrivateResponseInvalid extends PrivateModeError {
  readonly status: number;
  readonly code: string | null;
  readonly response: Response | undefined;
  constructor(status: number, code: string | null, message: string, response?: Response) {
    super(`private response invalid (HTTP ${status}${code === null ? "" : `, ${code}`}): ${message}`);
    this.status = status;
    this.code = code;
    this.response = response;
  }
}

/** An envelope, key or inner plaintext failed a kasgate-private-402-v1 check. */
export class PrivateEnvelopeError extends PrivateModeError {
  /** Set when the envelope parsed and only an unknown field was the fault. */
  readonly envelope: import("./private402.js").PrivateEnvelope | undefined;
  constructor(message: string, envelope?: import("./private402.js").PrivateEnvelope) {
    super(message);
    this.envelope = envelope;
  }
}

/** Extract (code, message) from an X402ErrorBody JSON body, tolerating anything else. */
export function errorDetailsFromText(text: string): [string, string] {
  try {
    let body: unknown = JSON.parse(text);
    if (isRecord(body) && isRecord(body.detail)) body = body.detail;
    if (isRecord(body)) {
      return [String(body.error ?? "unknown"), String(body.message ?? "").slice(0, 500)];
    }
    return ["unknown", String(body).slice(0, 200)];
  } catch {
    return ["unknown", text.slice(0, 200)];
  }
}

export async function errorDetails(response: Response): Promise<[string, string]> {
  return errorDetailsFromText(await response.clone().text());
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** x402 header models and fee-split helpers, matching packages/buyer-sdk/kasgate_client/protocol.py. */

import {
  BPS_DENOMINATOR,
  DEFAULT_MIN_OUTPUT_SOMPI,
  GATEWAY_MAX_HEADER_BYTES,
  GATEWAY_MAX_RAW_TX_CHARS,
  KASPA_ADDRESS_RE,
  NONCE_RE,
  PAYMENT_PAYLOAD_PREFIX,
  MAX_ADVERTISED_FEE_BPS,
  PLATFORM_FEE_BPS,
  SCHNORR_HEX_RE,
  SOMPI_PER_KAS,
  SOMPI_STR_RE,
  TX_ID_RE,
  X402_SCHEME,
} from "./constants.js";

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function exactKeys(value: Record<string, unknown>, keys: readonly string[]): boolean {
  const own = Object.keys(value);
  return own.length === keys.length && keys.every((key) => own.includes(key));
}

export function normalizeAddress(value: string): string {
  const address = value.trim().toLowerCase();
  if (!KASPA_ADDRESS_RE.test(address)) {
    throw new Error("invalid Kaspa address");
  }
  return address;
}

export function normalizeTxId(value: string): string {
  const txId = value.trim().toLowerCase();
  if (!TX_ID_RE.test(txId)) {
    throw new Error("txId must be 64 lowercase hex characters");
  }
  return txId;
}

export function isSompiStr(value: unknown): value is string {
  return typeof value === "string" && SOMPI_STR_RE.test(value);
}

export function isBalanceStr(value: unknown): value is string {
  return typeof value === "string" && /^(?:0|[1-9][0-9]{0,17})$/.test(value);
}

export function parseSompi(value: unknown): bigint {
  if (!isSompiStr(value) && !isBalanceStr(value)) {
    throw new Error("sompi must be a canonical decimal string");
  }
  return BigInt(value);
}

export function minPriceSompi(minOutputSompi: bigint = DEFAULT_MIN_OUTPUT_SOMPI): bigint {
  return 3n * minOutputSompi;
}

/**
 * Return [merchantSompi, feeSompi] under CONTRACT v2.1 / v2.3.
 * fee = max(ceil(total * feeBps / 10_000), minOutputSompi); merchant = total - fee. feeBps is 150 for a legacy
 * v1 challenge (the default) or the advertised extra.feeBps of a fee version 2 challenge (100).
 */
export function computeFeeSplit(
  totalSompi: bigint,
  minOutputSompi: bigint = DEFAULT_MIN_OUTPUT_SOMPI,
  feeBps: bigint = PLATFORM_FEE_BPS,
): [bigint, bigint] {
  if (totalSompi <= 0n) throw new Error("total_sompi must be positive");
  if (minOutputSompi < 1n) throw new Error("min_output_sompi must be >= 1");
  if (feeBps < 0n || feeBps > MAX_ADVERTISED_FEE_BPS) throw new Error("fee_bps must be in 0..150");
  const percentageFee = (totalSompi * feeBps + BPS_DENOMINATOR - 1n) / BPS_DENOMINATOR;
  const fee = percentageFee > minOutputSompi ? percentageFee : minOutputSompi;
  const merchant = totalSompi - fee;
  if (merchant < 2n * minOutputSompi) {
    throw new Error(
      `price ${totalSompi} sompi leaves a merchant output below ${2n * minOutputSompi} sompi ` +
        `(2 * min_output_sompi); minimum price is ${minPriceSompi(minOutputSompi)} sompi`,
    );
  }
  return [merchant, fee];
}

export function paymentPayload(nonce: string): Uint8Array {
  return new TextEncoder().encode(`${PAYMENT_PAYLOAD_PREFIX}${nonce}`);
}

export function payerProofMessage(nonce: string, txId: string): string {
  return `${PAYMENT_PAYLOAD_PREFIX}${nonce}:${txId}`;
}

export function normaliseProof(value: string): string {
  const text = value.trim();
  if (/^[0-9a-fA-F]{128}$/.test(text)) return text.toLowerCase();
  try {
    const raw = Uint8Array.from(Buffer.from(text, "base64"));
    const bytes = raw.length === 65 ? raw.subarray(1) : raw;
    if (bytes.length === 64) {
      return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    }
  } catch {
    /* keep original */
  }
  return value;
}

export function kasToSompi(value: string | number | bigint): bigint {
  const text = typeof value === "bigint" ? value.toString() : String(value).trim();
  if (!/^[0-9]+(?:\.[0-9]+)?$/.test(text)) {
    throw new Error(`invalid KAS amount: ${value}`);
  }
  const [whole = "0", frac = ""] = text.split(".");
  if (frac.length > 8) throw new Error("KAS amount has more than 8 decimal places");
  const padded = frac.padEnd(8, "0");
  const sompi = BigInt(whole) * SOMPI_PER_KAS + BigInt(padded || "0");
  if (sompi <= 0n) throw new Error("KAS amount must be a positive finite number");
  return sompi;
}

export function sompiToKas(sompi: bigint): string {
  const negative = sompi < 0n;
  const abs = negative ? -sompi : sompi;
  const whole = abs / SOMPI_PER_KAS;
  const frac = (abs % SOMPI_PER_KAS).toString().padStart(8, "0").replace(/0+$/, "");
  const body = frac.length === 0 ? whole.toString() : `${whole}.${frac}`;
  return negative ? `-${body}` : body;
}

export function encodeHeader(payload: unknown): string {
  return Buffer.from(JSON.stringify(payload), "utf8").toString("base64");
}

export function decodeHeaderBytes(value: string): Uint8Array {
  if (!value || value.length > GATEWAY_MAX_HEADER_BYTES) {
    throw new Error("header missing or too large");
  }
  const trimmed = value.trim();
  if (!/^[A-Za-z0-9+/]+={0,2}$/.test(trimmed)) {
    throw new Error("header is not valid Base64");
  }
  const raw = Buffer.from(trimmed, "base64");
  // Reject non-canonical / missing padding by re-encoding.
  if (raw.toString("base64") !== trimmed) {
    throw new Error("header is not valid Base64");
  }
  return new Uint8Array(raw);
}

export function decodeHeaderJson(value: string): unknown {
  const raw = decodeHeaderBytes(value);
  try {
    return JSON.parse(Buffer.from(raw).toString("utf8"));
  } catch (err) {
    throw new Error("header is not valid JSON", { cause: err });
  }
}

export interface PlatformFee {
  feeTo: string;
  feeAmount: string;
}

export interface PaymentRequiredExtra {
  /** USD-priced endpoints only (with quotedAt). */
  kasUsdRate?: string;
  quotedAt?: string;
  /** Fee version 2 challenges only: validated by advertisedFeeBps (fail closed). Kept as received. */
  feeVersion?: unknown;
  feeBps?: unknown;
}

export interface PaymentRequired {
  x402Version: number;
  scheme: string;
  network: string;
  asset: string;
  amount: string;
  payTo: string;
  platformFee: PlatformFee;
  nonce: string;
  expiresAt: string;
  extra?: PaymentRequiredExtra;
}

export interface PaymentSignature {
  txId: string;
  rawTx: string;
  payerAddress: string;
  nonce: string;
  payerProof: string;
}

export interface PaymentResponse {
  txId: string;
  settled: true;
  network: string;
  usdValueAtSettlement: string;
  extensions?: {
    kasgate?: { receipt?: unknown; platformFeeSompi?: string; [key: string]: unknown };
    kaspa?: unknown;
    [key: string]: unknown;
  };
}

export function parsePlatformFee(value: unknown): PlatformFee {
  if (!isRecord(value) || typeof value.feeTo !== "string" || typeof value.feeAmount !== "string") {
    throw new Error("platformFee is missing feeTo or feeAmount");
  }
  if (!isSompiStr(value.feeAmount)) throw new Error("platformFee.feeAmount is not a sompi string");
  return { feeTo: normalizeAddress(value.feeTo), feeAmount: value.feeAmount };
}

function parseExtra(value: unknown): PaymentRequiredExtra | undefined {
  if (value === undefined || value === null) return undefined;
  if (!isRecord(value)) throw new Error("extra is not a PaymentRequiredExtra");
  const out: PaymentRequiredExtra = {};
  const hasRate = value.kasUsdRate !== undefined || value.quotedAt !== undefined;
  if (hasRate) {
    if (typeof value.kasUsdRate !== "string" || typeof value.quotedAt !== "string") {
      throw new Error("extra is not a PaymentRequiredExtra");
    }
    if (!/^[0-9]+(?:\.[0-9]+)?$/.test(value.kasUsdRate)) throw new Error("invalid kasUsdRate");
    out.kasUsdRate = value.kasUsdRate;
    out.quotedAt = value.quotedAt;
  }
  if (value.feeVersion !== undefined) out.feeVersion = value.feeVersion;
  if (value.feeBps !== undefined) out.feeBps = value.feeBps;
  if (!hasRate && out.feeVersion === undefined && out.feeBps === undefined) {
    throw new Error("extra is not a PaymentRequiredExtra");
  }
  return out;
}

export function parsePaymentRequired(data: unknown): PaymentRequired {
  if (!isRecord(data)) throw new Error("PAYMENT-REQUIRED is not an object");
  if (typeof data.x402Version !== "number" || !Number.isInteger(data.x402Version)) {
    throw new Error("x402Version must be an integer");
  }
  for (const key of ["scheme", "network", "asset", "amount", "payTo", "nonce", "expiresAt"] as const) {
    if (typeof data[key] !== "string") throw new Error(`${key} must be a string`);
  }
  const amount = data.amount as string;
  const nonce = data.nonce as string;
  const expiresAt = data.expiresAt as string;
  if (!isSompiStr(amount)) throw new Error("amount is not a sompi string");
  if (!NONCE_RE.test(nonce)) throw new Error("nonce must be 32 lowercase hex characters");
  if (Number.isNaN(Date.parse(expiresAt))) throw new Error("expiresAt is not a valid timestamp");
  return {
    x402Version: data.x402Version,
    scheme: data.scheme as string,
    network: data.network as string,
    asset: data.asset as string,
    amount,
    payTo: normalizeAddress(data.payTo as string),
    platformFee: parsePlatformFee(data.platformFee),
    nonce,
    expiresAt,
    extra: parseExtra(data.extra),
  };
}

/** The kaspa-exact-v1 terms of a CONTRACT v2.10 x402 v2 envelope. */
export function kasgateV1Entry(envelope: Record<string, unknown>): Record<string, unknown> {
  const accepts = envelope.accepts;
  if (!Array.isArray(accepts)) {
    throw new Error("PAYMENT-REQUIRED accepts must be a list");
  }
  const entries = accepts.filter(
    (entry): entry is Record<string, unknown> => isRecord(entry) && entry.scheme === X402_SCHEME,
  );
  if (entries.length !== 1) {
    throw new Error("PAYMENT-REQUIRED must offer exactly one kaspa-exact-v1 entry");
  }
  const entry = { ...entries[0] };
  for (const [key, item] of Object.entries(entry)) {
    if (key in envelope && JSON.stringify(envelope[key]) !== JSON.stringify(item)) {
      throw new Error(`PAYMENT-REQUIRED top-level ${key} does not match its kaspa-exact-v1 entry`);
    }
  }
  entry.x402Version = envelope.x402Version;
  return entry;
}

export function paymentRequiredFromHeader(value: string): PaymentRequired {
  const data = decodeHeaderJson(value);
  if (isRecord(data) && "accepts" in data) {
    return parsePaymentRequired(kasgateV1Entry(data));
  }
  return parsePaymentRequired(data);
}

/** Body fallback: a 402 JSON body may carry the same terms in `accepts` or as a flat object. */
export function paymentRequiredFromBody(body: unknown): PaymentRequired | undefined {
  if (!isRecord(body)) return undefined;
  try {
    if ("accepts" in body) return parsePaymentRequired(kasgateV1Entry(body));
    if (body.scheme === X402_SCHEME || (isRecord(body.resource) && "accepts" in body)) {
      return parsePaymentRequired("accepts" in body ? kasgateV1Entry(body) : body);
    }
    if (typeof body.amount === "string" && typeof body.payTo === "string" && isRecord(body.platformFee)) {
      return parsePaymentRequired(body);
    }
  } catch {
    return undefined;
  }
  return undefined;
}

export function totalSompi(challenge: PaymentRequired): bigint {
  return BigInt(challenge.amount);
}

export function feeSompi(challenge: PaymentRequired): bigint {
  return BigInt(challenge.platformFee.feeAmount);
}

export function merchantSompi(challenge: PaymentRequired): bigint {
  return totalSompi(challenge) - feeSompi(challenge);
}

export function paymentSignatureFromFields(fields: PaymentSignature): PaymentSignature {
  if (fields.rawTx.length < 2 || fields.rawTx.length > GATEWAY_MAX_RAW_TX_CHARS) {
    throw new Error("rawTx length is outside the gateway limit");
  }
  const payerProof = normaliseProof(fields.payerProof);
  if (!SCHNORR_HEX_RE.test(payerProof)) throw new Error("payerProof must be 128 hex characters");
  if (!NONCE_RE.test(fields.nonce)) throw new Error("nonce must be 32 lowercase hex characters");
  return {
    txId: normalizeTxId(fields.txId),
    rawTx: fields.rawTx,
    payerAddress: normalizeAddress(fields.payerAddress),
    nonce: fields.nonce,
    payerProof,
  };
}

export function paymentSignatureToHeader(signature: PaymentSignature): string {
  const canonical = paymentSignatureFromFields(signature);
  return encodeHeader({
    txId: canonical.txId,
    rawTx: canonical.rawTx,
    payerAddress: canonical.payerAddress,
    nonce: canonical.nonce,
    payerProof: canonical.payerProof,
  });
}

export function paymentResponseFromHeader(value: string): PaymentResponse {
  const data = decodeHeaderJson(value);
  if (!isRecord(data)) throw new Error("PAYMENT-RESPONSE is not an object");
  if (data.settled !== true) throw new Error("PAYMENT-RESPONSE.settled must be true");
  if (typeof data.network !== "string" || typeof data.txId !== "string") {
    throw new Error("PAYMENT-RESPONSE is missing txId or network");
  }
  const usd = data.usdValueAtSettlement;
  if (typeof usd !== "string" && typeof usd !== "number") {
    throw new Error("usdValueAtSettlement is missing");
  }
  const usdText = typeof usd === "number" ? String(usd) : usd;
  if (!/^[0-9]+(?:\.[0-9]{1,8})?$/.test(usdText)) {
    throw new Error("usdValueAtSettlement is not a valid decimal");
  }
  const extensions = isRecord(data.extensions) ? data.extensions : undefined;
  return {
    txId: normalizeTxId(data.txId),
    settled: true,
    network: data.network,
    usdValueAtSettlement: usdText,
    ...(extensions === undefined ? {} : { extensions }),
  };
}

export function bytesToHex(bytes: Uint8Array): string {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

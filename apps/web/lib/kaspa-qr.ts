import { KASPA_NETWORK, MAX_SOMPI, SOMPI_PER_KAS } from "./config";
import { isKaspaPayAddress } from "./kasgate-pay";
import { encodeQr, qrSvgPath } from "./qr";
import type { KaspaNetwork } from "./types";

/**
 * Universal local kaspa: QR code and URI utilities.
 *
 * Security and correctness invariants:
 * - Pure BigInt sompi to decimal KAS formatting (zero IEEE-754 floating point drift).
 * - Never double-prefixes kaspa:kaspa: or kaspa:kaspatest:; validates exact network HRP.
 * - Optional &message= parameter is strictly printable ASCII and at most 64 bytes.
 * - Fail-closed atomic two-output stablecoin rule: refuses to build a single-output QR URI
 *   for any multi-output / atomic two-output stablecoin checkout.
 * - Zero third-party remote QR APIs: generates crisp local inline SVG paths using ./qr.
 */

export const MAX_QR_MESSAGE_BYTES = 64;
export const MIN_QR_QUIET_ZONE = 4;

const DOUBLE_PREFIX_RE = /^(?:kaspa|kaspatest|kaspadev|kaspasim):(?:kaspa|kaspatest|kaspadev|kaspasim):/i;
const MAINNET_ADDR_RE = /^kaspa:[a-z0-9]{61,63}$/;
const TESTNET_ADDR_RE = /^kaspatest:[a-z0-9]{61,63}$/;
const PRINTABLE_ASCII_RE = /^[\x20-\x7e]+$/;

export class AtomicTwoOutputQrRefusalError extends Error {
  readonly code = "atomic_two_output_single_qr_refused" as const;

  constructor(
    message = "Single output QR codes are disabled for atomic two output stablecoin checkouts. Both outputs must be sent in ONE Kaspa transaction.",
  ) {
    super(message);
    this.name = "AtomicTwoOutputQrRefusalError";
  }
}

export function expectedKaspaHrp(network: KaspaNetwork = KASPA_NETWORK): "kaspa:" | "kaspatest:" {
  return network === "kaspa:mainnet" ? "kaspa:" : "kaspatest:";
}

/** Parses positive integer sompi into BigInt without floating point rounding. */
export function toBigIntSompi(value: bigint | string | number): bigint {
  let sompi: bigint;
  if (typeof value === "bigint") {
    sompi = value;
  } else if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) {
      throw new Error("Sompi number must be a safe integer.");
    }
    sompi = BigInt(value);
  } else if (typeof value === "string") {
    const trimmed = value.trim();
    if (!/^[0-9]{1,18}$/.test(trimmed)) {
      throw new Error("Sompi string must contain 1 to 18 decimal digits.");
    }
    sompi = BigInt(trimmed);
  } else {
    throw new Error("Unsupported sompi value.");
  }

  if (sompi <= 0n) {
    throw new Error("Sompi amount must be greater than zero.");
  }
  if (sompi > MAX_SOMPI) {
    throw new Error("Sompi amount exceeds maximum supported supply.");
  }
  return sompi;
}

/**
 * Exact BigInt sompi to decimal KAS formatting (1 KAS = 100,000,000 sompi).
 * Trims trailing fractional zeros cleanly:
 *   100_000_000n -> "1"
 *   150_000_000n -> "1.5"
 *   1n           -> "0.00000001"
 */
export function formatSompiAsKas(value: bigint | string | number): string {
  const sompi = toBigIntSompi(value);
  const whole = sompi / SOMPI_PER_KAS;
  const remainder = sompi % SOMPI_PER_KAS;
  if (remainder === 0n) return whole.toString();
  const frac = remainder.toString().padStart(8, "0").replace(/0+$/, "");
  return `${whole.toString()}.${frac}`;
}

/**
 * Validates and normalizes a Kaspa address for the expected network.
 * Rejects double-prefixed addresses and mismatched network prefixes.
 */
export function validateKaspaQrAddress(address: string, network: KaspaNetwork = KASPA_NETWORK): string {
  if (typeof address !== "string") {
    throw new Error("Kaspa address must be a string.");
  }
  const normalized = address.trim().toLowerCase();
  if (!normalized) {
    throw new Error("Kaspa address is required.");
  }
  if (DOUBLE_PREFIX_RE.test(normalized)) {
    throw new Error("Kaspa address must not be double prefixed.");
  }
  const hrp = expectedKaspaHrp(network);
  if (!normalized.startsWith(hrp)) {
    throw new Error(`Kaspa address must start with ${hrp} for ${network}.`);
  }
  const pattern = network === "kaspa:mainnet" ? MAINNET_ADDR_RE : TESTNET_ADDR_RE;
  if (!pattern.test(normalized) || !isKaspaPayAddress(normalized, network)) {
    throw new Error("Invalid Kaspa address format or checksum.");
  }
  return normalized;
}

/** Validates an optional QR URI message: strictly printable ASCII and <= 64 UTF-8 bytes. */
export function validateQrMessage(message: string): string {
  if (typeof message !== "string") {
    throw new Error("QR message must be a string.");
  }
  const trimmed = message.trim();
  if (!trimmed) {
    throw new Error("QR message cannot be empty when provided.");
  }
  if (!PRINTABLE_ASCII_RE.test(trimmed)) {
    throw new Error("QR message must contain only printable ASCII characters.");
  }
  const byteLength = new TextEncoder().encode(trimmed).length;
  if (byteLength > MAX_QR_MESSAGE_BYTES) {
    throw new Error(`QR message must be at most ${MAX_QR_MESSAGE_BYTES} bytes.`);
  }
  return trimmed;
}

export interface KaspaQrRequest {
  address: string;
  amountSompi: bigint | string | number;
  network?: KaspaNetwork;
  /** Optional ASCII message (<= 64 bytes), included ONLY when explicitly provided. */
  message?: string;
  /** Fail-closed guard: refuses single-output QR URI when true. */
  isAtomicTwoOutput?: boolean;
  /** Fail-closed guard: refuses single-output QR URI when greater than 1. */
  outputCount?: number;
}

/**
 * Builds a canonical single-output Kaspa payment URI:
 *   <address>?amount=<exact_kas_decimal>[&message=<url_encoded_ascii>]
 *
 * Refuses (fail-closed) if invoked for an atomic two-output stablecoin checkout.
 */
export function buildKaspaQrUri(request: KaspaQrRequest): string {
  // Fail closed: when an output count is supplied it must be exactly the integer 1.
  if (
    request.isAtomicTwoOutput ||
    (request.outputCount !== undefined &&
      (typeof request.outputCount !== "number" || !Number.isInteger(request.outputCount) || request.outputCount !== 1))
  ) {
    throw new AtomicTwoOutputQrRefusalError();
  }
  const network = request.network ?? KASPA_NETWORK;
  const address = validateKaspaQrAddress(request.address, network);
  const amountKas = formatSompiAsKas(request.amountSompi);
  const params = [`amount=${amountKas}`];

  if (request.message !== undefined && request.message !== "") {
    const validMessage = validateQrMessage(request.message);
    params.push(`message=${encodeURIComponent(validMessage)}`);
  }

  return `${address}?${params.join("&")}`;
}

export interface PlainKaspaQrAddressRequest {
  address: string;
  network?: KaspaNetwork;
  /** Fail-closed guard: refuses single-output plain-address QR when true. */
  isAtomicTwoOutput?: boolean;
  /** Fail-closed guard: refuses single-output plain-address QR when greater than 1. */
  outputCount?: number;
}

/**
 * Validates and returns a plain Kaspa address payload for scanners that reject ?amount= URIs.
 * Applies the exact same fail-closed guard as buildKaspaQrUri for atomic two-output checkouts.
 */
export function buildPlainKaspaQrAddress(request: PlainKaspaQrAddressRequest): string {
  if (
    request.isAtomicTwoOutput ||
    (request.outputCount !== undefined &&
      (typeof request.outputCount !== "number" || !Number.isInteger(request.outputCount) || request.outputCount !== 1))
  ) {
    throw new AtomicTwoOutputQrRefusalError();
  }
  const network = request.network ?? KASPA_NETWORK;
  return validateKaspaQrAddress(request.address, network);
}

export interface AtomicTwoOutputInput {
  swapInputSompi: bigint | string | number;
  swapDepositAddress: string;
  protocolFeeSompi: bigint | string | number;
  treasuryAddress: string;
  network?: KaspaNetwork;
  settlementAsset?: string;
}

export interface AtomicTwoOutputSummary {
  allowSingleOutputQr: false;
  notice: string;
  network: KaspaNetwork;
  settlementAsset: string;
  output1: {
    role: "swap_deposit";
    label: string;
    address: string;
    sompi: bigint;
    kas: string;
  };
  output2: {
    role: "protocol_fee";
    label: string;
    address: string;
    sompi: bigint;
    kas: string;
  };
  totalSompi: bigint;
  totalKas: string;
}

/**
 * Formats and validates an atomic two-output stablecoin checkout for manual / multi-output wallet payment.
 * Always marks allowSingleOutputQr as false so callers never render a single-output QR code.
 */
export function formatAtomicTwoOutputDetails(input: AtomicTwoOutputInput): AtomicTwoOutputSummary {
  const network = input.network ?? KASPA_NETWORK;
  const depositAddress = validateKaspaQrAddress(input.swapDepositAddress, network);
  const treasuryAddress = validateKaspaQrAddress(input.treasuryAddress, network);
  const swapInputSompi = toBigIntSompi(input.swapInputSompi);
  const protocolFeeSompi = toBigIntSompi(input.protocolFeeSompi);
  const totalSompi = swapInputSompi + protocolFeeSompi;

  return {
    allowSingleOutputQr: false,
    notice: "Both outputs must be sent in ONE Kaspa transaction.",
    network,
    settlementAsset: input.settlementAsset ?? "USDC",
    output1: {
      role: "swap_deposit",
      label: "Swap deposit",
      address: depositAddress,
      sompi: swapInputSompi,
      kas: formatSompiAsKas(swapInputSompi),
    },
    output2: {
      role: "protocol_fee",
      label: "Protocol fee",
      address: treasuryAddress,
      sompi: protocolFeeSompi,
      kas: formatSompiAsKas(protocolFeeSompi),
    },
    totalSompi,
    totalKas: formatSompiAsKas(totalSompi),
  };
}

export interface LocalQrSvgData {
  dim: number;
  viewBox: string;
  path: string;
  quietZone: number;
  size: number;
  foreground: "#000000";
  background: "#FFFFFF";
  errorCorrectionLevel: "M";
  /** Local inline SVG markup (zero external URLs) for non-React consumers and verification. */
  svgMarkup: string;
}

/**
 * Generates a crisp local SVG QR code (errorCorrectionLevel: "M", quiet zone >= 4 modules,
 * high-contrast black #000000 on white #FFFFFF). Makes zero network calls.
 */
export function renderKaspaQrSvgData(
  value: string,
  options?: { quietZone?: number; size?: number; ariaLabel?: string },
): LocalQrSvgData {
  if (typeof value !== "string" || !value.trim()) {
    throw new Error("QR payload must be a non empty string.");
  }
  const quietZone = Math.max(MIN_QR_QUIET_ZONE, Math.floor(options?.quietZone ?? MIN_QR_QUIET_ZONE));
  const size = Math.max(64, Math.floor(options?.size ?? 208));
  const matrix = encodeQr(value);
  const dim = matrix.size + quietZone * 2;
  const path = qrSvgPath(matrix, quietZone);
  const viewBox = `0 0 ${dim} ${dim}`;
  const safeLabel = (options?.ariaLabel ?? "Kaspa payment QR code").replace(/["<>]/g, "");
  const svgMarkup =
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${viewBox}" width="${size}" height="${size}" role="img" aria-label="${safeLabel}" shape-rendering="crispEdges">` +
    `<rect width="${dim}" height="${dim}" fill="#FFFFFF"/>` +
    `<path d="${path}" fill="#000000"/>` +
    `</svg>`;

  return {
    dim,
    viewBox,
    path,
    quietZone,
    size,
    foreground: "#000000",
    background: "#FFFFFF",
    errorCorrectionLevel: "M",
    svgMarkup,
  };
}

/**
 * Returns the message only when it satisfies the QR message rule (printable ASCII, at most 64 bytes);
 * otherwise returns undefined so the URI is built without &message=.
 */
export function optionalQrMessage(message: string | null | undefined): string | undefined {
  if (typeof message !== "string" || !message.trim()) return undefined;
  try {
    return validateQrMessage(message);
  } catch {
    return undefined;
  }
}

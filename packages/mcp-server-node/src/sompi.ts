/** Exact BigInt sompi and KAS decimal conversions without floating-point rounding. */

import { SOMPI_PER_KAS } from "./types.js";

const DECIMAL_RE = /^([0-9]+)(?:\.([0-9]{1,8}))?$/;
const SOMPI_INT_RE = /^(?:0|[1-9][0-9]{0,19})$/;
const MAX_UINT64_SOMPI = 18_446_744_073_709_551_615n;

/**
 * Convert a positive or zero decimal KAS string or finite number to exact BigInt sompi.
 * Rejects NaN, Infinity, negative numbers, scientific notation strings, booleans,
 * overflow past uint64, and more than 8 decimal places.
 */
export function kasToSompi(value: string | number, opts?: { allowZero?: boolean }): bigint {
  let raw: string;
  if (typeof value === "number") {
    if (!Number.isFinite(value) || value < 0) {
      throw new Error("KAS amount must be a finite non-negative number");
    }
    raw = value.toString();
    if (raw.includes("e") || raw.includes("E")) {
      const fixed12 = value.toFixed(12);
      const fracPart = fixed12.split(".")[1] ?? "";
      if (fracPart.slice(8).replace(/0/g, "").length > 0) {
        throw new Error(`Invalid KAS decimal amount (exceeds 8 decimal places): ${JSON.stringify(value)}`);
      }
      raw = value.toFixed(8).replace(/\.?0+$/, "");
    }
  } else if (typeof value === "string") {
    raw = value.trim();
  } else {
    throw new Error("KAS amount must be a string or number");
  }

  const match = DECIMAL_RE.exec(raw);
  if (match === null || match[1] === undefined) {
    throw new Error(`Invalid KAS decimal amount: ${JSON.stringify(value)}`);
  }

  const whole = BigInt(match[1]);
  const fracPadded = (match[2] ?? "").padEnd(8, "0");
  const frac = BigInt(fracPadded);
  const total = whole * SOMPI_PER_KAS + frac;

  if (total > MAX_UINT64_SOMPI) {
    throw new Error(`KAS amount exceeds uint64 sompi maximum: ${JSON.stringify(value)}`);
  }
  if (!opts?.allowZero && total <= 0n) {
    throw new Error(`KAS amount must be greater than zero: ${JSON.stringify(value)}`);
  }
  return total;
}

/** Parse a canonical non-negative sompi integer string into BigInt. */
export function parseSompiString(value: unknown, label = "sompi"): bigint {
  if (typeof value !== "string" || !SOMPI_INT_RE.test(value.trim())) {
    throw new Error(`Invalid ${label} value: expected canonical non-negative integer string`);
  }
  return BigInt(value.trim());
}

/** Format BigInt sompi into a clean decimal KAS string (e.g. 50000000n -> "0.5"). */
export function sompiToKas(sompi: bigint): string {
  if (sompi < 0n) {
    throw new Error("sompi amount cannot be negative");
  }
  const whole = sompi / SOMPI_PER_KAS;
  const frac = sompi % SOMPI_PER_KAS;
  if (frac === 0n) {
    return whole.toString();
  }
  const fracStr = frac.toString().padStart(8, "0").replace(/0+$/, "");
  return `${whole.toString()}.${fracStr}`;
}

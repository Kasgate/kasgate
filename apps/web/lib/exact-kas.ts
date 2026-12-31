import { SOMPI_PER_KAS } from "./config";
import { formatKas } from "./sompi";

/** Nonnegative integer sompi, or null. Unsafe numeric values are rejected because they may already be imprecise. */
export function parseSompi(value: unknown): bigint | null {
  if (typeof value === "bigint") return value >= 0n ? value : null;
  if (typeof value === "number") {
    return Number.isSafeInteger(value) && value >= 0 ? BigInt(value) : null;
  }
  if (typeof value === "string" && /^\d+$/.test(value.trim())) return BigInt(value.trim());
  return null;
}

/** Converts a decimal KAS value to sompi exactly, without floating point arithmetic. */
export function exactKasToSompi(value: string | number | null | undefined): bigint | null {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "number" && !Number.isFinite(value)) return null;
  if (typeof value !== "number" && typeof value !== "string") return null;
  const match = /^([+-]?)(\d*)(?:\.(\d*))?(?:[eE]([+-]?\d{1,3}))?$/.exec(String(value).trim());
  if (!match) return null;
  const whole = match[2] ?? "";
  const fraction = match[3] ?? "";
  if (whole === "" && fraction === "") return null;
  const digits = BigInt(whole + fraction || "0");
  const scale = 8 - fraction.length + Number(match[4] ?? "0");
  let sompi: bigint;
  if (scale >= 0) {
    sompi = digits * 10n ** BigInt(scale);
  } else {
    const divisor = 10n ** BigInt(-scale);
    if (digits % divisor !== 0n) return null;
    sompi = digits / divisor;
  }
  return match[1] === "-" ? -sompi : sompi;
}

/** Eight decimal KAS with thousands separators, for display and printing. */
export function formatExactKas(sompi: bigint | string): string {
  return formatKas(sompi, 8);
}

/** Eight decimal KAS without thousands separators, for CSV. */
export function plainExactKas(sompi: bigint): string {
  const negative = sompi < 0n;
  const abs = negative ? -sompi : sompi;
  return (negative ? "-" : "") + (abs / SOMPI_PER_KAS).toString() + "." + (abs % SOMPI_PER_KAS).toString().padStart(8, "0");
}

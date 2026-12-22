/**
 * Exact decimal-money helpers. Amounts are parsed into integer cents (BigInt); no floating point is used.
 */

const AMOUNT_RE = /^(0|[1-9][0-9]{0,12})(?:\.([0-9]{1,2}))?$/;
// Shopify may send amounts with more than two decimals only when they are trailing zeros ("10.000").
const AMOUNT_TRAILING_ZEROS_RE = /^(0|[1-9][0-9]{0,12})\.([0-9]{2})0+$/;

/**
 * Parse a decimal amount string (or a JSON number with at most 2 decimals) into integer cents.
 * Returns null for anything that is not an exact, non-negative decimal with at most 2 significant decimals.
 */
export function parseAmountToCents(value) {
  let text;
  if (typeof value === "number") {
    if (!Number.isFinite(value) || value < 0) return null;
    text = String(value);
    if (/e/i.test(text)) return null;
  } else if (typeof value === "string") {
    text = value.trim();
  } else {
    return null;
  }
  let m = AMOUNT_RE.exec(text);
  if (!m) {
    const t = AMOUNT_TRAILING_ZEROS_RE.exec(text);
    if (!t) return null;
    m = t;
  }
  const whole = BigInt(m[1]);
  const frac = BigInt(((m[2] || "") + "00").slice(0, 2));
  return whole * 100n + frac;
}

/** Format integer cents as a fixed 2-decimal string. */
export function centsToAmount(cents) {
  const c = BigInt(cents);
  return `${c / 100n}.${(c % 100n).toString().padStart(2, "0")}`;
}

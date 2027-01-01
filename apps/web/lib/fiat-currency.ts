import { exactKasToSompi, formatExactKas, parseSompi } from "./exact-kas";

/**
 * Supported local pricing and tax filing currencies (matches gateway FILING_CURRENCIES).
 * JPY uses whole numbers (0 decimals); all other supported currencies use 2 decimals.
 */
export const SUPPORTED_FIAT_CURRENCIES = [
  "USD",
  "EUR",
  "GBP",
  "CAD",
  "AUD",
  "JPY",
  "CHF",
  "NZD",
  "SGD",
  "HKD",
  "SEK",
  "NOK",
  "DKK",
  "RON",
] as const;

export type FiatCurrency = (typeof SUPPORTED_FIAT_CURRENCIES)[number];

export interface FiatCurrencyMeta {
  code: FiatCurrency;
  symbol: string;
  name: string;
  decimals: 0 | 2;
}

export const FIAT_CURRENCY_META: Readonly<Record<FiatCurrency, FiatCurrencyMeta>> = {
  USD: { code: "USD", symbol: "$", name: "US Dollar", decimals: 2 },
  EUR: { code: "EUR", symbol: "€", name: "Euro", decimals: 2 },
  GBP: { code: "GBP", symbol: "£", name: "British Pound", decimals: 2 },
  CAD: { code: "CAD", symbol: "CA$", name: "Canadian Dollar", decimals: 2 },
  AUD: { code: "AUD", symbol: "A$", name: "Australian Dollar", decimals: 2 },
  JPY: { code: "JPY", symbol: "¥", name: "Japanese Yen", decimals: 0 },
  CHF: { code: "CHF", symbol: "CHF ", name: "Swiss Franc", decimals: 2 },
  NZD: { code: "NZD", symbol: "NZ$", name: "New Zealand Dollar", decimals: 2 },
  SGD: { code: "SGD", symbol: "S$", name: "Singapore Dollar", decimals: 2 },
  HKD: { code: "HKD", symbol: "HK$", name: "Hong Kong Dollar", decimals: 2 },
  SEK: { code: "SEK", symbol: "kr ", name: "Swedish Krona", decimals: 2 },
  NOK: { code: "NOK", symbol: "kr ", name: "Norwegian Krone", decimals: 2 },
  DKK: { code: "DKK", symbol: "kr ", name: "Danish Krone", decimals: 2 },
  RON: { code: "RON", symbol: "lei", name: "Romanian Leu", decimals: 2 },
};

export const FIAT_CURRENCY_OPTIONS: readonly FiatCurrencyMeta[] = SUPPORTED_FIAT_CURRENCIES.map(
  (code) => FIAT_CURRENCY_META[code],
);

/** Short merchant facing disclosure for stablecoin rails when pricing in a non-USD currency. */
export const STABLECOIN_USD_PEG_NOTE =
  "Stablecoin payouts stay pegged to USD, even when you price in another currency.";

export const DEFAULT_PRICE_CURRENCY_STORAGE_KEY = "kasgate_default_price_currency";

const SUPPORTED_SET: ReadonlySet<string> = new Set(SUPPORTED_FIAT_CURRENCIES);

export function isSupportedFiatCurrency(value: unknown): value is FiatCurrency {
  return typeof value === "string" && SUPPORTED_SET.has(value.trim().toUpperCase());
}

export function normalizeFiatCurrency(value: unknown, fallback: FiatCurrency = "USD"): FiatCurrency {
  if (typeof value !== "string") return fallback;
  const upper = value.trim().toUpperCase();
  return SUPPORTED_SET.has(upper) ? (upper as FiatCurrency) : fallback;
}

export function fiatCurrencyDecimals(currency?: string | null): 0 | 2 {
  const code = normalizeFiatCurrency(currency);
  return FIAT_CURRENCY_META[code].decimals;
}

/**
 * Formats a fiat amount cleanly for buyer-facing display (e.g. "$12.50 USD", "€25.00 EUR", "¥3500 JPY").
 * Uses deterministic decimals (0 for JPY, 2 for all others) and includes the currency code.
 */
export function formatFiatDisplay(amount: string | number | null | undefined, currency?: string | null): string {
  if (amount === null || amount === undefined || amount === "") return "—";
  const num = typeof amount === "number" ? amount : Number(String(amount).trim());
  if (!Number.isFinite(num)) return "—";
  const raw = typeof currency === "string" && currency.trim() ? currency.trim().toUpperCase() : "USD";
  if (SUPPORTED_SET.has(raw)) {
    const meta = FIAT_CURRENCY_META[raw as FiatCurrency];
    const formatted = num.toFixed(meta.decimals);
    if (meta.code === "USD" || meta.code === "EUR" || meta.code === "GBP" || meta.code === "JPY") {
      return meta.symbol + formatted + " " + meta.code;
    }
    if (meta.code === "RON") return formatted + " lei " + meta.code;
    return formatted + " " + meta.code;
  }
  return num.toFixed(2) + " " + raw;
}

/**
 * Shared formatter for all four buyer checkout surfaces and receipts:
 * formats the merchant's fiat price and the exact 8 decimal KAS amount together.
 */
export function formatFiatAndKas(input: {
  fiatAmount: string | number | null | undefined;
  fiatCurrency?: string | null;
  sompi?: string | number | bigint | null;
  kasAmount?: string | number | null;
}): { fiat: string; kas: string | null; combined: string } {
  const fiat = formatFiatDisplay(input.fiatAmount, input.fiatCurrency);
  let sompi: bigint | null = null;
  if (typeof input.sompi === "bigint") {
    sompi = input.sompi >= 0n ? input.sompi : null;
  } else if (input.sompi !== null && input.sompi !== undefined) {
    sompi = parseSompi(input.sompi);
  }
  if (sompi === null && input.kasAmount !== null && input.kasAmount !== undefined) {
    sompi = exactKasToSompi(String(input.kasAmount));
  }
  const kas = sompi !== null ? formatExactKas(sompi) + " KAS" : null;
  const combined = kas ? fiat + " (" + kas + ")" : fiat;
  return { fiat, kas, combined };
}

/**
 * Validates a merchant-entered fiat price for the selected currency.
 * JPY must be a whole number; other currencies accept up to 2 decimal places.
 */
export function validateFiatPriceInput(
  raw: string,
  currency?: string | null,
  maxAmount = 1_000_000,
): { ok: true; value: string; currency: FiatCurrency } | { ok: false; error: string } {
  const code = normalizeFiatCurrency(currency);
  const trimmed = raw.trim();
  if (!trimmed) return { ok: false, error: "Enter an amount." };
  if (code === "JPY") {
    if (!/^[1-9][0-9]{0,8}$/.test(trimmed)) {
      return { ok: false, error: "JPY amounts must be whole numbers." };
    }
    const n = Number(trimmed);
    if (!Number.isFinite(n) || n <= 0 || n > maxAmount * 1000) {
      return { ok: false, error: "Enter a valid JPY amount." };
    }
    return { ok: true, value: trimmed, currency: code };
  }
  if (!/^(?:0|[1-9][0-9]{0,6})(?:.[0-9]{1,2})?$/.test(trimmed)) {
    return { ok: false, error: "Enter an amount in " + code + " with up to 2 decimals." };
  }
  const n = Number(trimmed);
  if (!Number.isFinite(n) || n <= 0 || n > maxAmount) {
    return { ok: false, error: "Enter a positive amount up to " + maxAmount + " " + code + "." };
  }
  return { ok: true, value: n.toFixed(2), currency: code };
}

/** Reads the merchant's preferred default price currency from localStorage, falling back to filingCurrency or USD. */
export function readStoredPriceCurrency(fallback?: string | null): FiatCurrency {
  const fb = normalizeFiatCurrency(fallback);
  if (typeof window === "undefined") return fb;
  try {
    const stored = window.localStorage.getItem(DEFAULT_PRICE_CURRENCY_STORAGE_KEY);
    return isSupportedFiatCurrency(stored) ? normalizeFiatCurrency(stored) : fb;
  } catch {
    return fb;
  }
}

/** Persists the merchant's preferred default price currency in localStorage. */
export function writeStoredPriceCurrency(currency: FiatCurrency): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(DEFAULT_PRICE_CURRENCY_STORAGE_KEY, currency);
  } catch {
    // Storage may be unavailable in private mode; ignore.
  }
}

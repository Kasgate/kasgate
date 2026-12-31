import { IS_TESTNET } from "./config";
import { FIAT_CURRENCY_META, SUPPORTED_FIAT_CURRENCIES, type FiatCurrency } from "./fiat-currency";
import { parseGatewayKasUsd, formatKasUsdRate } from "./kas-usd-price";
import { plainExactKas } from "./exact-kas";

/** Rates from one gateway checkout quote. usd_fiat_rate is USD per one unit of fiat_currency. */
export interface PreviewQuote {
  fiat_currency: FiatCurrency;
  usd_fiat_rate: string;
  kas_usd_rate: string;
  rate_expires_at: string;
}

interface Decimal {
  n: bigint;
  d: bigint;
}

function decimal(value: unknown): Decimal | null {
  if (typeof value !== "string" || !/^(?:0|[1-9][0-9]{0,12})(?:\.[0-9]{1,30})?$/.test(value)) return null;
  const [whole = "0", fraction = ""] = value.split(".");
  const n = BigInt(whole + fraction);
  if (n <= 0n) return null;
  return { n, d: 10n ** BigInt(fraction.length) };
}

function roundHalfUp(n: bigint, d: bigint): bigint {
  return (2n * n + d) / (2n * d);
}

function fixed(value: bigint, places: number): string {
  if (places === 0) return value.toString();
  const text = value.toString().padStart(places + 1, "0");
  return text.slice(0, -places) + "." + text.slice(-places);
}

/** Accepts only a fresh, live quote for the requested currency. */
export function parsePreviewQuote(payload: unknown, currency: FiatCurrency, checkNetwork = false, now = Date.now()): PreviewQuote | null {
  if (!payload || typeof payload !== "object") return null;
  const body = payload as Record<string, unknown>;
  if (body.available === false || body.fiat_currency !== currency) return null;
  const network = IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet";
  if (checkNetwork && body.network !== network) return null;
  if (!decimal(body.usd_fiat_rate) || !decimal(body.kas_usd_rate)) return null;
  if (parseGatewayKasUsd(body) === null) return null;
  if (typeof body.rate_expires_at !== "string") return null;
  const expires = Date.parse(body.rate_expires_at);
  if (!Number.isFinite(expires) || expires <= now) return null;
  return {
    fiat_currency: currency,
    usd_fiat_rate: body.usd_fiat_rate as string,
    kas_usd_rate: body.kas_usd_rate as string,
    rate_expires_at: body.rate_expires_at,
  };
}

export interface PreviewAmounts {
  fiatAmount: string;
  fiatCurrency: FiatCurrency;
  usdAmount: string;
  kasUri: string;
}

/**
 * Converts a sample USD price into the display currency, then calculates KAS as the gateway does:
 * local price to USD cents (half up), then USD to sompi (rounded up).
 */
export function previewAmounts(usd: number, currency: FiatCurrency, fxRate: string, kasRate: string): PreviewAmounts | null {
  const fx = decimal(fxRate);
  const kas = decimal(kasRate);
  const price = decimal(Number.isFinite(usd) ? usd.toFixed(2) : "");
  if (!fx || !kas || !price) return null;
  const places = FIAT_CURRENCY_META[currency].decimals;
  const unit = 10n ** BigInt(places);
  const fiat = currency === "USD" ? roundHalfUp(price.n * unit, price.d) : roundHalfUp(price.n * fx.d * unit, price.d * fx.n);
  const cents = roundHalfUp(fiat * fx.n * 100n, unit * fx.d);
  if (fiat <= 0n || cents <= 0n) return null;
  const numerator = cents * 100_000_000n * kas.d;
  const denominator = 100n * kas.n;
  const sompi = (numerator + denominator - 1n) / denominator;
  if (sompi <= 0n) return null;
  return {
    fiatAmount: fixed(fiat, places),
    fiatCurrency: currency,
    usdAmount: fixed(cents, 2),
    kasUri: plainExactKas(sompi),
  };
}

/** USD only, with no KAS amount, when a live quote is unavailable. */
export function usdOnlyPreview(usd: number): PreviewAmounts {
  return { fiatAmount: usd.toFixed(2), fiatCurrency: "USD", usdAmount: usd.toFixed(2), kasUri: "" };
}

export function usdPreview(usd: number, kasUsd: number | null): PreviewAmounts {
  if (kasUsd === null) return usdOnlyPreview(usd);
  const rate = kasUsd.toFixed(18).replace(/0+$/, "").replace(/\.$/, "");
  return previewAmounts(usd, "USD", "1", rate) ?? usdOnlyPreview(usd);
}

export function previewKasRateText(rate: string): string {
  return formatKasUsdRate(Number(rate));
}

export async function fetchPreviewQuote(currency: FiatCurrency, signal?: AbortSignal): Promise<{ quote: PreviewQuote; remainingMs: number } | null> {
  try {
    const response = await fetch("/api/pay/preview-quote?currency=" + encodeURIComponent(currency), {
      headers: { Accept: "application/json" },
      cache: "no-store",
      signal,
    });
    if (!response.ok) return null;
    const body = (await response.json()) as Record<string, unknown> | null;
    if (!body || body.available !== true) return null;
    const remaining = body.valid_for_ms;
    if (typeof remaining !== "number" || !Number.isFinite(remaining) || remaining <= 0) return null;
    // Use the server's remaining lifetime so a browser clock difference cannot discard a valid quote.
    const validFor = Math.min(remaining, 900_000);
    const quote = parsePreviewQuote({ ...body, rate_expires_at: new Date(Date.now() + validFor).toISOString() }, currency);
    return quote ? { quote, remainingMs: validFor } : null;
  } catch {
    return null;
  }
}

export function previewCurrency(value: string | null): FiatCurrency | null {
  return SUPPORTED_FIAT_CURRENCIES.find((code) => code === value) ?? null;
}

/**
 * Live KAS/USD price: pure parsing and formatting helpers shared by the server BFF route (/api/kas-price),
 * the checkout preview modal and the directory cards. No server only imports, so client components can use it.
 *
 * The live rate comes from the gateway's public GET /v1/pay/config ("kas_usd_rate", "kas_usd_rate_source").
 * Only a rate whose source is "oracle" counts as live: the gateway's own "fallback" rate is not a market rate.
 */

/** Illustrative rate used by the checkout preview while the live rate loads or when it is unavailable. */
export const ILLUSTRATIVE_USD_PER_KAS = 0.1;

/** Sanity bounds: a live rate must be finite and strictly between 0 and 1000 USD per KAS. */
export const KAS_USD_MAX = 1000;

const SOMPI_PER_KAS = 100_000_000n;
const RATE_RE = /^(?:0|[1-9][0-9]{0,6})(?:\.([0-9]{1,18}))?$/;
const SOMPI_RE = /^(?:0|[1-9][0-9]{0,19})$/;

export interface KasUsdPriceResponse {
  available: boolean;
  kas_usd: number | null;
}

export function isSaneKasUsd(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value > 0 && value < KAS_USD_MAX;
}

/** Decimal string for a sane rate (plain notation), or null. */
function rateDecimal(rate: unknown): string | null {
  if (!isSaneKasUsd(rate)) return null;
  const text = rate.toFixed(18).replace(/0+$/, "").replace(/\.$/, "");
  return RATE_RE.test(text) ? text : null;
}

/**
 * Live KAS/USD rate from a gateway GET /v1/pay/config body, or null when it is missing, not from the oracle,
 * malformed or outside the sanity bounds.
 */
export function parseGatewayKasUsd(payload: unknown): number | null {
  if (!payload || typeof payload !== "object") return null;
  const body = payload as Record<string, unknown>;
  if (body.kas_usd_rate_source !== "oracle") return null;
  const raw = body.kas_usd_rate;
  let value: number;
  if (typeof raw === "string") {
    const text = raw.trim();
    if (!RATE_RE.test(text)) return null;
    value = Number(text);
  } else if (typeof raw === "number") {
    value = raw;
  } else {
    return null;
  }
  return isSaneKasUsd(value) ? value : null;
}

/** Live rate from this site's /api/kas-price body, or null when unavailable or malformed. */
export function parseKasPriceResponse(payload: unknown): number | null {
  if (!payload || typeof payload !== "object") return null;
  const body = payload as Record<string, unknown>;
  if (body.available !== true) return null;
  return isSaneKasUsd(body.kas_usd) ? body.kas_usd : null;
}

/** Browser helper: fetch the cached same origin rate. Never throws; null means "use the fallback". */
export async function fetchLiveKasUsd(signal?: AbortSignal): Promise<number | null> {
  try {
    const response = await fetch("/api/kas-price", { headers: { Accept: "application/json" }, signal });
    if (!response.ok) return null;
    return parseKasPriceResponse(await response.json());
  } catch {
    return null;
  }
}

function groupThousands(digits: string): string {
  return digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/** Exact decimal division rounded half up to `decimals` places, returned as a plain decimal string. */
function divideRound(numerator: bigint, denominator: bigint, decimals: number): string {
  const scale = 10n ** BigInt(decimals);
  const scaled = numerator * scale;
  const quotient = scaled / denominator;
  const remainder = scaled % denominator;
  const rounded = remainder * 2n >= denominator ? quotient + 1n : quotient;
  const digits = rounded.toString().padStart(decimals + 1, "0");
  if (decimals === 0) return digits;
  return `${digits.slice(0, -decimals)}.${digits.slice(-decimals)}`;
}

function rateUnits(rate: string): { units: bigint; scale: bigint } {
  const [whole = "0", fraction = ""] = rate.split(".");
  return { units: BigInt(whole + fraction), scale: 10n ** BigInt(fraction.length) };
}

/**
 * KAS needed to pay `usdAmount` USD at `kasUsd` USD per KAS, rounded half up to 2 decimals as a plain
 * ungrouped string. Empty string when either input is not usable.
 */
function kasAmountPlain(usdAmount: number, kasUsd: number): string {
  const rate = rateDecimal(kasUsd);
  if (rate === null || typeof usdAmount !== "number" || !Number.isFinite(usdAmount) || usdAmount < 0) return "";
  const usdText = usdAmount.toFixed(6).replace(/0+$/, "").replace(/\.$/, "");
  if (!/^(?:0|[1-9][0-9]{0,12})(?:\.[0-9]{1,6})?$/.test(usdText)) return "";
  const usd = rateUnits(usdText);
  const r = rateUnits(rate);
  // kas = usd / rate
  const text = divideRound(usd.units * r.scale, usd.scale * r.units, 2);
  return text;
}

/**
 * KAS needed to pay `usdAmount` USD at `kasUsd` USD per KAS as a plain ungrouped 2 decimal string with no
 * thousands separators (e.g. "1960.00"), safe for a Kaspa payment URI `amount` parameter. Empty string when
 * either input is not usable.
 */
export function formatKasAmountForUri(usdAmount: number, kasUsd: number): string {
  return kasAmountPlain(usdAmount, kasUsd);
}

/**
 * Same KAS amount as formatKasAmountForUri, with thousands separators for display text
 * (e.g. formatKasFromUsd(49, 0.025) === "1,960.00"). Never use this value inside a payment URI.
 */
export function formatKasFromUsd(usdAmount: number, kasUsd: number): string {
  const text = kasAmountPlain(usdAmount, kasUsd);
  if (text === "") return "";
  const [whole = "0", fraction = "00"] = text.split(".");
  return `${groupThousands(whole)}.${fraction}`;
}

function sompiBigInt(sompi: number | bigint | string): bigint | null {
  if (typeof sompi === "bigint") return sompi >= 0n ? sompi : null;
  if (typeof sompi === "number") return Number.isSafeInteger(sompi) && sompi >= 0 ? BigInt(sompi) : null;
  if (typeof sompi === "string" && SOMPI_RE.test(sompi)) return BigInt(sompi);
  return null;
}

/**
 * Subtle USD equivalent of a sompi amount at the live rate: "~$0.01", "~$1.25", "<$0.01" for tiny non zero
 * amounts, or null when the amount is zero, invalid, or the rate is unusable (callers then show plain KAS).
 */
export function formatUsdEquivalentFromSompi(sompi: number | bigint | string, kasUsd: number): string | null {
  const amount = sompiBigInt(sompi);
  const rate = rateDecimal(kasUsd);
  if (amount === null || amount === 0n || rate === null) return null;
  const r = rateUnits(rate);
  // usd = sompi * rate / 1e8
  const text = divideRound(amount * r.units, SOMPI_PER_KAS * r.scale, 2);
  if (text === "0.00") return "<$0.01";
  const [whole = "0", fraction = "00"] = text.split(".");
  return `~$${groupThousands(whole)}.${fraction}`;
}

/** Live rate for display, up to 6 decimals with trailing zeros trimmed but at least 2 kept: "0.025", "0.024394". */
export function formatKasUsdRate(kasUsd: number): string {
  if (!isSaneKasUsd(kasUsd)) return "";
  let text = kasUsd.toFixed(6).replace(/0+$/, "");
  const [whole = "0", fraction = ""] = text.split(".");
  text = `${whole}.${fraction.padEnd(2, "0")}`;
  return text;
}

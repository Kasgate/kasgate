import "server-only";
import { KASPA_NETWORK } from "../config";
import { SUPPORTED_FIAT_CURRENCIES, type FiatCurrency } from "../fiat-currency";
import { parseGatewayKasUsd } from "../kas-usd-price";
import { parsePreviewQuote, type PreviewQuote } from "../preview-fx";
import { resolveOpenApiBase } from "./openapi-proxy";

/**
 * Read only preview rates. Reuses a recent gateway checkout quote when one exists.
 * The gateway only returns usd_fiat_rate after creating a checkout session, so otherwise this reads the same daily
 * reference table the gateway uses, together with the gateway's live KAS/USD rate from GET /v1/pay/config.
 * Opening a preview never creates a checkout session.
 */

export const PREVIEW_QUOTE_TTL_MS = 60_000;
export const PREVIEW_QUOTE_FAILURE_TTL_MS = 10_000;
const REFERENCE_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml";
const REFERENCE_REFRESH_MS = 6 * 3600 * 1000;
const DAY_MS = 24 * 3600 * 1000;

interface Entry {
  quote: PreviewQuote | null;
  expiresAt: number;
}

interface ReferenceTable {
  published: number;
  rates: Map<string, string>;
  fetchedAt: number;
}

const cache = new Map<FiatCurrency, Entry>();
const inflight = new Map<FiatCurrency, Promise<Entry>>();
let referenceCache: ReferenceTable | null = null;
let referenceInflight: Promise<ReferenceTable | null> | null = null;

export interface PreviewQuoteOptions {
  baseUrl?: string | null;
  fetchImpl?: typeof fetch;
  now?: () => number;
}

export function resetPreviewQuoteCache(): void {
  cache.clear();
  inflight.clear();
  referenceCache = null;
  referenceInflight = null;
}

function decimal(value: string | undefined): { n: bigint; d: bigint } | null {
  if (!value || !/^(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,18})?$/.test(value)) return null;
  const [whole = "0", fraction = ""] = value.split(".");
  const n = BigInt(whole + fraction);
  return n > 0n ? { n, d: 10n ** BigInt(fraction.length) } : null;
}

function fresh(published: number, now: number): boolean {
  const today = Math.floor(now / DAY_MS) * DAY_MS;
  return (today - published) / DAY_MS <= 7;
}

/** Reads the daily reference XML and returns the table, or null when it is incomplete or stale. */
export function parseReferenceTable(xml: string, now: number): ReferenceTable | null {
  if (/<!DOCTYPE|<!ENTITY/i.test(xml)) return null;
  const clean = xml.replace(/<!--[\s\S]*?-->/g, "");
  let published: number | null = null;
  const rates = new Map<string, string>();
  for (const element of clean.matchAll(/<Cube\b([^<>]*?)\/?>/g)) {
    const attrs = new Map<string, string>();
    for (const attr of (element[1] ?? "").matchAll(/([A-Za-z]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/g)) {
      attrs.set(attr[1] ?? "", attr[2] ?? attr[3] ?? "");
    }
    const time = attrs.get("time");
    if (time !== undefined) {
      if (!/^\d{4}-\d{2}-\d{2}$/.test(time)) return null;
      const parsed = Date.parse(time + "T00:00:00Z");
      if (!Number.isFinite(parsed) || new Date(parsed).toISOString().slice(0, 10) !== time) return null;
      published = parsed;
    }
    const currency = attrs.get("currency");
    const rate = attrs.get("rate");
    if (currency && decimal(rate)) rates.set(currency.toUpperCase(), rate as string);
  }
  if (published === null || !rates.has("USD") || !fresh(published, now)) return null;
  return { published, rates, fetchedAt: now };
}

async function read(url: string, fetchImpl: typeof fetch, accept: string): Promise<string | null> {
  const response = await fetchImpl(url, {
    method: "GET",
    headers: { Accept: accept },
    cache: "no-store",
    redirect: "error",
    signal: AbortSignal.timeout(5_000),
  });
  if (response.status !== 200) {
    await response.body?.cancel().catch(() => undefined);
    return null;
  }
  const text = await response.text();
  return text.length <= 128 * 1024 ? text : null;
}

async function referenceRates(fetchImpl: typeof fetch, now: () => number): Promise<ReferenceTable | null> {
  const cached = referenceCache;
  if (cached && now() - cached.fetchedAt < REFERENCE_REFRESH_MS) {
    return fresh(cached.published, now()) ? cached : null;
  }
  if (!referenceInflight) {
    referenceInflight = (async () => {
      try {
        const xml = await read(REFERENCE_URL, fetchImpl, "application/xml");
        const fetched = xml === null ? null : parseReferenceTable(xml, now());
        if (fetched) {
          referenceCache = fetched;
          return fetched;
        }
      } catch {
        // A previously loaded table remains usable while it is still fresh.
      }
      return referenceCache && fresh(referenceCache.published, now()) ? referenceCache : null;
    })().finally(() => {
      referenceInflight = null;
    });
  }
  return referenceInflight;
}

function usdPerUnit(table: ReferenceTable, currency: FiatCurrency): string | null {
  const usd = decimal(table.rates.get("USD"));
  const per = decimal(currency === "EUR" ? "1" : table.rates.get(currency));
  if (!usd || !per) return null;
  const n = usd.n * per.d * 100_000_000n;
  const d = usd.d * per.n;
  const value = (2n * n + d) / (2n * d);
  if (value <= 0n) return null;
  const text = value.toString().padStart(9, "0");
  return text.slice(0, -8) + "." + text.slice(-8);
}

function store(currency: FiatCurrency, payload: unknown, now: number): Entry {
  const quote = parsePreviewQuote(payload, currency, true, now);
  const entry: Entry = {
    quote,
    expiresAt: quote ? Math.min(now + PREVIEW_QUOTE_TTL_MS, Date.parse(quote.rate_expires_at)) : now + PREVIEW_QUOTE_FAILURE_TTL_MS,
  };
  cache.set(currency, entry);
  return entry;
}

/** Reuse a newly created checkout quote so the preview matches live checkout. */
export function rememberPreviewQuote(payload: unknown): void {
  if (!payload || typeof payload !== "object") return;
  const raw = (payload as Record<string, unknown>).fiat_currency;
  const currency = SUPPORTED_FIAT_CURRENCIES.find((code) => code === raw);
  if (!currency || currency === "USD") return;
  const now = Date.now();
  if (parsePreviewQuote(payload, currency, true, now)) store(currency, payload, now);
}

async function load(currency: FiatCurrency, opts: PreviewQuoteOptions): Promise<Entry> {
  const now = opts.now ?? Date.now;
  try {
    const base = opts.baseUrl === undefined ? resolveOpenApiBase() : opts.baseUrl;
    if (!base) return store(currency, null, now());
    const fetchImpl = opts.fetchImpl ?? fetch;
    const [configText, table] = await Promise.all([
      read(base.replace(/\/+$/, "") + "/v1/pay/config", fetchImpl, "application/json"),
      referenceRates(fetchImpl, now),
    ]);
    if (configText === null || !table) return store(currency, null, now());
    const config = JSON.parse(configText) as Record<string, unknown> | null;
    const kas = parseGatewayKasUsd(config);
    const fx = usdPerUnit(table, currency);
    if (!config || kas === null || fx === null || !fresh(table.published, now())) return store(currency, null, now());
    const time = now();
    const kasText = typeof config.kas_usd_rate === "string"
      ? config.kas_usd_rate.trim()
      : kas.toFixed(18).replace(/0+$/, "").replace(/\.$/, "");
    return store(currency, {
      network: config.network ?? KASPA_NETWORK,
      fiat_currency: currency,
      usd_fiat_rate: fx,
      kas_usd_rate: kasText,
      kas_usd_rate_source: config.kas_usd_rate_source,
      rate_expires_at: new Date(time + 900_000).toISOString(),
    }, time);
  } catch {
    return store(currency, null, now());
  }
}

export async function getPreviewQuote(currency: FiatCurrency, opts: PreviewQuoteOptions = {}): Promise<{ quote: PreviewQuote; remainingMs: number } | null> {
  const now = opts.now ?? Date.now;
  let entry = cache.get(currency);
  if (!entry || entry.expiresAt <= now()) {
    let pending = inflight.get(currency);
    if (!pending) {
      pending = load(currency, opts).finally(() => {
        inflight.delete(currency);
      });
      inflight.set(currency, pending);
    }
    entry = await pending;
  }
  if (!entry.quote) return null;
  const gatewayRemaining = Date.parse(entry.quote.rate_expires_at) - now();
  if (gatewayRemaining <= 0) return null;
  return { quote: entry.quote, remainingMs: Math.min(gatewayRemaining, 900_000) };
}

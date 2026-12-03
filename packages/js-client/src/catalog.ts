/** Public catalog models (GET /v1/catalog) and discover(), including kasgate-reputation-v1. */

import {
  CATALOG_DEFAULT_LIMIT,
  CATALOG_MAX_LIMIT,
  CATALOG_MAX_PAGES,
  CATALOG_PATH,
  CATALOG_TIMEOUT_MS,
  WELL_KNOWN_X402_PATH,
  X402_ASSET,
  X402_SCHEME,
  X402_VERSION,
} from "./constants.js";
import { ConfigurationError, ProtocolMismatchError } from "./errors.js";

export type CatalogFetch = (input: string, init?: RequestInit) => Promise<Response>;

/** kasgate-reputation-v1. `score` is 0-100, or null when the seller is new. */
export interface Reputation {
  score: number | null;
  success_rate: number | null;
  paid_calls_30d: number;
  distinct_payers_30d: number;
  tenure_days: number;
  updated_at: string;
}

export interface SellerInfo {
  display_name: string;
  reputation: Reputation;
}

export interface CatalogEndpoint {
  slug: string;
  name: string;
  description: string | null;
  category: string | null;
  agent_roles: string[];
  methods: string[];
  price_currency: string;
  price_sompi: number | null;
  price_kas: string | null;
  price_usd_micros: number | null;
  price_usd: string | null;
  network: string;
  schemes: string[];
  paid_url: string;
  input_schema: Record<string, unknown> | null;
  reputation: Reputation | null;
  seller: SellerInfo | null;
}

export interface CatalogPage {
  catalog_version: 1;
  x402_version: 2;
  scheme: typeof X402_SCHEME;
  asset: typeof X402_ASSET;
  network: string;
  gateway_base_url: string;
  items: CatalogEndpoint[];
  next_cursor: string | null;
  limit: number;
}

export interface DiscoverResult {
  catalog: CatalogPage;
  maxPriceSompi?: bigint;
  items: CatalogEndpoint[];
  nextCursor: string | null;
  payable: CatalogEndpoint[];
}

export interface DiscoverOptions {
  query?: string;
  limit?: number;
  cursor?: string;
  followPages?: boolean;
  wellKnown?: boolean;
  /** 0-100. Sent as `min_score` and applied again client-side; null scores are excluded. */
  minScore?: number;
  fetch?: CatalogFetch;
  maxPriceSompi?: bigint | number;
  signal?: AbortSignal;
}

const RFC3339 =
  /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isInt(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value);
}

function isNonNegativeInt(value: unknown): value is number {
  return isInt(value) && value >= 0;
}

export function parseReputation(value: unknown): Reputation {
  if (!isRecord(value)) {
    throw new ProtocolMismatchError("reputation must be an object");
  }
  const score = value.score;
  if (score !== null && (!isInt(score) || score < 0 || score > 100)) {
    throw new ProtocolMismatchError("reputation.score must be an integer 0-100 or null");
  }
  const successRate = value.success_rate;
  if (
    successRate !== null &&
    (typeof successRate !== "number" || !Number.isFinite(successRate) || successRate < 0 || successRate > 1)
  ) {
    throw new ProtocolMismatchError("reputation.success_rate must be a number from 0 to 1, or null");
  }
  if (!isNonNegativeInt(value.paid_calls_30d)) {
    throw new ProtocolMismatchError("reputation.paid_calls_30d must be a non-negative integer");
  }
  if (!isNonNegativeInt(value.distinct_payers_30d)) {
    throw new ProtocolMismatchError("reputation.distinct_payers_30d must be a non-negative integer");
  }
  if (!isNonNegativeInt(value.tenure_days)) {
    throw new ProtocolMismatchError("reputation.tenure_days must be a non-negative integer");
  }
  if (typeof value.updated_at !== "string" || !RFC3339.test(value.updated_at)) {
    throw new ProtocolMismatchError("reputation.updated_at must be an RFC 3339 timestamp");
  }
  return {
    score,
    success_rate: successRate,
    paid_calls_30d: value.paid_calls_30d,
    distinct_payers_30d: value.distinct_payers_30d,
    tenure_days: value.tenure_days,
    updated_at: value.updated_at,
  };
}

export function scoreMeetsMin(score: number | null | undefined, minScore: number | undefined): boolean {
  if (minScore === undefined) return true;
  return score !== null && score !== undefined && score >= minScore;
}

export function filterItemsByMinScore(items: CatalogEndpoint[], minScore: number | undefined): CatalogEndpoint[] {
  if (minScore === undefined) return items.slice();
  return items.filter((item) => scoreMeetsMin(item.reputation?.score ?? null, minScore));
}


export function parseSellerInfo(value: unknown): SellerInfo {
  if (!isRecord(value) || typeof value.display_name !== "string") {
    throw new ProtocolMismatchError("seller must include display_name");
  }
  if (value.reputation === undefined || value.reputation === null) {
    throw new ProtocolMismatchError("seller must include reputation");
  }
  return { display_name: value.display_name, reputation: parseReputation(value.reputation) };
}

export function parseCatalogEndpoint(value: unknown): CatalogEndpoint {
  if (!isRecord(value) || typeof value.slug !== "string" || typeof value.name !== "string") {
    throw new ProtocolMismatchError("catalog item is missing slug or name");
  }
  if (!Array.isArray(value.methods) || !value.methods.every((m) => typeof m === "string")) {
    throw new ProtocolMismatchError("catalog item methods must be strings");
  }
  if (typeof value.network !== "string" || typeof value.paid_url !== "string") {
    throw new ProtocolMismatchError("catalog item is missing network or paid_url");
  }
  if (!Array.isArray(value.schemes) || !value.schemes.every((s) => typeof s === "string")) {
    throw new ProtocolMismatchError("catalog item schemes must be strings");
  }
  let reputation: Reputation | null = null;
  if (value.reputation !== undefined && value.reputation !== null) {
    reputation = parseReputation(value.reputation);
  }
  let seller: SellerInfo | null = null;
  if (value.seller !== undefined && value.seller !== null) {
    seller = parseSellerInfo(value.seller);
  }
  const category = value.category === undefined || value.category === null ? null : value.category;
  if (category !== null && typeof category !== "string") {
    throw new ProtocolMismatchError("catalog item category must be a string or null");
  }
  let agentRoles: string[] = [];
  if (value.agent_roles !== undefined && value.agent_roles !== null) {
    if (!Array.isArray(value.agent_roles) || !value.agent_roles.every((role) => typeof role === "string")) {
      throw new ProtocolMismatchError("catalog item agent_roles must be strings");
    }
    agentRoles = value.agent_roles;
  }
  const priceSompi = value.price_sompi;
  if (priceSompi !== undefined && priceSompi !== null && (!isInt(priceSompi) || priceSompi <= 0)) {
    throw new ProtocolMismatchError("catalog item price_sompi must be a positive integer or null");
  }
  return {
    slug: value.slug,
    name: value.name,
    description: typeof value.description === "string" ? value.description : null,
    category,
    agent_roles: agentRoles,
    methods: value.methods,
    price_currency: typeof value.price_currency === "string" ? value.price_currency : "KAS",
    price_sompi: priceSompi === undefined ? null : priceSompi,
    price_kas: typeof value.price_kas === "string" ? value.price_kas : null,
    price_usd_micros: isInt(value.price_usd_micros) ? value.price_usd_micros : null,
    price_usd: typeof value.price_usd === "string" ? value.price_usd : null,
    network: value.network,
    schemes: value.schemes,
    paid_url: value.paid_url,
    input_schema: isRecord(value.input_schema) ? value.input_schema : null,
    reputation,
    seller,
  };
}

export function parseCatalogPage(value: unknown): CatalogPage {
  if (!isRecord(value)) {
    throw new ProtocolMismatchError("catalog returned an invalid body");
  }
  if (value.catalog_version !== 1 || value.x402_version !== X402_VERSION) {
    throw new ProtocolMismatchError("catalog returned an invalid body");
  }
  if (value.scheme !== X402_SCHEME || value.asset !== X402_ASSET) {
    throw new ProtocolMismatchError("catalog returned an invalid body");
  }
  if (typeof value.network !== "string" || typeof value.gateway_base_url !== "string") {
    throw new ProtocolMismatchError("catalog returned an invalid body");
  }
  if (!Array.isArray(value.items)) {
    throw new ProtocolMismatchError("catalog returned an invalid body");
  }
  if (!isInt(value.limit) || value.limit < 1) {
    throw new ProtocolMismatchError("catalog returned an invalid body");
  }
  const next =
    value.next_cursor === undefined || value.next_cursor === null
      ? null
      : typeof value.next_cursor === "string"
        ? value.next_cursor
        : null;
  if (value.next_cursor !== undefined && value.next_cursor !== null && typeof value.next_cursor !== "string") {
    throw new ProtocolMismatchError("catalog returned an invalid body");
  }
  return {
    catalog_version: 1,
    x402_version: 2,
    scheme: X402_SCHEME,
    asset: X402_ASSET,
    network: value.network,
    gateway_base_url: value.gateway_base_url,
    items: value.items.map(parseCatalogEndpoint),
    next_cursor: next,
    limit: value.limit,
  };
}

export function validateMinScore(minScore: unknown): number | undefined {
  if (minScore === undefined || minScore === null) return undefined;
  if (typeof minScore !== "number" || !Number.isInteger(minScore) || minScore < 0 || minScore > 100) {
    throw new ConfigurationError("min_score must be an integer from 0 to 100");
  }
  return minScore;
}

function originOf(url: string): string {
  const parsed = new URL(url);
  return `${parsed.protocol}//${parsed.host}`;
}

function isWithinMaxPrice(item: CatalogEndpoint, maxPriceSompi: bigint): boolean {
  return item.price_sompi !== null && BigInt(item.price_sompi) <= maxPriceSompi;
}

export async function discover(gatewayUrl: string, options: DiscoverOptions = {}): Promise<DiscoverResult> {
  const minScore = validateMinScore(options.minScore);
  const limit = options.limit ?? CATALOG_DEFAULT_LIMIT;
  if (typeof limit !== "number" || !Number.isInteger(limit) || limit < 1 || limit > CATALOG_MAX_LIMIT) {
    throw new ConfigurationError(`limit must be an integer from 1 to ${CATALOG_MAX_LIMIT}`);
  }
  if (options.query !== undefined && (typeof options.query !== "string" || options.query.length > 120)) {
    throw new ConfigurationError("query must be a string of at most 120 characters");
  }
  if (options.cursor !== undefined && (typeof options.cursor !== "string" || !options.cursor.trim())) {
    throw new ConfigurationError("cursor must be a non-empty string");
  }
  const fetchImpl = options.fetch ?? globalThis.fetch.bind(globalThis);
  const origin = originOf(gatewayUrl.endsWith("/") ? gatewayUrl : `${gatewayUrl}/`);
  const path = options.wellKnown ? WELL_KNOWN_X402_PATH : CATALOG_PATH;
  const followPages = options.followPages ?? true;
  const collected: CatalogEndpoint[] = [];
  let nextCursor = options.cursor;
  let pages = 0;
  let lastPage: CatalogPage | undefined;
  const signal = options.signal ?? AbortSignal.timeout(CATALOG_TIMEOUT_MS);
  while (true) {
    pages += 1;
    if (pages > CATALOG_MAX_PAGES) {
      throw new ProtocolMismatchError(`catalog pagination exceeded ${CATALOG_MAX_PAGES} pages`);
    }
    const params = new URLSearchParams({ limit: String(limit) });
    if (options.query) params.set("q", options.query);
    if (nextCursor) params.set("cursor", nextCursor);
    if (minScore !== undefined) params.set("min_score", String(minScore));
    let response: Response;
    try {
      response = await fetchImpl(`${origin}${path}?${params.toString()}`, { method: "GET", signal });
    } catch (err) {
      const name = err instanceof Error ? err.name : "Error";
      throw new ProtocolMismatchError(`catalog request failed: ${name}`);
    }
    if (response.status !== 200) {
      throw new ProtocolMismatchError(`catalog answered ${response.status}`);
    }
    try {
      lastPage = parseCatalogPage(await response.json());
    } catch (err) {
      if (err instanceof ProtocolMismatchError) throw err;
      throw new ProtocolMismatchError("catalog returned an invalid body");
    }
    collected.push(...lastPage.items);
    if (!followPages || lastPage.next_cursor === null) break;
    nextCursor = lastPage.next_cursor;
  }
  if (lastPage === undefined) {
    throw new ProtocolMismatchError("catalog returned an invalid body");
  }
  let page = followPages
    ? { ...lastPage, items: collected, next_cursor: null, limit }
    : lastPage;
  if (minScore !== undefined) {
    page = { ...page, items: filterItemsByMinScore(page.items, minScore) };
  }
  const cap =
    options.maxPriceSompi === undefined
      ? undefined
      : typeof options.maxPriceSompi === "bigint"
        ? options.maxPriceSompi
        : BigInt(options.maxPriceSompi);
  return {
    catalog: page,
    maxPriceSompi: cap,
    items: page.items,
    nextCursor: page.next_cursor,
    payable: cap === undefined ? page.items : page.items.filter((item) => isWithinMaxPrice(item, cap)),
  };
}

import "server-only";

/**
 * Same-origin TN10 covenant parameters: GET /api/covenants/params proxies the gateway's /v1/covenants/params, and the
 * /docs/covenants page reads the same document server-side. The upstream is fetched with a timeout and a streaming byte
 * cap, redirects are refused, and the body must pass a strict schema check (the exact document the gateway emits for
 * kaspa:testnet-10) before it is returned or cached publicly, so an error object or a hostile payload is never cached.
 * The validated UTF-8 text is passed through unchanged, so 64-bit integers such as max_script_int (2^63 - 1) survive
 * bit-for-bit. Every failure is a clean 502 JSON body that never names the upstream URL.
 */

export const COVENANT_PARAMS_NETWORK = "kaspa:testnet-10";
export const COVENANT_PARAMS_CACHE_CONTROL = "public, max-age=60";
export const COVENANT_PARAMS_TIMEOUT_MS = 8_000;
/** Short budget while rendering the docs page, so an unreachable gateway never stalls a request. */
export const COVENANT_PARAMS_SSR_TIMEOUT_MS = 2_500;
/** A parameters document is a few kilobytes today; 256 KiB stops a runaway upstream from exhausting memory. */
export const COVENANT_PARAMS_MAX_BYTES = 256 * 1024;

const UPSTREAM_PATH = "/v1/covenants/params";
/** Same default as GATEWAY_INTERNAL_URL in ./gateway.ts (not imported: that module needs a request context). */
const DEFAULT_GATEWAY_URL = "http://gateway:8000";

/** A parsed number is a plain number when it is a safe integer, otherwise a bigint (parameters are never fractional). */
export type CovenantParamValue = string | number | bigint | boolean | null | CovenantParamValue[] | { [key: string]: CovenantParamValue };
export type CovenantParams = { [key: string]: CovenantParamValue } & { network: typeof COVENANT_PARAMS_NETWORK };

/** The pins the gateway reports for one contract (static copy of the testnet-10 values, used only as a fallback). */
function pin(name: string, sourceFile: string, sha: string, entrypoints: [string, string][], tags: [string, string][]): CovenantParamValue {
  return {
    name,
    source_file: sourceFile,
    source_sha256: sha,
    entrypoints: entrypoints.map(([entry, tag]) => ({ name: entry, dispatch_tag: tag })),
    domain_tags: tags.map(([tag, hash]) => ({ tag, tag_hash: hash })),
  };
}

/**
 * Testnet-10 defaults shown when the gateway is unreachable; the same shape as the gateway's /v1/covenants/params
 * (without the deployment-specific slash destination). KAS only; mainnet parameters are reserved for launch. The
 * 36,000 DAA score unbonding cooldown is about one hour at the testnet-10 block rate.
 */
export const STATIC_TN10_COVENANT_PARAMS = {
  network: COVENANT_PARAMS_NETWORK,
  mainnet_enabled: false,
  asset: "KAS",
  network_byte: 2,
  address_prefix: "kaspatest",
  compiler_version: "kaspa==2.1.0 bundled SilverScript (byte-identical to silverc v1.0.2 @7eb0463)",
  min_out_sompi: 20_000_000,
  fee_per_mille: 15,
  fee_bps: 150,
  fee_rule: "fee = max(ceil(amount * 15 / 1000), 20000000)",
  max_miner_fee_sompi: 2_000_000,
  max_script_int: 9_223_372_036_854_775_807n,
  max_fee_base_sompi: 614_891_469_123_651_653n,
  close_cutoff_buffer_daa: 36_000,
  max_age_daa: 25_920_000,
  streaming: {
    domain_separator: "KasGate-Streaming-Vault-v1",
    registration_domain_separator: "KasGate-Streaming-Vault-Register-v1",
    timeout_age_daa: 864_000,
    min_timeout_age_daa: 72_000,
    min_capacity_sompi: 500_000_000,
    close_paths: ["coop_close", "batch_close", "refund"],
  },
  staking: {
    domain_separator: "KasGate-Node-Stake-Equivocation-v1",
    registration_domain_separator: "KasGate-Node-Stake-Register-v1",
    min_stake_sompi: 1_000_000_000,
    min_stake_funding_sompi: 1_002_000_000,
    unbond_age_daa: 36_000,
    min_unbond_age_daa: 36_000,
    state_active: 0,
    state_unbonding: 1,
    unbond_paths: ["initiate_unbond", "complete_unbond"],
    slash_paths: ["slash"],
    listing: "funding_verified_only",
  },
  vouchers: {
    asset: "KAS",
    voucher_model: "covenant-bound-kas",
    transfer_domain_separator: "KasGate-Compute-Voucher-Transfer-v1",
    redemption_domain_separator: "KasGate-Compute-Voucher-v1",
    issue_domain_separator: "KasGate-Compute-Voucher-Issue-v1",
    expiry_age_daa: 864_000,
    min_expiry_age_daa: 72_000,
    min_amount_sompi: 40_000_000,
    delegation: "single",
    redemption: "single_spend",
    redeem_paths: ["redeem", "redeem_delegated"],
    refund_paths: ["refund"],
  },
  contracts: {
    streaming_vault: pin(
      "StreamingVault",
      "streaming_vault.sil",
      "26a1770f8b69b3e5d3d56fc381dde1049f34034263db624f35a0fbdc2ad06c3a",
      [
        ["batch_close", "b7c1c244"],
        ["coop_close", "40e42997"],
        ["refund", "17a2027b"],
      ],
      [["KasGate-Streaming-Vault-v1", "a074b7db41cead3931fe6c12c5b7ef04239828e2e4eb91840f92c8c2c4db15b2"]],
    ),
    node_staking_vault: pin(
      "NodeStakingVault",
      "node_staking_vault.sil",
      "50930588abf0d1dc9954075f43a34a3645fd2ac08af303a863e236cd67369f3a",
      [
        ["complete_unbond", "2f89f52f"],
        ["initiate_unbond", "a7245ce3"],
        ["slash", "1f7136c5"],
      ],
      [["KasGate-Node-Stake-Equivocation-v1", "02e902cf6b37c35c00d79350061660fb4891abfc69fcd95d50ba2e5f1198f708"]],
    ),
    compute_voucher: pin(
      "ComputeVoucher",
      "compute_voucher.sil",
      "a123d0a5bd1269e37a85d1fc965191708885113c31b0ba49a62cfb1840d2273a",
      [
        ["redeem", "699e356e"],
        ["redeem_delegated", "0e3c104e"],
        ["refund", "17a2027b"],
      ],
      [
        ["KasGate-Compute-Voucher-Transfer-v1", "32933e994087bcc6f968095389751655f0b99d3bd79c74f9409c128d7925841f"],
        ["KasGate-Compute-Voucher-v1", "88bf56ef9ad7503fab151c27499027fb78131e342a853d7cdcdd870a661b50d4"],
      ],
    ),
  },
} as const satisfies CovenantParams;

type Env = Record<string, string | undefined>;

/** First of GATEWAY_INTERNAL_URL, NEXT_PUBLIC_GATEWAY_URL, then the internal default, that is an http(s) URL. */
export function resolveCovenantParamsBase(env: Env = process.env): string | null {
  const candidates = [env.GATEWAY_INTERNAL_URL, env.NEXT_PUBLIC_GATEWAY_URL, DEFAULT_GATEWAY_URL];
  for (const raw of candidates) {
    const value = raw?.trim();
    if (!value) continue;
    try {
      const url = new URL(value);
      if (url.protocol !== "http:" && url.protocol !== "https:") return null;
      return value.replace(/\/+$/, "");
    } catch {
      return null;
    }
  }
  return null;
}

export class CovenantParamsUpstreamError extends Error {}

/** The Mainnet gateway answers 403 covenants_testnet_only until covenant activation on Mainnet. */
class CovenantParamsTestnetOnlyError extends CovenantParamsUpstreamError {}

export const COVENANT_PARAMS_TESTNET_ONLY_DETAIL = "Covenant features are available on Testnet 10 only.";

/** True when this deployment runs on Kaspa Mainnet (anything that is not Testnet 10). */
function isMainnetDeployment(): boolean {
  const raw = (process.env.NEXT_PUBLIC_KASPA_NETWORK ?? "kaspa:testnet-10").trim().toLowerCase();
  return !raw.includes("testnet");
}

async function isTestnetOnlyRefusal(response: Response): Promise<boolean> {
  if (response.status !== 403) {
    await response.body?.cancel().catch(() => undefined);
    return false;
  }
  try {
    const bytes = await readCapped(response, 16 * 1024);
    const body = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)) as unknown;
    return !!body && typeof body === "object" && (body as { error?: unknown }).error === "covenants_testnet_only";
  } catch {
    return false;
  }
}

/** Reads at most maxBytes from the body, cancelling the stream as soon as it passes the cap. */
async function readCapped(response: Response, maxBytes: number): Promise<Uint8Array> {
  const declared = Number(response.headers.get("content-length") ?? "");
  if (Number.isFinite(declared) && declared > maxBytes) throw new CovenantParamsUpstreamError("too large");
  if (!response.body) return new Uint8Array(0);
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > maxBytes) {
      await reader.cancel().catch(() => undefined);
      throw new CovenantParamsUpstreamError("too large");
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return bytes;
}

// ---------------------------------------------------------------- strict JSON reader

const MAX_DEPTH = 8;
const MAX_ENTRIES = 64;
const MAX_STRING = 256;
const MAX_SCRIPT_INT = 2n ** 63n - 1n;
const FORBIDDEN_KEYS = new Set(["__proto__", "constructor", "prototype"]);
const KEY_RE = /^[a-z][a-z0-9_]{0,63}$/;
/** Printable ASCII only: no control characters, no escapes and none of the characters that matter for HTML or script injection. */
const PRINTABLE_ASCII_RE = /^[\x20-\x7e]*$/;
const UNSAFE_CHAR_RE = /[<>&"'`\\]/;
const NUMBER_RE = /^(?:0|[1-9][0-9]{0,18})/;

function fail(message: string): never {
  throw new CovenantParamsUpstreamError(message);
}

/**
 * A deliberately small JSON reader for the parameters document: integers only (no fractions, exponents or negatives,
 * and nothing above 2^63 - 1; integers beyond Number.MAX_SAFE_INTEGER become bigint instead of losing precision),
 * ASCII strings without escapes, bounded depth and sizes, no duplicate keys and no __proto__ / constructor / prototype
 * keys. Throws CovenantParamsUpstreamError on anything else.
 */
export function parseCovenantParamsJson(text: string): CovenantParamValue {
  let i = 0;
  const skip = () => {
    while (i < text.length && (text[i] === " " || text[i] === "\t" || text[i] === "\n" || text[i] === "\r")) i += 1;
  };
  const readString = (): string => {
    i += 1; // opening quote
    const end = text.indexOf('"', i);
    if (end === -1) fail("unterminated string");
    const value = text.slice(i, end);
    if (value.length > MAX_STRING || !PRINTABLE_ASCII_RE.test(value) || UNSAFE_CHAR_RE.test(value)) fail("unsafe string");
    i = end + 1;
    return value;
  };
  const readValue = (depth: number): CovenantParamValue => {
    if (depth > MAX_DEPTH) fail("too deep");
    skip();
    const ch = text[i];
    if (ch === '"') return readString();
    if (ch === "{") {
      i += 1;
      const out: { [key: string]: CovenantParamValue } = {};
      let count = 0;
      skip();
      if (text[i] === "}") {
        i += 1;
        return out;
      }
      for (;;) {
        skip();
        if (text[i] !== '"') fail("expected key");
        const key = readString();
        if (!KEY_RE.test(key) || FORBIDDEN_KEYS.has(key)) fail("bad key");
        if (Object.hasOwn(out, key)) fail("duplicate key");
        skip();
        if (text[i] !== ":") fail("expected colon");
        i += 1;
        count += 1;
        if (count > MAX_ENTRIES) fail("too many entries");
        out[key] = readValue(depth + 1);
        skip();
        if (text[i] === ",") {
          i += 1;
          continue;
        }
        if (text[i] === "}") {
          i += 1;
          return out;
        }
        fail("expected , or }");
      }
    }
    if (ch === "[") {
      i += 1;
      const out: CovenantParamValue[] = [];
      skip();
      if (text[i] === "]") {
        i += 1;
        return out;
      }
      for (;;) {
        if (out.length >= MAX_ENTRIES) fail("too many entries");
        out.push(readValue(depth + 1));
        skip();
        if (text[i] === ",") {
          i += 1;
          continue;
        }
        if (text[i] === "]") {
          i += 1;
          return out;
        }
        fail("expected , or ]");
      }
    }
    if (text.startsWith("true", i)) {
      i += 4;
      return true;
    }
    if (text.startsWith("false", i)) {
      i += 5;
      return false;
    }
    if (text.startsWith("null", i)) {
      i += 4;
      return null;
    }
    const match = NUMBER_RE.exec(text.slice(i, i + 20));
    if (!match) return fail("unexpected token");
    const big = BigInt(match[0]);
    if (big > MAX_SCRIPT_INT) fail("integer too large");
    i += match[0].length;
    return big <= BigInt(Number.MAX_SAFE_INTEGER) ? Number(big) : big;
  };
  const result = readValue(0);
  skip();
  if (i !== text.length) fail("trailing data");
  return result;
}

// ---------------------------------------------------------------- schema

type Obj = { [key: string]: CovenantParamValue };

const TAG_RE = /^KasGate-[A-Za-z0-9-]{1,80}-v[0-9]{1,3}$/;
const PATH_RE = /^[a-z][a-z_]{0,39}$/;
const HEX64_RE = /^[0-9a-f]{64}$/;
const HEX8_RE = /^[0-9a-f]{8}$/;
const SOURCE_FILE_RE = /^[a-z][a-z_]{0,39}\.sil$/;
const WORD_RE = /^[A-Za-z][A-Za-z0-9_-]{0,63}$/;

function obj(parent: Obj, key: string): Obj {
  const value = parent[key];
  if (!value || typeof value !== "object" || Array.isArray(value)) return fail("missing object " + key);
  return value;
}

function int(parent: Obj, key: string, min = 1, optional = false): void {
  const value = parent[key];
  if (value === undefined && optional) return;
  if ((typeof value !== "number" && typeof value !== "bigint") || value < min) fail("bad integer " + key);
}

function str(parent: Obj, key: string, re: RegExp, optional = false): void {
  const value = parent[key];
  if (value === undefined && optional) return;
  if (typeof value !== "string" || !re.test(value)) fail("bad string " + key);
}

function paths(parent: Obj, key: string, required: string[]): void {
  const value = parent[key];
  if (!Array.isArray(value) || value.length === 0 || value.length > 8) fail("bad paths " + key);
  for (const entry of value) if (typeof entry !== "string" || !PATH_RE.test(entry)) fail("bad path in " + key);
  for (const name of required) if (!value.includes(name)) fail("missing path " + name);
}

function checkPin(contracts: Obj, key: string): void {
  const entry = obj(contracts, key);
  str(entry, "name", WORD_RE);
  str(entry, "source_file", SOURCE_FILE_RE);
  str(entry, "source_sha256", HEX64_RE);
  const entrypoints = entry.entrypoints;
  if (!Array.isArray(entrypoints) || entrypoints.length === 0 || entrypoints.length > 8) fail("bad entrypoints");
  for (const item of entrypoints) {
    if (!item || typeof item !== "object" || Array.isArray(item)) return fail("bad entrypoint");
    str(item, "name", PATH_RE);
    str(item, "dispatch_tag", HEX8_RE);
  }
  const tags = entry.domain_tags;
  if (!Array.isArray(tags) || tags.length > 8) fail("bad domain tags");
  for (const item of tags) {
    if (!item || typeof item !== "object" || Array.isArray(item)) return fail("bad domain tag");
    str(item, "tag", TAG_RE);
    str(item, "tag_hash", HEX64_RE);
  }
}

/**
 * Checks the parsed document against the gateway's testnet-10 contract: network, asset and mainnet flag, the nested
 * streaming / staking / vouchers sections the docs page reads, and the contract pins. Throws on any mismatch.
 */
function checkCovenantParams(doc: CovenantParamValue): CovenantParams {
  if (!doc || typeof doc !== "object" || Array.isArray(doc)) return fail("not an object");
  if (doc.network !== COVENANT_PARAMS_NETWORK) fail("wrong network");
  if (doc.asset !== "KAS") fail("wrong asset");
  if (doc.mainnet_enabled !== false) fail("mainnet must be disabled");
  str(doc, "compiler_version", /^[\x20-\x7e]{1,200}$/);
  int(doc, "min_out_sompi");
  int(doc, "fee_per_mille");
  int(doc, "max_script_int");
  int(doc, "max_fee_base_sompi");

  const streaming = obj(doc, "streaming");
  str(streaming, "domain_separator", TAG_RE);
  int(streaming, "timeout_age_daa");
  int(streaming, "min_capacity_sompi", 1, true);
  paths(streaming, "close_paths", ["coop_close", "batch_close", "refund"]);

  const staking = obj(doc, "staking");
  str(staking, "domain_separator", TAG_RE);
  int(staking, "min_stake_sompi");
  int(staking, "min_stake_funding_sompi", 1, true);
  int(staking, "unbond_age_daa");
  paths(staking, "unbond_paths", ["initiate_unbond", "complete_unbond"]);
  paths(staking, "slash_paths", ["slash"]);

  const vouchers = obj(doc, "vouchers");
  if (vouchers.asset !== "KAS") fail("wrong voucher asset");
  str(vouchers, "transfer_domain_separator", TAG_RE);
  str(vouchers, "redemption_domain_separator", TAG_RE);
  int(vouchers, "expiry_age_daa");
  int(vouchers, "min_amount_sompi", 1, true);

  const contracts = obj(doc, "contracts");
  checkPin(contracts, "streaming_vault");
  checkPin(contracts, "node_staking_vault");
  checkPin(contracts, "compute_voucher");
  return doc as CovenantParams;
}

/** Parses and strictly validates the document text. Throws CovenantParamsUpstreamError. */
export function validateCovenantParamsText(text: string): CovenantParams {
  if (text.trim() === "") throw new CovenantParamsUpstreamError("empty");
  return checkCovenantParams(parseCovenantParamsJson(text));
}

export interface CovenantParamsOptions {
  baseUrl?: string | null;
  fetchImpl?: typeof fetch;
  timeoutMs?: number;
  maxBytes?: number;
}

/** Fetches, caps and validates the upstream document: the raw text (kept for the proxy) and its parsed form. */
export async function fetchCovenantParamsDocument(opts: CovenantParamsOptions = {}): Promise<{ text: string; params: CovenantParams }> {
  const base = opts.baseUrl === undefined ? resolveCovenantParamsBase() : opts.baseUrl;
  if (!base) throw new CovenantParamsUpstreamError("no gateway url");
  const fetchImpl = opts.fetchImpl ?? fetch;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), opts.timeoutMs ?? COVENANT_PARAMS_TIMEOUT_MS);
  try {
    // Always uncached: a cached 200 would be served stale while a background revalidation fails during an outage.
    const init: RequestInit = {
      method: "GET",
      headers: { Accept: "application/json" },
      redirect: "error",
      cache: "no-store",
      signal: controller.signal,
    };
    const response = await fetchImpl(base + UPSTREAM_PATH, init);
    if (response.status !== 200) {
      if (isMainnetDeployment() && (await isTestnetOnlyRefusal(response))) {
        throw new CovenantParamsTestnetOnlyError("testnet only");
      }
      if (!isMainnetDeployment()) await response.body?.cancel().catch(() => undefined);
      throw new CovenantParamsUpstreamError("bad status");
    }
    const bytes = await readCapped(response, opts.maxBytes ?? COVENANT_PARAMS_MAX_BYTES);
    const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
    return { text, params: validateCovenantParamsText(text) };
  } finally {
    clearTimeout(timer);
  }
}

/** Fetches, caps and validates the upstream document. Throws CovenantParamsUpstreamError (or an abort) on any problem. */
export async function fetchCovenantParams(opts: CovenantParamsOptions = {}): Promise<CovenantParams> {
  return (await fetchCovenantParamsDocument(opts)).params;
}

function upstreamUnavailable(): Response {
  const body = {
    error: "upstream_unavailable",
    message: "The testnet-10 covenant parameters are temporarily unavailable. Try again shortly.",
  };
  return new Response(JSON.stringify(body), {
    status: 502,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "Access-Control-Allow-Origin": "*",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

/**
 * GET /api/covenants/params: the validated gateway document, returned byte-for-byte (so 64-bit integers are not
 * rounded) with a one minute public HTTP cache; a clean no-store 502 JSON body on any upstream problem.
 */
export async function proxyCovenantParams(opts: CovenantParamsOptions = {}): Promise<Response> {
  // Mainnet: covenants are Testnet 10 only, so answer directly and never call the gateway. No gateway failure
  // (404, 405, 5xx, redirect, timeout or unreachable host) can turn this into a 502.
  if (isMainnetDeployment()) return covenantsTestnetOnly();
  try {
    const { text } = await fetchCovenantParamsDocument(opts);
    return new Response(text, {
      status: 200,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": COVENANT_PARAMS_CACHE_CONTROL,
        "Access-Control-Allow-Origin": "*",
        "X-Content-Type-Options": "nosniff",
      },
    });
  } catch (error) {
    if (error instanceof CovenantParamsTestnetOnlyError) return covenantsTestnetOnly();
    return upstreamUnavailable();
  }
}

/** Mainnet: covenants are gated, which is an honest 200 answer rather than an upstream failure. */
function covenantsTestnetOnly(): Response {
  const body = { available: false, network: "kaspa:mainnet", detail: COVENANT_PARAMS_TESTNET_ONLY_DETAIL };
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "Access-Control-Allow-Origin": "*",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

export type LoadedCovenantParams =
  | { source: "live"; params: CovenantParams }
  | { source: "fallback"; params: CovenantParams };

/**
 * Server-side loader for /docs/covenants: the live gateway document when it is reachable (short timeout), otherwise the
 * static testnet-10 defaults. It never throws, so the page renders without a browser-visible error either way.
 */
export async function loadCovenantParams(opts: CovenantParamsOptions = {}): Promise<LoadedCovenantParams> {
  try {
    const params = await fetchCovenantParams({ timeoutMs: COVENANT_PARAMS_SSR_TIMEOUT_MS, ...opts });
    return { source: "live", params };
  } catch {
    return { source: "fallback", params: STATIC_TN10_COVENANT_PARAMS };
  }
}

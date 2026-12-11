import { sha256 } from "@noble/hashes/sha2.js";
import { keccak_256 } from "@noble/hashes/sha3.js";
import { bytesToHex } from "@noble/hashes/utils.js";

/**
 * KasGate Pay (testnet-10 only): shared rail definitions, strict validators and the canonical /v1/pay/* contract
 * used by the web proxy routes, the embeddable /pay/v1/auto.js script and the /pay sandbox.
 */

export const KASGATE_PAY_VERSION = "1.0.0";
/** The one public script URL merchants embed. */
export const KASGATE_PAY_SCRIPT_URL = "https://kasgate.dagvault.io/pay/v1/auto.js";
export const KASGATE_PAY_NETWORK = "kaspa:testnet-10" as const;
export const KASGATE_RECEIPT_SCHEME = "kasgate-receipt-v1" as const;
/** Window event dispatched by auto.js when a receipt is issued. */
export const KASGATE_PAY_RECEIPT_EVENT = "kasgate-pay:receipt";
/** Demo-only KAS/USD rate, used and labelled as such when the /v1/pay backend is not reachable. */
export const DEMO_KAS_USD_RATE = "0.08";
/** Largest checkout amount accepted: $100,000.00. */
export const MAX_PAY_USD_CENTS = 10_000_000;
export const MAX_MERCHANT_CHARS = 80;
export const MAX_ITEM_CHARS = 120;

export type SettlementRailId = "usdc:base" | "usdc:solana" | "usdt:bnb" | "usdt:trc20" | "usdt:base" | "usdt:solana" | "kas:kaspa";
export type AddressFormat = "evm" | "solana" | "tron" | "kaspatest";

export interface SettlementRail {
  id: SettlementRailId;
  asset: "USDC" | "USDT" | "KAS";
  chain: string;
  label: string;
  badge: string;
  format: AddressFormat;
  formatHint: string;
  sampleAddress: string;
  /** Direct KAS is an opt-in rail with no stablecoin payout. */
  direct: boolean;
}

export const SETTLEMENT_RAILS: readonly SettlementRail[] = [
  {
    id: "usdc:base",
    asset: "USDC",
    chain: "Base",
    label: "USDC on Base",
    badge: "1:1 USD → USDC on Base",
    format: "evm",
    formatHint: "0x followed by 40 hex characters",
    sampleAddress: "0x8080ba8A09D295Db21441702c4e4b06EF4CAB20d",
    direct: false,
  },
  {
    id: "usdc:solana",
    asset: "USDC",
    chain: "Solana",
    label: "USDC on Solana",
    badge: "1:1 USD → USDC on Solana",
    format: "solana",
    formatHint: "base58 public key, 32 to 44 characters",
    sampleAddress: "6y9WQFUm2kgBJ5JUr8ZVr63EbNLEbR6wVjHuqVciNkgs",
    direct: false,
  },
  {
    id: "usdt:bnb",
    asset: "USDT",
    chain: "BNB Smart Chain",
    label: "USDT on BNB Smart Chain",
    badge: "1:1 USD → USDT on BNB Chain",
    format: "evm",
    formatHint: "0x followed by 40 hex characters",
    sampleAddress: "0x17c84a8830744d0e437ec040b8E0af076e8EABD3",
    direct: false,
  },
  {
    id: "usdt:trc20",
    asset: "USDT",
    chain: "TRON",
    label: "USDT on TRON (TRC-20)",
    badge: "1:1 USD → USDT on TRC-20",
    format: "tron",
    formatHint: "T followed by 33 base58 characters",
    sampleAddress: "TPVYRBxpCP1o6aAzYsBphfKDC3xDknvcLY",
    direct: false,
  },
  {
    id: "usdt:base",
    asset: "USDT",
    chain: "Base",
    label: "USDT on Base",
    badge: "1:1 USD → USDT on Base",
    format: "evm",
    formatHint: "0x followed by 40 hex characters",
    sampleAddress: "0x8080ba8A09D295Db21441702c4e4b06EF4CAB20d",
    direct: false,
  },
  {
    id: "usdt:solana",
    asset: "USDT",
    chain: "Solana",
    label: "USDT on Solana",
    badge: "1:1 USD → USDT on Solana",
    format: "solana",
    formatHint: "base58 public key, 32 to 44 characters",
    sampleAddress: "AxKYcwfJ2XWBhvhAKWcZ7eLJgaVWxvpYv6rR5V8Mz8Vz",
    direct: false,
  },
  {
    id: "kas:kaspa",
    asset: "KAS",
    chain: "Kaspa testnet-10",
    label: "Direct KAS (testnet-10)",
    badge: "Direct KAS",
    format: "kaspatest",
    formatHint: "kaspatest: address with a valid checksum",
    sampleAddress: "kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5",
    direct: true,
  },
];

export const SETTLEMENT_RAIL_IDS: readonly SettlementRailId[] = SETTLEMENT_RAILS.map((r) => r.id);
export const DEFAULT_RAIL_ID: SettlementRailId = "usdc:base";

export function isSettlementRailId(value: unknown): value is SettlementRailId {
  return typeof value === "string" && (SETTLEMENT_RAIL_IDS as readonly string[]).includes(value);
}

export function getRail(id: SettlementRailId): SettlementRail {
  const rail = SETTLEMENT_RAILS.find((r) => r.id === id);
  if (!rail) throw new Error("unknown rail");
  return rail;
}

export type Check<T> = { ok: true; value: T } | { ok: false; error: string };
function ok<T>(value: T): Check<T> {
  return { ok: true, value };
}
function fail<T>(error: string): Check<T> {
  return { ok: false, error };
}

// Address formats -------------------------------------------------------------------------------------------------

const BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
const BASE58_RE = /^[1-9A-HJ-NP-Za-km-z]+$/;

/** Plain base58 (Bitcoin alphabet) decode; null on any invalid character. */
export function base58Decode(text: string): Uint8Array | null {
  if (!text || text.length > 128 || !BASE58_RE.test(text)) return null;
  let n = 0n;
  for (const ch of text) n = n * 58n + BigInt(BASE58_ALPHABET.indexOf(ch));
  const bytes: number[] = [];
  while (n > 0n) {
    bytes.unshift(Number(n & 0xffn));
    n >>= 8n;
  }
  for (const ch of text) {
    if (ch !== "1") break;
    bytes.unshift(0);
  }
  return Uint8Array.from(bytes);
}

const EVM_RE = /^0x[0-9a-fA-F]{40}$/;

/** EVM address: 0x + 40 hex; a mixed-case address must carry a valid EIP-55 checksum. */
export function isEvmAddress(value: string): boolean {
  if (!EVM_RE.test(value)) return false;
  const body = value.slice(2);
  if (body === body.toLowerCase() || body === body.toUpperCase()) return true;
  const hash = bytesToHex(keccak_256(new TextEncoder().encode(body.toLowerCase())));
  for (let i = 0; i < 40; i += 1) {
    const c = body.charAt(i);
    if (!/[a-fA-F]/.test(c)) continue;
    const upper = Number.parseInt(hash.charAt(i), 16) >= 8;
    if (upper !== (c === c.toUpperCase())) return false;
  }
  return true;
}

/** Solana public key: base58, 32 to 44 characters, decoding to exactly 32 bytes. */
export function isSolanaAddress(value: string): boolean {
  if (value.length < 32 || value.length > 44) return false;
  const bytes = base58Decode(value);
  return bytes !== null && bytes.length === 32;
}

/** TRON address: T + 33 base58 chars, base58check over 0x41 + 20 bytes with a double-SHA-256 checksum. */
export function isTronAddress(value: string): boolean {
  if (!/^T[1-9A-HJ-NP-Za-km-z]{33}$/.test(value)) return false;
  const bytes = base58Decode(value);
  if (!bytes || bytes.length !== 25 || bytes[0] !== 0x41) return false;
  const check = sha256(sha256(bytes.slice(0, 21))).slice(0, 4);
  return check.every((b, i) => b === bytes[21 + i]);
}

const KASPA_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l";

function kaspaPolymod(values: readonly number[]): bigint {
  let c = 1n;
  for (const d of values) {
    const c0 = c >> 35n;
    c = ((c & 0x07ffffffffn) << 5n) ^ BigInt(d);
    if (c0 & 1n) c ^= 0x98f2bc8e61n;
    if (c0 & 2n) c ^= 0x79b76d99e2n;
    if (c0 & 4n) c ^= 0xf33e5fb3c4n;
    if (c0 & 8n) c ^= 0xae2eabe2a8n;
    if (c0 & 16n) c ^= 0x1e4f43e470n;
  }
  return c ^ 1n;
}

/**
 * Kaspa testnet address: lowercase "kaspatest:" + cashaddr-style base32 payload with an 8-character (40-bit)
 * checksum. Accepts Schnorr (version 0, 61 chars), ECDSA (version 1, 63 chars) and P2SH (version 8, 61 chars).
 */
export function isKaspaTestnetAddress(value: string): boolean {
  const match = /^kaspatest:([qpzry9x8gf2tvdw0s3jn54khce6mua7l]{61,63})$/.exec(value);
  const data = match?.[1];
  if (!data || data.length === 62) return false;
  const values = [...data].map((ch) => KASPA_CHARSET.indexOf(ch));
  const prefix = [..."kaspatest"].map((ch) => ch.charCodeAt(0) & 31);
  if (kaspaPolymod([...prefix, 0, ...values]) !== 0n) return false;
  const version = (values[0] ?? 0) >> 2;
  if (data.length === 61) return version === 0 || version === 8;
  return version === 1;
}

/** Strict client-side format check of a merchant settlement address for the selected rail. */
export function validateSettlementAddress(railId: SettlementRailId, input: unknown): Check<string> {
  const rail = getRail(railId);
  if (typeof input !== "string" || input.trim() === "") return fail(rail.label + " settlement address is required.");
  const value = input.trim();
  if (value.length > 100) return fail("Settlement address is too long.");
  switch (rail.format) {
    case "evm":
      if (!EVM_RE.test(value)) return fail("Expected " + rail.formatHint + ".");
      return isEvmAddress(value) ? ok(value) : fail("EIP-55 checksum does not match. Paste the address exactly as your wallet shows it.");
    case "solana":
      return isSolanaAddress(value) ? ok(value) : fail("Expected a Solana " + rail.formatHint + ".");
    case "tron":
      return isTronAddress(value) ? ok(value) : fail("Expected a TRON address: " + rail.formatHint + ", with a valid checksum.");
    case "kaspatest":
      if (value.startsWith("kaspa:")) return fail("KasGate Pay runs on testnet-10 only: use a kaspatest: address.");
      return isKaspaTestnetAddress(value) ? ok(value) : fail("Expected a " + rail.formatHint + ".");
  }
}

// Prices, ids, txids ----------------------------------------------------------------------------------------------

export interface UsdPrice {
  cents: number;
  /** Canonical decimal string with two decimals, e.g. "29.00". */
  amountUsd: string;
  display: string;
}

/**
 * Safe USD parser shared with auto.js. Accepts "29", "29.9", "29.00", "$1,299.00", "USD 4.99", "4.99 USD" or a
 * positive finite number. Rejects NaN, Infinity, negatives, zero, exponents, more than two decimals, other
 * currencies, malformed grouping and anything above $100,000.00.
 */
export function parseUsdPrice(input: unknown): Check<UsdPrice> {
  let text: string;
  if (typeof input === "number") {
    if (!Number.isFinite(input) || input <= 0) return fail("Price must be a positive amount.");
    text = String(input);
  } else if (typeof input === "string") {
    text = input;
  } else {
    return fail("Price is missing.");
  }
  text = text.replace(/\u00a0/g, " ").trim();
  if (text === "" || text.length > 32) return fail("Price is malformed.");
  text = text.replace(/^(?:US\$|USD\s*\$?|\$)\s*/i, "").replace(/\s*(?:USD|US\$)$/i, "");
  if (/^\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?$/.test(text)) text = text.replace(/,/g, "");
  const match = /^(0|[1-9]\d{0,6})(?:\.(\d{1,2}))?$/.exec(text);
  if (!match) return fail("Price is malformed.");
  const whole = Number(match[1]);
  const frac = (match[2] ?? "").padEnd(2, "0");
  const cents = whole * 100 + Number(frac);
  if (cents < 1) return fail("Price must be greater than zero.");
  if (cents > MAX_PAY_USD_CENTS) return fail("Price is above the $100,000.00 checkout limit.");
  return ok({ cents, amountUsd: String(whole) + "." + frac, display: "$" + whole.toLocaleString("en-US") + "." + frac });
}

const SESSION_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{7,79}$/;

/** Session ids are opaque tokens: 8-80 chars of [A-Za-z0-9_-], never dots or slashes (no path traversal). */
export function isValidSessionId(value: unknown): value is string {
  return typeof value === "string" && SESSION_ID_RE.test(value);
}

/** A Kaspa testnet-10 transaction id: exactly 64 lowercase hex characters. */
export function isValidTn10Txid(value: unknown): value is string {
  return typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
}

function cleanText(input: unknown, max: number): string | null {
  if (typeof input !== "string") return null;
  const value = input.replace(/[\u0000-\u001f\u007f]/g, " ").replace(/\s+/g, " ").trim();
  if (value === "" || value.length > max) return null;
  return value;
}

// Canonical /v1/pay/* contract (testnet-10) ------------------------------------------------------------------------

export type PaySessionStatus = "awaiting_payment" | "l1_verified" | "payout_routed" | "receipt_issued" | "expired" | "failed";
export const PAY_SESSION_STATUSES: readonly PaySessionStatus[] = ["awaiting_payment", "l1_verified", "payout_routed", "receipt_issued", "expired", "failed"];

/** GET /v1/pay/config */
export interface PayConfig {
  network: typeof KASGATE_PAY_NETWORK;
  /** USD per 1 KAS, decimal string. */
  kas_usd_rate: string;
  quote_ttl_seconds: number;
  rails: { id: SettlementRailId; enabled: boolean }[];
  simulate_enabled: boolean;
  receipt_signing_pubkey: string | null;
}

/** POST /v1/pay/sessions body */
export interface CreatePaySessionRequest {
  merchant: string;
  item: string;
  amount_usd: string;
  settlement: SettlementRailId;
  settlement_address: string;
  mode: "testnet";
}

/** POST /v1/pay/sessions/{session_id}/confirm body */
export type ConfirmPaySessionRequest = { txid: string } | { simulate: true };

/** Signed Pay receipt. `gateway_signature` (BIP-340, tagged hash KasGate-Receipt-v1 over JCS) is not signed. */
export interface PayReceiptV1 {
  scheme: typeof KASGATE_RECEIPT_SCHEME;
  payment_kind: "pay";
  key_id: string;
  network: typeof KASGATE_PAY_NETWORK;
  session_id: string;
  merchant: string;
  item: string;
  amount_usd: string;
  amount_sompi: string;
  kas_usd_rate: string;
  settlement: SettlementRailId;
  settlement_address: string;
  deposit_address: string;
  payout_status: "routed" | "direct";
  txid: string;
  settled_at: string;
  gateway_signature: string | null;
  /** Present and true only on unsigned sandbox receipts produced when the backend is unreachable. */
  demo?: true;
}

/** GET /v1/pay/sessions/{session_id} (also returned by create and confirm). */
export interface PaySession {
  session_id: string;
  status: PaySessionStatus;
  network: typeof KASGATE_PAY_NETWORK;
  merchant: string;
  item: string;
  amount_usd: string;
  /** Integer sompi as a decimal string (the web proxy quotes *_sompi integers). */
  amount_sompi: string;
  kas_usd_rate: string;
  deposit_address: string;
  settlement: SettlementRailId;
  settlement_address: string;
  expires_at: string;
  txid: string | null;
  receipt: PayReceiptV1 | null;
}

export function checkCreateSessionRequest(body: unknown): Check<CreatePaySessionRequest> {
  if (!body || typeof body !== "object" || Array.isArray(body)) return fail("Request body must be a JSON object.");
  const b = body as Record<string, unknown>;
  const merchant = cleanText(b.merchant, MAX_MERCHANT_CHARS);
  if (!merchant) return fail("merchant: 1-" + MAX_MERCHANT_CHARS + " characters required.");
  const item = cleanText(b.item, MAX_ITEM_CHARS);
  if (!item) return fail("item: 1-" + MAX_ITEM_CHARS + " characters required.");
  const price = parseUsdPrice(b.amount_usd);
  if (!price.ok) return fail("amount_usd: " + price.error);
  if (!isSettlementRailId(b.settlement)) return fail("settlement: unsupported rail.");
  const address = validateSettlementAddress(b.settlement, b.settlement_address);
  if (!address.ok) return fail("settlement_address: " + address.error);
  if (b.mode !== undefined && b.mode !== "testnet") return fail("mode: KasGate Pay runs on testnet-10 only.");
  return ok({ merchant, item, amount_usd: price.value.amountUsd, settlement: b.settlement, settlement_address: address.value, mode: "testnet" });
}

export function checkConfirmRequest(body: unknown): Check<ConfirmPaySessionRequest> {
  if (!body || typeof body !== "object" || Array.isArray(body)) return fail("Request body must be a JSON object.");
  const b = body as Record<string, unknown>;
  if (b.simulate === true && b.txid === undefined) return ok({ simulate: true });
  if (isValidTn10Txid(b.txid) && b.simulate === undefined) return ok({ txid: b.txid });
  return fail("Send either a 64-character lowercase hex txid or simulate: true.");
}

// Progress, receipts, snippets -------------------------------------------------------------------------------------

export const PAY_STEPS: readonly { status: PaySessionStatus; label: string }[] = [
  { status: "awaiting_payment", label: "Pay KAS on L1" },
  { status: "l1_verified", label: "L1 Verified" },
  { status: "payout_routed", label: "1:1 USD Payout Routed" },
  { status: "receipt_issued", label: "kasgate-receipt-v1 Issued" },
];

/** Number of completed steps (0-4) for a session status. */
export function completedSteps(status: PaySessionStatus): number {
  switch (status) {
    case "l1_verified":
      return 1;
    case "payout_routed":
      return 2;
    case "receipt_issued":
      return 4;
    default:
      return 0;
  }
}

/** RFC 8785-style canonical JSON for the plain JSON values receipts contain (sorted keys, no whitespace). */
export function canonicalJson(value: unknown): string {
  if (value === null || typeof value === "boolean" || typeof value === "string") return JSON.stringify(value);
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new Error("non-finite number");
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) return "[" + value.map(canonicalJson).join(",") + "]";
  if (typeof value === "object") {
    const obj = value as Record<string, unknown>;
    const keys = Object.keys(obj)
      .filter((k) => obj[k] !== undefined)
      .sort();
    return "{" + keys.map((k) => JSON.stringify(k) + ":" + canonicalJson(obj[k])).join(",") + "}";
  }
  throw new Error("unsupported JSON value");
}

/** The signed bytes of a Pay receipt: every field except `gateway_signature` (and the sandbox-only `demo` flag). */
export function receiptSignedPayload(receipt: PayReceiptV1): string {
  const fields: Record<string, unknown> = { ...receipt };
  delete fields.gateway_signature;
  delete fields.demo;
  return canonicalJson(fields);
}

/** Structural check of a Pay receipt (not a signature check). */
export function isPayReceiptV1(value: unknown): value is PayReceiptV1 {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const r = value as Record<string, unknown>;
  return (
    r.scheme === KASGATE_RECEIPT_SCHEME &&
    r.payment_kind === "pay" &&
    r.network === KASGATE_PAY_NETWORK &&
    isValidSessionId(r.session_id) &&
    isValidTn10Txid(r.txid) &&
    isSettlementRailId(r.settlement) &&
    parseUsdPrice(r.amount_usd).ok &&
    typeof r.amount_sompi === "string" &&
    /^[1-9]\d{0,18}$/.test(r.amount_sompi) &&
    typeof r.settled_at === "string" &&
    typeof r.key_id === "string" &&
    (r.gateway_signature === null || (typeof r.gateway_signature === "string" && /^[0-9a-f]{128}$/.test(r.gateway_signature)))
  );
}

/** KAS amount in sompi for a USD amount at a USD-per-KAS rate (rounded up so the merchant is never short). */
export function quoteSompi(cents: number, kasUsdRate: string): bigint | null {
  const m = /^(\d{1,9})(?:\.(\d{1,8}))?$/.exec(kasUsdRate.trim());
  if (!m || !Number.isSafeInteger(cents) || cents <= 0) return null;
  const rate = BigInt(m[1] ?? "0") * 100_000_000n + BigInt((m[2] ?? "").padEnd(8, "0"));
  if (rate === 0n) return null;
  // sompi = (cents / 100) / (rate / 1e8) * 1e8 = cents * 1e14 / rate
  const num = BigInt(cents) * 100_000_000_000_000n;
  return (num + rate - 1n) / rate;
}

function escapeAttr(value: string): string {
  return value.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/** The one-line embed snippet (attribute values are HTML-escaped). */
export function buildEmbedSnippet(opts: { merchant: string; settlement: SettlementRailId; address: string }): string {
  return (
    '<script src="' +
    KASGATE_PAY_SCRIPT_URL +
    '" data-merchant="' +
    escapeAttr(opts.merchant) +
    '" data-settlement="' +
    opts.settlement +
    '" data-address="' +
    escapeAttr(opts.address) +
    '" data-mode="testnet" async><\/script>'
  );
}

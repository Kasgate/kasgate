import { sha256 } from "@noble/hashes/sha2.js";
import { keccak_256 } from "@noble/hashes/sha3.js";
import { bytesToHex, utf8ToBytes } from "@noble/hashes/utils.js";
import { KASPA_NETWORK } from "./config";
import { isKusdtTestnetNetwork, kusdtTileFor } from "./kusdt-checkout";
import { isSupportedFiatCurrency, normalizeFiatCurrency, SUPPORTED_FIAT_CURRENCIES, validateFiatPriceInput } from "./fiat-currency";
import type { KaspaNetwork } from "./types";

/**
 * KasGate Pay (kaspa:mainnet or testnet-10, per NEXT_PUBLIC_KASPA_NETWORK): shared rail definitions, strict validators
 * and the canonical /v1/pay/* contract used by the web proxy routes, the embeddable /pay/v1/auto.js script and the
 * /pay sandbox. Demo / sandbox flows exist on testnet-10 only.
 */

export const KASGATE_PAY_VERSION = "1.0.0";
export const KASGATE_PAY_NETWORK: KaspaNetwork = KASPA_NETWORK;
const PAY_IS_MAINNET = KASGATE_PAY_NETWORK === "kaspa:mainnet";
/** The one public script URL merchants embed (this deployment's network). */
export const KASGATE_PAY_SCRIPT_URL = PAY_IS_MAINNET ? "https://kasgate.app/pay/v1/auto.js" : "https://testnet.kasgate.app/pay/v1/auto.js";
/** The Kaspa address prefix of a network: "kaspa:" on mainnet, "kaspatest:" on testnet-10. */
export function kaspaPayPrefix(network: KaspaNetwork = KASGATE_PAY_NETWORK): "kaspa:" | "kaspatest:" {
  return network === "kaspa:mainnet" ? "kaspa:" : "kaspatest:";
}
export const KASGATE_RECEIPT_SCHEME = "kasgate-receipt-v1" as const;
/** Window event dispatched by auto.js when a receipt is issued. */
/** Fired with { session_id, receipt } only for gateway-issued receipts. */
export const KASGATE_PAY_RECEIPT_EVENT = "kasgate-pay:receipt";
/** Fired with { session_id, receipt, demo: true } for unsigned local demo receipts (data-demo="true" only). */
export const KASGATE_PAY_DEMO_RECEIPT_EVENT = "kasgate-pay:demo-receipt";
/** Fired with { session_id, itemized_receipt, demo? } once auto.js renders the itemized receipt of a settled checkout. */
export const KASGATE_PAY_ITEMIZED_RECEIPT_EVENT = "kasgate-pay:itemized-receipt";
/** The gateway locks the KAS/USD rate of a checkout for 15 minutes (rate_lock_seconds). */
export const RATE_LOCK_SECONDS = 900;
/** KasGate Pay platform fee: 0% under 26.67 KAS, 0.75% from 26.67 KAS by default; 0 bps (launch tier) means no fee. */
export const PLATFORM_FEE_BPS = 75n;
export const PLATFORM_FEE_MIN_SOMPI = 20_000_000n;
export const SOMPI_PER_KAS_BIG = 100_000_000n;
/** Bounds for optional order metadata (order_id / invoice_id / line_items). */
export const MAX_LINE_ITEMS = 50;
export const MAX_LINE_ITEM_QUANTITY = 10_000;
export const MAX_LINE_ITEMS_JSON_CHARS = 8_000;
export const MAX_ORDER_REF_CHARS = 128;
/** Order reconciliation progression reported by the gateway. */
export const RECONCILIATION_STATUSES = ["pending", "kas_confirmed", "stablecoin_settled", "reconciled"] as const;
export type ReconciliationStatus = (typeof RECONCILIATION_STATUSES)[number];
/** KasGate Pay webhook events documented on /docs/pay (merchant order matching and refunds). */
export const PAY_WEBHOOK_EVENTS: readonly { type: string; description: string }[] = [
  { type: "pay.kas_confirmed", description: "The buyer's KAS payment was confirmed on Kaspa testnet-10 L1." },
  { type: "pay.stablecoin_settled", description: "A stablecoin-rail checkout was settled 1:1 in the TN10 sandbox." },
  { type: "pay.reconciled", description: "An order reached reconciled: payment, payout and itemized receipt are matched." },
  { type: "pay.refund_created", description: "A non custodial refund instruction was created and awaits your wallet payout." },
  { type: "pay.refund_completed", description: "A refund payout was recorded (verified on L1, or simulated on the TN10 sandbox) and its refund receipt issued." },
];
/** Demo-only KAS/USD rate (the gateway's FALLBACK_KAS_USD_RATE), labelled as such when /v1/pay is not reachable. */
export const DEMO_KAS_USD_RATE = "0.10000000";
/** Largest checkout amount the gateway accepts (AMOUNT_MAX_USD): $10,000.00. */
export const MAX_PAY_USD_CENTS = 1_000_000;
/** Demo (sandbox_simulate) sessions: $0.50 to $250.00 (DEMO_AMOUNT_MIN_USD / DEMO_AMOUNT_MAX_USD). */
export const DEMO_MIN_USD_CENTS = 50;
export const DEMO_MAX_USD_CENTS = 25_000;
export const MAX_MERCHANT_CHARS = 80;
export const MAX_ITEM_CHARS = 200;
/** Domain tag of a sandbox settlement reference: sha256("kasgate-pay-sandbox-v1\n" + session_id). */
export const SANDBOX_REF_TAG = "kasgate-pay-sandbox-v1";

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
    chain: PAY_IS_MAINNET ? "Kaspa mainnet" : "Kaspa testnet-10",
    label: PAY_IS_MAINNET ? "Direct KAS (mainnet)" : "Direct KAS (testnet-10)",
    badge: "Direct KAS",
    format: "kaspatest",
    formatHint: PAY_IS_MAINNET ? "kaspa: address with a valid checksum" : "kaspatest: address with a valid checksum",
    sampleAddress: PAY_IS_MAINNET
      ? "kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr"
      : "kaspatest:qr22vwxf6g3v4mfqy0xql3urrls2f8u6hw7x09x34q4ncsvvzxqh6r4nv4tp5",
    direct: true,
  },
];

export const SETTLEMENT_RAIL_IDS: readonly SettlementRailId[] = SETTLEMENT_RAILS.map((r) => r.id);
/**
 * Rails no longer offered for new checkouts (USDT on TRON / TRC-20 and USDC on Solana are removed); kept above so past
 * orders still display. USDC on Base is the only USDC rail.
 */
export const RETIRED_RAIL_IDS: readonly SettlementRailId[] = ["usdt:trc20", "usdc:solana"];
/** Rails listed on the site (every rail except the retired ones), live and coming-soon alike. */
export const OFFERED_SETTLEMENT_RAILS: readonly SettlementRail[] = SETTLEMENT_RAILS.filter((r) => !RETIRED_RAIL_IDS.includes(r.id));
/**
 * Mainnet: every offered stablecoin rail is live (USDT on Base was the last coming-soon rail). Kept empty so a
 * future rail can be shown as "Coming soon" again without new plumbing.
 */
export const COMING_SOON_RAIL_IDS: readonly SettlementRailId[] = [];
export const COMING_SOON_LABEL = "Coming soon";
/**
 * kUSDT on Kaspa L1 (direct KCC-20 covenant settlement): enabled and experimental on Kaspa Testnet 10 only. On
 * Mainnet (and any network that is not Testnet 10) it stays disabled and labelled "Coming soon on Mainnet".
 */
/** The raw build network, defaulting to Testnet 10 exactly like lib/config.ts. */
function kusdtBuildNetwork(): string {
  return process.env.NEXT_PUBLIC_KASPA_NETWORK ?? "kaspa:testnet-10";
}
export const KUSDT_TILE = kusdtTileFor(kusdtBuildNetwork());
/** True when this build may offer direct kUSDT checkouts (Kaspa Testnet 10 only). */
export const KUSDT_CHECKOUT_ENABLED = KUSDT_TILE.enabled;
/**
 * Server-side gate for creating kUSDT sessions: reads the runtime NEXT_PUBLIC_KASPA_NETWORK on every call and fails
 * closed unless it is exactly Testnet 10, so a Mainnet deployment refuses kUSDT even if it was built differently.
 */
export function kusdtCheckoutEnabledNow(): boolean {
  return isKusdtTestnetNetwork(kusdtBuildNetwork());
}
const KUSDT_IDS = new Set(["kusdt:kaspa", "kaspa:kusdt", "kusdt"]);
/** True for the kUSDT identifiers kusdt:kaspa, kaspa:kusdt or kusdt (any case, surrounding whitespace ignored). */
export function isKusdtIdentifier(value: unknown): boolean {
  return typeof value === "string" && KUSDT_IDS.has(value.trim().toLowerCase());
}
function isKusdtRequest(asset: unknown, chain: unknown): boolean {
  if (isKusdtIdentifier(asset) || isKusdtIdentifier(chain)) return typeof asset === "string" && typeof chain === "string";
  return typeof asset === "string" && typeof chain === "string" && isKusdtIdentifier(asset.trim() + ":" + chain.trim());
}
/** Rails a merchant can choose for a new checkout today: Direct KAS and USDC on Base. */
export const LIVE_SETTLEMENT_RAIL_IDS: readonly SettlementRailId[] = ["kas:kaspa", "usdc:base", "usdt:base", "usdt:bnb", "usdt:solana"];
export function isComingSoonRail(id: SettlementRailId): boolean {
  return COMING_SOON_RAIL_IDS.includes(id);
}
export function isLiveSettlementRail(id: SettlementRailId): boolean {
  return LIVE_SETTLEMENT_RAIL_IDS.includes(id);
}
export type RailLaunchStatus = "live" | "coming_soon" | "retired";
export function railLaunchStatus(id: SettlementRailId): RailLaunchStatus {
  if (RETIRED_RAIL_IDS.includes(id)) return "retired";
  return isComingSoonRail(id) ? "coming_soon" : "live";
}
/** Rails shown in rail pickers, in display order: live rails first (Direct KAS, USDC on Base), then the coming-soon rails. */
export const RAIL_PICKER_RAILS: readonly SettlementRail[] = [
  ...LIVE_SETTLEMENT_RAIL_IDS.map((id) => SETTLEMENT_RAILS.find((r) => r.id === id)!),
  ...COMING_SOON_RAIL_IDS.map((id) => SETTLEMENT_RAILS.find((r) => r.id === id)!),
];
export const MAINNET_BETA_RAILS_TEXT =
  "Direct KAS, USDC on Base, USDT on Base, USDT on BNB, and USDT on Solana live on Mainnet.";
export const DEFAULT_RAIL_ID: SettlementRailId = "usdc:base";

export function isSettlementRailId(value: unknown): value is SettlementRailId {
  return typeof value === "string" && (SETTLEMENT_RAIL_IDS as readonly string[]).includes(value);
}

export function getRail(id: SettlementRailId): SettlementRail {
  const rail = SETTLEMENT_RAILS.find((r) => r.id === id);
  if (!rail) throw new Error("unknown rail");
  return rail;
}

export type Check<T> = { ok: true; value: T } | { ok: false; error: string; code?: string };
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
 * Kaspa address of one network: lowercase "kaspa:" (mainnet) or "kaspatest:" (testnet-10) + cashaddr-style base32
 * payload with an 8-character (40-bit) checksum. Accepts Schnorr (version 0, 61 chars), ECDSA (version 1, 63 chars)
 * and P2SH (version 8, 61 chars). An address of the other network is rejected.
 */
export function isKaspaAddressForNetwork(value: string, network: KaspaNetwork): boolean {
  const hrp = network === "kaspa:mainnet" ? "kaspa" : "kaspatest";
  if (typeof value !== "string" || !value.startsWith(hrp + ":")) return false;
  const match = /^[a-z]+:([qpzry9x8gf2tvdw0s3jn54khce6mua7l]{61,63})$/.exec(value);
  const data = match?.[1];
  if (!data || data.length === 62) return false;
  const values = [...data].map((ch) => KASPA_CHARSET.indexOf(ch));
  const prefix = [...hrp].map((ch) => ch.charCodeAt(0) & 31);
  if (kaspaPolymod([...prefix, 0, ...values]) !== 0n) return false;
  // The version byte is the first 8 payload bits: 5 bits of values[0] and the top 3 bits of values[1].
  const version = ((values[0] ?? 0) << 3) | ((values[1] ?? 0) >> 2);
  if (data.length === 61) return version === 0 || version === 8;
  return version === 1;
}

/** Kaspa testnet-10 address ("kaspatest:..."), checksum verified. */
export function isKaspaTestnetAddress(value: string): boolean {
  return isKaspaAddressForNetwork(value, "kaspa:testnet-10");
}

/** A Kaspa address of this deployment's Pay network (kaspa: on mainnet, kaspatest: on testnet-10). */
export function isKaspaPayAddress(value: string, network: KaspaNetwork = KASGATE_PAY_NETWORK): boolean {
  return isKaspaAddressForNetwork(value, network);
}

/** Strict client-side format check of a merchant settlement address for the selected rail. */
export function validateSettlementAddress(railId: SettlementRailId, input: unknown, network: KaspaNetwork = KASGATE_PAY_NETWORK): Check<string> {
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
      if (network === "kaspa:mainnet") {
        if (value.startsWith("kaspatest:")) return fail("This KasGate Pay deployment runs on Kaspa mainnet: use a kaspa: address.");
        return isKaspaAddressForNetwork(value, network) ? ok(value) : fail("Expected a kaspa: address with a valid checksum.");
      }
      if (value.startsWith("kaspa:")) return fail("KasGate Pay runs on testnet-10 only: use a kaspatest: address.");
      return isKaspaTestnetAddress(value) ? ok(value) : fail("Expected a kaspatest: address with a valid checksum.");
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
 * currencies, malformed grouping and anything above the gateway's $10,000.00 limit. `amountUsd` always matches the
 * gateway's amount_usd pattern ^(0|[1-9][0-9]{0,4})(\.[0-9]{1,2})?$.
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
  const match = /^(0|[1-9]\d{0,4})(?:\.(\d{1,2}))?$/.exec(text);
  if (!match) return fail("Price is malformed.");
  const whole = Number(match[1]);
  const frac = (match[2] ?? "").padEnd(2, "0");
  const cents = whole * 100 + Number(frac);
  if (cents < 1) return fail("Price must be greater than zero.");
  if (cents > MAX_PAY_USD_CENTS) return fail("Price is above the $10,000.00 checkout limit.");
  return ok({ cents, amountUsd: String(whole) + "." + frac, display: "$" + whole.toLocaleString("en-US") + "." + frac });
}

// Currency signs other than "$" (cent/pound/yen, the Unicode currency block, full-width forms ...).
const OTHER_CURRENCY_RE = /[\u00a2-\u00a5\u0192\u058f\u060b\u09f2\u09f3\u0e3f\u17db\u20a0-\u20cf\ufdfc\ufe69\uff04\uffe0\uffe1\uffe5\uffe6]/;
const CLEAN_USD_TEXT_RE = /^(?:US\$|USD ?\$?|\$)? ?[0-9][0-9,]*(?:\.[0-9]{1,2})?(?: ?(?:USD|US\$))?$/i;

/**
 * Visible price text, as auto.js reads it: only a clean, standalone USD amount ("$29.00", "$1,299.00", "USD 29.00").
 * Other currencies, ranges ("€29 / $31"), prefixes ("From $1,000.00"), exponents ("$1e3") and extra words are rejected.
 */
export function parseUsdPriceText(input: unknown): Check<UsdPrice> {
  if (typeof input !== "string") return fail("Price is missing.");
  const text = input.replace(/\u00a0/g, " ").replace(/\s+/g, " ").trim();
  if (text === "" || text.length > 32) return fail("Price is malformed.");
  if (OTHER_CURRENCY_RE.test(text)) return fail("Only USD prices are supported.");
  if (!CLEAN_USD_TEXT_RE.test(text)) return fail("Price text must be a single, standalone USD amount.");
  return parseUsdPrice(text);
}

/**
 * The price auto.js binds for an element: the explicit attribute (data-kasgate-price or itemprop content) when present,
 * else the visible text. When both exist and the visible text parses as USD, they must agree to the cent.
 */
export function resolveDisplayedPrice(attrValue: string | null | undefined, visibleText: string | null | undefined): Check<UsdPrice> {
  const text = typeof visibleText === "string" ? visibleText.replace(/\u00a0/g, " ").trim() : "";
  if (typeof attrValue !== "string" || attrValue === "") return parseUsdPriceText(text);
  const fromAttr = parseUsdPrice(attrValue);
  if (!fromAttr.ok) return fromAttr;
  if (text) {
    const fromText = parseUsdPriceText(text);
    if (fromText.ok && Math.abs(fromText.value.cents - fromAttr.value.cents) > 0.5) {
      return fail("The price attribute and the visible price disagree.");
    }
  }
  return fromAttr;
}

const SESSION_ID_RE = /^pay_[0-9a-f]{32}$/;

/**
 * Cross-checks a gateway session against the order the page asked for (as auto.js does before showing it): a
 * pay_<32 hex> id, a kaspatest: deposit address, the same amount (within half a cent), rail and settlement address
 * (case-insensitive for EVM, exact otherwise).
 */
export function paySessionMatchesRequest(
  session: unknown,
  expected: { amountUsd: string; railId: SettlementRailId; address: string; sessionId?: string },
): boolean {
  if (!session || typeof session !== "object") return false;
  const s = session as Record<string, unknown>;
  if (typeof s.session_id !== "string" || !SESSION_ID_RE.test(s.session_id)) return false;
  if (expected.sessionId && s.session_id !== expected.sessionId) return false;
  if (s.status !== "pending" && s.status !== "settled") return false;
  if (typeof s.deposit_address !== "string" || !s.deposit_address.startsWith(kaspaPayPrefix())) return false;
  if (s.network !== undefined && s.network !== KASGATE_PAY_NETWORK) return false;
  const got = parseUsdPrice(typeof s.amount_usd === "number" ? String(s.amount_usd) : s.amount_usd);
  const want = parseUsdPrice(expected.amountUsd);
  if (!got.ok || !want.ok || Math.abs(got.value.cents - want.value.cents) > 0.5) return false;
  if (s.settlement_asset !== undefined || s.settlement_chain !== undefined) {
    if (String(s.settlement_asset).toLowerCase() + ":" + String(s.settlement_chain) !== expected.railId) return false;
  }
  if (typeof s.settlement_address !== "string") return false;
  const want_addr = expected.address.trim();
  return getRail(expected.railId).format === "evm"
    ? s.settlement_address.toLowerCase() === want_addr.toLowerCase()
    : s.settlement_address === want_addr;
}

/** Gateway session ids are "pay_" + 32 lowercase hex (no dots or slashes, so no path traversal in proxy routes). */
export function isValidSessionId(value: unknown): value is string {
  return typeof value === "string" && SESSION_ID_RE.test(value);
}

/** A Kaspa testnet-10 transaction id: exactly 64 lowercase hex characters. */
export function isValidTn10Txid(value: unknown): value is string {
  return typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
}

const MERCHANT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;
const SKU_RE = /^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$/;
const GATEWAY_AMOUNT_RE = /^(0|[1-9][0-9]{0,4})(\.[0-9]{1,2})?$/;
const CONTROL_RE = /[\u0000-\u001f\u007f]/;

export function isValidMerchantId(value: unknown): value is string {
  return typeof value === "string" && MERCHANT_ID_RE.test(value);
}

/** A merchant_id derived from a display name ("Bob's Shop" -> "Bob-s-Shop"); "merchant" when nothing usable is left. */
export function merchantIdFromName(name: string): string {
  const slug = name
    .replace(/[^A-Za-z0-9_.:-]+/g, "-")
    .replace(/^[^A-Za-z0-9]+/, "")
    .replace(/-+$/, "")
    .slice(0, 128);
  return isValidMerchantId(slug) ? slug : "merchant";
}

/** Rail id "usdc:base" -> gateway {settlement_asset: "USDC", settlement_chain: "base"}. */
export function railToAssetChain(id: SettlementRailId): { settlement_asset: "USDC" | "USDT" | "KAS"; settlement_chain: string } {
  const [asset, chain] = id.split(":");
  return { settlement_asset: (asset ?? "").toUpperCase() as "USDC" | "USDT" | "KAS", settlement_chain: chain ?? "" };
}

/** Gateway {settlement_asset, settlement_chain} -> rail id, or null for an unsupported pair. */
export function assetChainToRail(asset: unknown, chain: unknown): SettlementRailId | null {
  if (typeof asset !== "string" || typeof chain !== "string") return null;
  const id = asset.trim().toLowerCase() + ":" + chain.trim().toLowerCase();
  // tron:usdt is the swap-side name of the retired USDT on TRON rail.
  if (id === "tron:usdt") return "usdt:trc20";
  return isSettlementRailId(id) ? id : null;
}

// Gateway /v1/pay/* contract (KCOS-19 PR 2, apps/gateway/app/pay_checkout.py), testnet-10 only ----------------------

/** GET /v1/pay/config */
export interface PayConfig {
  network: typeof KASGATE_PAY_NETWORK;
  sandbox_enabled: boolean;
  script_url: string;
  /** USD per 1 KAS, decimal string. */
  kas_usd_rate: string;
  kas_usd_rate_source: "oracle" | "fallback";
  supported_rails: SettlementRailId[];
}

/** POST /v1/pay/sessions body (extra fields are rejected by the gateway). */
export interface CreatePaySessionRequest {
  merchant_id: string;
  item_name?: string;
  sku?: string;
  amount_usd?: string;
  fiat_amount?: string;
  fiat_currency?: string;
  settlement_asset: string;
  settlement_chain: string;
  settlement_address: string;
  origin_url?: string;
  /** Demo sessions ($0.50-$250.00) may be settled with sandbox_simulate on testnet-10. */
  demo: boolean;
  /** Merchant order / invoice references (1-128 chars of A-Z a-z 0-9 _ . : # / -). */
  order_id?: string;
  invoice_id?: string;
  /** Itemized order lines; when present their total must equal amount_usd to the cent. */
  line_items?: PayLineItem[];
  /** Where the buyer wants refunds sent (kaspatest: or EVM 0x address, as the gateway validates). */
  customer_refund_address?: string;
}

/** One itemized order line, as sent in line_items and echoed in itemized receipts. */
export interface PayLineItem {
  name: string;
  sku?: string;
  quantity: number;
  /** Unit price, canonical decimal string with two decimals. */
  unit_usd: string;
}

/**
 * Itemized receipt the gateway attaches to a settled session (app/pay_orders.py itemized_receipt_fields, scheme
 * kasgate-pay-itemized-receipt-v1). Fields are optional here: older gateways omit some. The signed object is exported
 * verbatim (see rawItemizedReceipt); this type only describes it for display.
 */
export interface PayItemizedReceipt {
  scheme?: string;
  network?: string;
  key_id?: string | null;
  receipt_id?: string;
  session_id?: string;
  order_id?: string | null;
  invoice_id?: string | null;
  issued_at_utc?: string;
  line_items?: PayLineItem[];
  gross_usd?: string;
  kas_amount?: string;
  kas_usd_rate?: string;
  rate_locked_at?: string | null;
  platform_fee_kas?: string;
  net_settlement_kas?: string;
  kas_tx_id?: string | null;
  settlement_tx_hash?: string | null;
  settlement_mode?: "l1" | "tn10_sandbox" | string | null;
  payment_kind?: "sandbox" | "pay" | string;
  signature?: string | null;
  [key: string]: unknown;
}

export const ITEMIZED_RECEIPT_SCHEME = "kasgate-pay-itemized-receipt-v1";

/** POST /v1/pay/sessions/{session_id}/confirm body: exactly one of the two. */
export type ConfirmPaySessionRequest = { txid: string } | { sandbox_simulate: true };

/** The payout attached to a settled session (app/pay_router.py PayoutRecord). */
export interface PayoutRecord {
  router: "direct-kas-l1" | "tn10-sandbox-bridge";
  mode: "direct_kas" | "swap_bridge_1to1_usd";
  network: typeof KASGATE_PAY_NETWORK;
  payout_asset: string;
  payout_chain: string;
  payout_address: string;
  payout_amount_usd: string;
  /** Integer sompi; the web proxy returns *_sompi integers as decimal strings. */
  payout_amount_sompi: string | number | null;
  payout_tx_ref: string;
  status: "settled_l1" | "simulated_settled";
}

/**
 * kasgate-receipt-v1 as issued for a KasGate Pay settlement (app/receipts.py): endpoint_slug is "pay/<merchant_id>"
 * (L1) or "pay-sandbox/<merchant_id>" (simulation); txid is the L1 txid or the sandbox reference;
 * request_sha256 = sha256(JCS(quote)), response_sha256 = sha256(JCS(payout)).
 */
export interface KasgateReceiptV1 {
  endpoint_slug: string;
  key_id: string;
  request_sha256: string;
  response_sha256: string;
  response_status: number;
  scheme: typeof KASGATE_RECEIPT_SCHEME;
  settled_at: string;
  txid: string;
  gateway_signature: string | null;
  /** Present and true only on unsigned receipts made by auto.js when the backend is unreachable. */
  demo?: true;
}

/** GET /v1/pay/sessions/{session_id}; also returned by create (201) and confirm (200). */
export interface PaySession {
  session_id: string;
  status: "pending" | "settled";
  network: typeof KASGATE_PAY_NETWORK;
  merchant_id: string;
  item_name: string | null;
  sku: string | null;
  origin_url: string | null;
  amount_usd: string;
  /** Integer sompi; a decimal string after the web proxy. */
  quoted_sompi: string | number;
  kas_usd_rate: string;
  kas_usd_rate_source: "oracle" | "fallback";
  settlement_asset: string;
  settlement_chain: string;
  settlement_address: string;
  rail: string;
  deposit_address: string;
  demo: boolean;
  created_at: string;
  expires_at: string;
  settled_at: string | null;
  settlement_kind: "l1" | "sandbox_simulated" | null;
  txid: string | null;
  payout: PayoutRecord | null;
  receipt: KasgateReceiptV1 | null;
  /** Wave 3 order metadata and rate lock (absent on older gateways). */
  order_id?: string | null;
  invoice_id?: string | null;
  line_items?: PayLineItem[] | null;
  customer_refund_address?: string | null;
  rate_locked_at?: string | null;
  rate_expires_at?: string | null;
  rate_lock_seconds?: number | null;
  reconciliation_status?: ReconciliationStatus | null;
  platform_fee_kas?: string | null;
  net_settlement_kas?: string | null;
  receipt_id?: string | null;
  itemized_receipt?: PayItemizedReceipt | null;
  fiat_currency?: string | null;
  fiat_amount?: string | null;
  usd_fiat_rate?: string | null;
  filing_currency?: string | null;
  kas_filing_rate_at_sale?: string | null;
  settlement_currency?: string | null;
  settlement_currency_note?: string | null;
}

export function checkCreateSessionRequest(body: unknown): Check<CreatePaySessionRequest> {
  if (!body || typeof body !== "object" || Array.isArray(body)) return fail("Request body must be a JSON object.");
  const b = body as Record<string, unknown>;
  if (!isValidMerchantId(b.merchant_id)) return fail("merchant_id: 1-128 characters of A-Z, a-z, 0-9, _ . : - (starting with a letter or digit).");
  const out: CreatePaySessionRequest = {
    merchant_id: b.merchant_id,
    settlement_asset: "",
    settlement_chain: "",
    settlement_address: "",
    demo: false,
  };
  if (b.item_name !== undefined && b.item_name !== null) {
    if (typeof b.item_name !== "string" || b.item_name.length < 1 || b.item_name.length > MAX_ITEM_CHARS || CONTROL_RE.test(b.item_name)) {
      return fail("item_name: 1-" + MAX_ITEM_CHARS + " printable characters.");
    }
    out.item_name = b.item_name;
  }
  if (b.sku !== undefined && b.sku !== null) {
    if (typeof b.sku !== "string" || !SKU_RE.test(b.sku)) return fail("sku: up to 64 characters of A-Z, a-z, 0-9, _ . : / -.");
    out.sku = b.sku;
  }
  if (b.demo !== undefined && typeof b.demo !== "boolean") return fail("demo: must be true or false.");
  out.demo = b.demo === true;
  let priceCents: number | null = null;
  const hasFiat = b.fiat_amount !== undefined && b.fiat_amount !== null && b.fiat_amount !== "";
  const hasCurrency = b.fiat_currency !== undefined && b.fiat_currency !== null && b.fiat_currency !== "";
  if (hasFiat || hasCurrency) {
    if (!hasCurrency || !isSupportedFiatCurrency(b.fiat_currency)) {
      return fail("fiat_currency: must be one of " + SUPPORTED_FIAT_CURRENCIES.join(", ") + ".");
    }
    const currency = normalizeFiatCurrency(b.fiat_currency);
    const rawAmount = hasFiat ? String(b.fiat_amount) : typeof b.amount_usd === "string" ? b.amount_usd : "";
    const checkedFiat = validateFiatPriceInput(rawAmount, currency, 10_000);
    if (!checkedFiat.ok) return fail("fiat_amount: " + checkedFiat.error);
    if (currency === "USD") {
      const price = parseUsdPrice(checkedFiat.value);
      if (!price.ok) return fail("amount_usd: " + price.error);
      if (out.demo && (price.value.cents < DEMO_MIN_USD_CENTS || price.value.cents > DEMO_MAX_USD_CENTS)) {
        return fail("amount_usd: demo checkouts are $0.50 to $250.00.");
      }
      priceCents = price.value.cents;
      out.amount_usd = price.value.amountUsd;
    } else {
      out.fiat_amount = checkedFiat.value;
      out.fiat_currency = currency;
    }
  } else {
    if (typeof b.amount_usd !== "string" || !GATEWAY_AMOUNT_RE.test(b.amount_usd)) {
      return fail("amount_usd: a decimal string with at most 2 decimal places, e.g. \"29.00\".");
    }
    const price = parseUsdPrice(b.amount_usd);
    if (!price.ok) return fail("amount_usd: " + price.error);
    if (out.demo && (price.value.cents < DEMO_MIN_USD_CENTS || price.value.cents > DEMO_MAX_USD_CENTS)) {
      return fail("amount_usd: demo checkouts are $0.50 to $250.00.");
    }
    priceCents = price.value.cents;
    out.amount_usd = price.value.amountUsd;
  }
  const kusdtRequest = isKusdtRequest(b.settlement_asset, b.settlement_chain);
  if (kusdtRequest && !kusdtCheckoutEnabledNow()) {
    return {
      ok: false,
      error: "settlement_asset/settlement_chain: kusdt:kaspa (kUSDT on Kaspa L1) is only available on Testnet 10; use kas:kaspa (Direct KAS), usdc:base, usdt:base, usdt:bnb, or usdt:solana.",
      code: "unsupported_rail",
    };
  }
  if (kusdtRequest) {
    // Testnet 10: only the exact KUSDT on kaspa pair is direct kUSDT; other pairs that merely name kUSDT are refused.
    const kusdtAsset = typeof b.settlement_asset === "string" ? b.settlement_asset.trim().toUpperCase() : "";
    const kusdtChain = typeof b.settlement_chain === "string" ? b.settlement_chain.trim().toLowerCase() : "";
    if (kusdtAsset !== "KUSDT" || kusdtChain !== "kaspa") {
      return {
        ok: false,
        error: "settlement_asset/settlement_chain: unsupported rail. Direct kUSDT on Kaspa L1 uses settlement_asset KUSDT with settlement_chain kaspa.",
        code: "unsupported_rail",
      };
    }
    // Testnet 10: direct kUSDT settles to the merchant's own kaspatest: address.
    out.settlement_asset = "KUSDT";
    out.settlement_chain = "kaspa";
    if (typeof b.settlement_address !== "string" || b.settlement_address !== b.settlement_address.trim()) return fail("settlement_address: required, without surrounding whitespace.");
    const kusdtAddress = validateSettlementAddress("kas:kaspa", b.settlement_address);
    if (!kusdtAddress.ok) return fail("settlement_address: " + kusdtAddress.error);
    out.settlement_address = kusdtAddress.value;
  }
  const rail = kusdtRequest ? null : assetChainToRail(b.settlement_asset, b.settlement_chain);
  if (!kusdtRequest && !rail) return { ok: false, error: "settlement_asset/settlement_chain: unsupported rail.", code: "unsupported_rail" };
  if (rail && RETIRED_RAIL_IDS.includes(rail)) {
    return { ok: false, error: "settlement_asset/settlement_chain: " + rail + " (" + getRail(rail).label + ") is no longer offered; use kas:kaspa (Direct KAS), usdc:base, usdt:base, usdt:bnb, or usdt:solana.", code: "unsupported_rail" };
  }
  if (rail && isComingSoonRail(rail)) {
    return {
      ok: false,
      error: "settlement_asset/settlement_chain: " + rail + " (" + getRail(rail).label + ") is coming soon; use kas:kaspa (Direct KAS), usdc:base, usdt:base, usdt:bnb, or usdt:solana.",
      code: "unsupported_rail",
    };
  }
  if (rail) {
    const pair = railToAssetChain(rail);
    out.settlement_asset = pair.settlement_asset;
    out.settlement_chain = pair.settlement_chain;
    if (typeof b.settlement_address !== "string" || b.settlement_address !== b.settlement_address.trim()) return fail("settlement_address: required, without surrounding whitespace.");
    const address = validateSettlementAddress(rail, b.settlement_address);
    if (!address.ok) return fail("settlement_address: " + address.error);
    out.settlement_address = address.value;
  }
  if (b.origin_url !== undefined && b.origin_url !== null) {
    if (typeof b.origin_url !== "string" || b.origin_url.length > 2048 || /[\s\u0000-\u001f\u007f]/.test(b.origin_url)) return fail("origin_url: an absolute http(s) URL.");
    try {
      const u = new URL(b.origin_url);
      if (u.protocol !== "http:" && u.protocol !== "https:") return fail("origin_url: an absolute http(s) URL.");
    } catch {
      return fail("origin_url: an absolute http(s) URL.");
    }
    out.origin_url = b.origin_url;
  }
  for (const key of ["order_id", "invoice_id"] as const) {
    const value = b[key];
    if (value === undefined || value === null) continue;
    if (!isValidOrderRef(value)) return fail(key + ": 1-" + MAX_ORDER_REF_CHARS + " characters of A-Z, a-z, 0-9, _ . : # / - (starting with a letter or digit).");
    out[key] = value;
  }
  if (b.line_items !== undefined && b.line_items !== null) {
    const items = checkLineItems(b.line_items);
    if (!items.ok) return fail("line_items: " + items.error);
    if (priceCents !== null && lineItemsTotalCents(items.value) !== priceCents) return fail("line_items: the line item total must equal amount_usd.");
    out.line_items = items.value;
  }
  if (b.customer_refund_address !== undefined && b.customer_refund_address !== null) {
    if (!isCustomerRefundAddress(b.customer_refund_address)) return fail("customer_refund_address: a " + kaspaPayPrefix() + " address or an EVM 0x address.");
    out.customer_refund_address = b.customer_refund_address;
  }
  return ok(out);
}

// Order metadata, rate lock, fees and itemized receipts (Wave 3) -------------------------------------------------

const ORDER_REF_RE = /^[A-Za-z0-9][A-Za-z0-9_.:#/-]{0,127}$/;
const LINE_ITEM_KEYS = new Set(["name", "sku", "quantity", "unit_usd"]);

/** order_id / invoice_id: 1-128 characters of A-Z a-z 0-9 _ . : # / -, starting with a letter or digit. */
export function isValidOrderRef(value: unknown): value is string {
  return typeof value === "string" && ORDER_REF_RE.test(value);
}

export function isValidSku(value: unknown): value is string {
  return typeof value === "string" && SKU_RE.test(value);
}

/**
 * Strict line_items check: 1-50 plain objects with only name, sku, quantity and unit_usd; printable names up to 200
 * characters, SKU pattern, integer quantity 1-10,000 and a positive USD unit price (normalised to two decimals).
 */
export function checkLineItems(input: unknown): Check<PayLineItem[]> {
  if (!Array.isArray(input)) return fail("must be an array of {name, sku?, quantity, unit_usd}.");
  if (input.length < 1 || input.length > MAX_LINE_ITEMS) return fail("1 to " + MAX_LINE_ITEMS + " items.");
  const out: PayLineItem[] = [];
  for (let i = 0; i < input.length; i += 1) {
    const raw: unknown = input[i];
    const at = "item " + (i + 1) + ": ";
    if (!raw || typeof raw !== "object" || Array.isArray(raw) || Object.getPrototypeOf(raw) !== Object.prototype) return fail(at + "must be an object.");
    const item = raw as Record<string, unknown>;
    const extra = Object.keys(item).filter((k) => !LINE_ITEM_KEYS.has(k));
    if (extra.length > 0) return fail(at + "unknown field " + extra[0]!.slice(0, 32) + ".");
    if (typeof item.name !== "string" || item.name.trim() === "" || item.name.length > MAX_ITEM_CHARS || CONTROL_RE.test(item.name)) {
      return fail(at + "name must be 1-" + MAX_ITEM_CHARS + " printable characters.");
    }
    const line: PayLineItem = { name: item.name.trim(), quantity: 0, unit_usd: "" };
    if (item.sku !== undefined && item.sku !== null) {
      if (!isValidSku(item.sku)) return fail(at + "sku: up to 64 characters of A-Z, a-z, 0-9, _ . : / -.");
      line.sku = item.sku;
    }
    if (typeof item.quantity !== "number" || !Number.isInteger(item.quantity) || item.quantity < 1 || item.quantity > MAX_LINE_ITEM_QUANTITY) {
      return fail(at + "quantity must be a whole number from 1 to " + MAX_LINE_ITEM_QUANTITY.toLocaleString("en-US") + ".");
    }
    line.quantity = item.quantity;
    if (typeof item.unit_usd === "string" && !GATEWAY_AMOUNT_RE.test(item.unit_usd)) return fail(at + "unit_usd must be a decimal string such as \"4.99\".");
    const unit = parseUsdPrice(item.unit_usd);
    if (!unit.ok) return fail(at + "unit_usd: " + unit.error);
    line.unit_usd = unit.value.amountUsd;
    out.push(line);
  }
  return ok(out);
}

/** Total of the line items in cents (integer maths). */
export function lineItemsTotalCents(items: readonly PayLineItem[]): number {
  let total = 0;
  for (const item of items) {
    const unit = parseUsdPrice(item.unit_usd);
    if (!unit.ok) return Number.NaN;
    total += unit.value.cents * item.quantity;
  }
  return total;
}

/** data-items attribute: bounded JSON text holding line items. */
export function parseLineItemsAttr(text: unknown): Check<PayLineItem[]> {
  if (typeof text !== "string" || text.trim() === "") return fail("data-items is empty.");
  if (text.length > MAX_LINE_ITEMS_JSON_CHARS) return fail("data-items is too long.");
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return fail("data-items is not valid JSON.");
  }
  return checkLineItems(parsed);
}

/** A customer refund address: a Kaspa address of the Pay network (kaspa: / kaspatest:) or an EVM 0x address (gateway _refund_address). */
export function isCustomerRefundAddress(value: unknown, network: KaspaNetwork = KASGATE_PAY_NETWORK): value is string {
  if (typeof value !== "string" || value.length > 100 || value !== value.trim() || value === "") return false;
  return isKaspaAddressForNetwork(value, network) || isEvmAddress(value);
}

export const RECEIPT_MAX_LINE_ITEMS = 100;
export const RECEIPT_MAX_LINE_QUANTITY = 1_000_000;
const RECEIPT_UNIT_RE = /^(0|[1-9][0-9]{0,6})(?:\.([0-9]{1,2}))?$/;

/**
 * Receipt DISPLAY parsing of line_items, using the gateway's own limits (up to 100 lines, quantity 1-1,000,000, unit
 * price >= 0.00) rather than the stricter checkout-creation limits. Each line is validated on its own: a line that
 * fails is skipped, the others are still shown. Null when the input is not an array. Display only: the exported
 * receipt is always the gateway's raw object.
 */
export function parseReceiptLineItems(input: unknown): PayLineItem[] | null {
  if (!Array.isArray(input)) return null;
  const out: PayLineItem[] = [];
  for (const raw of input.slice(0, RECEIPT_MAX_LINE_ITEMS)) {
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) continue;
    const item = raw as Record<string, unknown>;
    if (typeof item.name !== "string" || item.name.trim() === "" || CONTROL_RE.test(item.name)) continue;
    if (typeof item.quantity !== "number" || !Number.isInteger(item.quantity) || item.quantity < 1 || item.quantity > RECEIPT_MAX_LINE_QUANTITY) continue;
    const unitText = typeof item.unit_usd === "number" && Number.isFinite(item.unit_usd) ? String(item.unit_usd) : item.unit_usd;
    if (typeof unitText !== "string") continue;
    const m = RECEIPT_UNIT_RE.exec(unitText);
    if (!m) continue;
    const line: PayLineItem = { name: item.name.trim().slice(0, MAX_ITEM_CHARS), quantity: item.quantity, unit_usd: m[1] + "." + (m[2] ?? "").padEnd(2, "0") };
    if (isValidSku(item.sku)) line.sku = item.sku;
    out.push(line);
  }
  return out;
}

/** Whole seconds left on a rate lock (0 once expired), or null when the expiry is missing or unreadable. */
export function rateLockRemainingSeconds(expiresAt: unknown, nowMs: number = Date.now()): number | null {
  if (typeof expiresAt !== "string") return null;
  const t = Date.parse(expiresAt);
  if (!Number.isFinite(t)) return null;
  return Math.max(0, Math.ceil((t - nowMs) / 1000));
}

/** "MM:SS" countdown (minutes capped at 99). */
export function formatCountdown(seconds: number): string {
  const s = Number.isFinite(seconds) && seconds > 0 ? Math.floor(seconds) : 0;
  const capped = Math.min(s, 99 * 60 + 59);
  const mm = Math.floor(capped / 60);
  const ss = capped % 60;
  return String(mm).padStart(2, "0") + ":" + String(ss).padStart(2, "0");
}

/** Exact sompi from a KAS decimal string (at most 8 decimals); null when malformed. */
export function kasToSompi(value: unknown): bigint | null {
  const text = typeof value === "number" && Number.isFinite(value) ? String(value) : value;
  if (typeof text !== "string") return null;
  const m = /^(0|[1-9][0-9]{0,11})(?:\.([0-9]{1,8}))?$/.exec(text.trim());
  if (!m) return null;
  return BigInt(m[1] ?? "0") * SOMPI_PER_KAS_BIG + BigInt((m[2] ?? "").padEnd(8, "0"));
}

/** Sompi as a fixed-point KAS decimal string without trailing zeros ("29", "0.2", "1.23456789"). */
export function sompiToKas(sompi: bigint): string {
  const negative = sompi < 0n;
  const abs = negative ? -sompi : sompi;
  const whole = abs / SOMPI_PER_KAS_BIG;
  const frac = (abs % SOMPI_PER_KAS_BIG).toString().padStart(8, "0").replace(/0+$/, "");
  return (negative ? "-" : "") + whole.toString() + (frac ? "." + frac : "");
}

/** Platform fee in sompi: ceil(gross * bps / 10_000) from 26.67 KAS (0.75 %), 0 below the 0.2 KAS minimum and at 0 bps. */
export function platformFeeSompi(gross: bigint, feeBps: bigint = PLATFORM_FEE_BPS): bigint {
  if (gross <= 0n || feeBps <= 0n) return 0n;
  const pct = (gross * feeBps + 9_999n) / 10_000n;
  // Waived (no fee output) below the 0.2 KAS minimum, i.e. under 26.67 KAS at 0.75 %; exact percentage from there.
  if (pct < PLATFORM_FEE_MIN_SOMPI) return 0n;
  return pct > gross ? gross : pct;
}

/**
 * Normalised itemized receipt for DISPLAY only (React renders every field as text). Copy and download never use this
 * view: they export the gateway's raw itemized_receipt (rawItemizedReceipt) so the signature still verifies.
 */
export interface ItemizedReceiptView {
  scheme: typeof ITEMIZED_RECEIPT_SCHEME;
  network: typeof KASGATE_PAY_NETWORK;
  receipt_id: string | null;
  session_id: string;
  order_id: string | null;
  invoice_id: string | null;
  line_items: PayLineItem[];
  gross_usd: string;
  kas_amount: string;
  kas_usd_rate: string;
  platform_fee_kas: string;
  net_settlement_kas: string;
  settlement_asset: string;
  settlement_chain: string;
  kas_tx_id: string | null;
  settlement_tx_hash: string | null;
  settlement_mode: string | null;
  tn10_sandbox: boolean;
  issued_at_utc: string | null;
  proof: {
    signed: boolean;
    key_id: string | null;
    signature: string | null;
    request_sha256: string | null;
    response_sha256: string | null;
    receipt_scheme: string | null;
  };
}

const HEX64_RE = /^[0-9a-f]{64}$/;
const HEX128_RE = /^[0-9a-f]{128}$/;
const RECEIPT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;
const RATE_RE = /^\d{1,9}(?:\.\d{1,12})?$/;
const SETTLE_HASH_RE = /^(?:0x)?[0-9a-fA-F]{64}$|^[1-9A-HJ-NP-Za-km-z]{43,88}$/;

/**
 * The gateway's itemized_receipt exactly as received (same keys, same values, same key order), or null when the session
 * carries none. Copy / Download JSON serialise this object, never a rebuilt view, so verification against the gateway's
 * canonical JSON keeps working.
 */
export function rawItemizedReceipt(session: unknown): Record<string, unknown> | null {
  if (!session || typeof session !== "object") return null;
  const ir = (session as Record<string, unknown>).itemized_receipt;
  if (!ir || typeof ir !== "object" || Array.isArray(ir)) return null;
  return ir as Record<string, unknown>;
}

/** Pretty JSON of a raw gateway receipt without reordering or renaming keys. */
export function verbatimReceiptJson(receipt: Record<string, unknown>): string {
  return JSON.stringify(receipt, null, 2);
}

function strOrNull(value: unknown, re: RegExp): string | null {
  return typeof value === "string" && re.test(value) ? value : null;
}

/**
 * Builds the itemized receipt of a settled session, preferring the gateway's itemized_receipt fields and falling back
 * to values derived from the session (fee = platform_fee_bps of the quote, waived below the 0.2 KAS minimum: 0% under 26.67 KAS, 0.75% from 26.67 KAS by default). Every field is format-checked, so a
 * hostile or malformed value is dropped rather than displayed. Null for sessions that are not settled.
 */
export function buildItemizedReceipt(session: unknown): ItemizedReceiptView | null {
  if (!session || typeof session !== "object") return null;
  const s = session as Partial<PaySession> & Record<string, unknown>;
  if (s.status !== "settled" || !isValidSessionId(s.session_id)) return null;
  const ir = s.itemized_receipt && typeof s.itemized_receipt === "object" && !Array.isArray(s.itemized_receipt) ? (s.itemized_receipt as PayItemizedReceipt) : {};
  const quoted = typeof s.quoted_sompi === "number" ? BigInt(Math.trunc(s.quoted_sompi)) : typeof s.quoted_sompi === "string" && /^\d{1,19}$/.test(s.quoted_sompi) ? BigInt(s.quoted_sompi) : null;
  const amountSompi = kasToSompi(ir.kas_amount) ?? quoted ?? 0n;
  const feeSompi = kasToSompi(ir.platform_fee_kas) ?? kasToSompi(s.platform_fee_kas) ?? platformFeeSompi(amountSompi, typeof s.platform_fee_bps === "number" && Number.isInteger(s.platform_fee_bps) && s.platform_fee_bps >= 0 ? BigInt(s.platform_fee_bps) : PLATFORM_FEE_BPS);
  const netSompi = kasToSompi(ir.net_settlement_kas) ?? kasToSompi(s.net_settlement_kas) ?? (amountSompi > feeSompi ? amountSompi - feeSompi : 0n);
  const itemsSource = ir.line_items ?? s.line_items;
  const items = itemsSource ? parseReceiptLineItems(itemsSource) : null;
  const gross = parseUsdPrice(typeof ir.gross_usd === "string" ? ir.gross_usd : s.amount_usd);
  const receipt = s.receipt && isKasgateReceiptV1(s.receipt) ? s.receipt : null;
  const kind = typeof ir.settlement_mode === "string" ? ir.settlement_mode : typeof s.settlement_mode === "string" ? s.settlement_mode : s.settlement_kind === "sandbox_simulated" ? "tn10_sandbox" : typeof s.settlement_kind === "string" ? s.settlement_kind : null;
  const sandbox = kind !== null ? kind === "tn10_sandbox" : s.payout?.status === "simulated_settled";
  const signature = strOrNull(ir.signature, HEX128_RE) ?? (receipt && typeof receipt.gateway_signature === "string" ? strOrNull(receipt.gateway_signature, HEX128_RE) : null);
  const keyId = strOrNull(ir.key_id, HEX64_RE) ?? (receipt ? strOrNull(receipt.key_id, HEX64_RE) : null);
  const rate = typeof ir.kas_usd_rate === "string" && RATE_RE.test(ir.kas_usd_rate) ? ir.kas_usd_rate : typeof s.kas_usd_rate === "string" && RATE_RE.test(s.kas_usd_rate) ? s.kas_usd_rate : "0";
  return {
    scheme: ITEMIZED_RECEIPT_SCHEME,
    network: KASGATE_PAY_NETWORK,
    receipt_id: strOrNull(ir.receipt_id, RECEIPT_ID_RE) ?? strOrNull(s.receipt_id, RECEIPT_ID_RE),
    session_id: s.session_id,
    order_id: isValidOrderRef(ir.order_id) ? ir.order_id : isValidOrderRef(s.order_id) ? s.order_id : null,
    invoice_id: isValidOrderRef(ir.invoice_id) ? ir.invoice_id : isValidOrderRef(s.invoice_id) ? s.invoice_id : null,
    line_items: items ?? [],
    gross_usd: gross.ok ? gross.value.amountUsd : "0.00",
    kas_amount: sompiToKas(amountSompi),
    kas_usd_rate: rate,
    platform_fee_kas: sompiToKas(feeSompi),
    net_settlement_kas: sompiToKas(netSompi),
    settlement_asset: typeof s.settlement_asset === "string" ? s.settlement_asset.slice(0, 16) : "",
    settlement_chain: typeof s.settlement_chain === "string" ? s.settlement_chain.slice(0, 32) : "",
    kas_tx_id: strOrNull(ir.kas_tx_id, HEX64_RE) ?? strOrNull(s.kas_tx_id, HEX64_RE) ?? strOrNull(s.txid, HEX64_RE) ?? (receipt ? strOrNull(receipt.txid, HEX64_RE) : null),
    settlement_tx_hash: strOrNull(ir.settlement_tx_hash, SETTLE_HASH_RE) ?? strOrNull(s.settlement_tx_hash, SETTLE_HASH_RE) ?? strOrNull(s.payout?.payout_tx_ref, SETTLE_HASH_RE),
    settlement_mode: kind,
    tn10_sandbox: sandbox,
    issued_at_utc: typeof ir.issued_at_utc === "string" && Number.isFinite(Date.parse(ir.issued_at_utc)) ? ir.issued_at_utc : typeof s.settled_at === "string" ? s.settled_at : null,
    proof: {
      signed: signature !== null && keyId !== null,
      key_id: keyId,
      signature,
      request_sha256: receipt ? receipt.request_sha256 : null,
      response_sha256: receipt ? receipt.response_sha256 : null,
      receipt_scheme: receipt ? receipt.scheme : null,
    },
  };
}

export function checkConfirmRequest(body: unknown): Check<ConfirmPaySessionRequest> {
  if (!body || typeof body !== "object" || Array.isArray(body)) return fail("Request body must be a JSON object.");
  const b = body as Record<string, unknown>;
  const keys = Object.keys(b);
  if (keys.length === 1 && b.sandbox_simulate === true) return ok({ sandbox_simulate: true });
  if (keys.length === 1 && isValidTn10Txid(b.txid)) return ok({ txid: b.txid });
  return fail("Send exactly one of a 64-character lowercase hex txid or sandbox_simulate: true.");
}

// Progress, receipts, snippets -------------------------------------------------------------------------------------

export const PAY_STEPS: readonly { key: string; label: string }[] = [
  { key: "pay", label: "Waiting for payment" },
  { key: "verified", label: "Confirming on Kaspa" },
  { key: "payout", label: "Settling payout" },
  { key: "receipt", label: "Paid" },
];

/** Completed steps (0-4) for a session: pending = 0; settled = 3, or 4 once a receipt is attached. */
export function completedSteps(session: Pick<PaySession, "status" | "payout" | "receipt">): number {
  if (session.status !== "settled") return 0;
  if (!session.payout) return 1;
  return session.receipt ? 4 : 3;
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

export function sha256Hex(text: string): string {
  return bytesToHex(sha256(utf8ToBytes(text)));
}

function sompiNumber(value: string | number | null): number | null {
  if (value === null) return null;
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isSafeInteger(n)) throw new Error("sompi amount out of safe range");
  return n;
}

/** The quote the receipt's request_sha256 commits to (quoted_sompi as a JSON integer, like the gateway). */
export function payQuoteForReceipt(session: Pick<PaySession, "amount_usd" | "deposit_address" | "merchant_id" | "network" | "quoted_sompi" | "session_id" | "settlement_address" | "settlement_asset" | "settlement_chain">): Record<string, unknown> {
  return {
    amount_usd: session.amount_usd,
    deposit_address: session.deposit_address,
    merchant_id: session.merchant_id,
    network: session.network,
    quoted_sompi: sompiNumber(session.quoted_sompi),
    session_id: session.session_id,
    settlement_address: session.settlement_address,
    settlement_asset: session.settlement_asset,
    settlement_chain: session.settlement_chain,
  };
}

/** request_sha256 a Pay receipt must carry for this session. */
export function payReceiptRequestSha256(session: Parameters<typeof payQuoteForReceipt>[0]): string {
  return sha256Hex(canonicalJson(payQuoteForReceipt(session)));
}

/** response_sha256 a Pay receipt must carry for this payout (payout_amount_sompi as a JSON integer or null). */
export function payReceiptResponseSha256(payout: PayoutRecord): string {
  return sha256Hex(canonicalJson({ ...payout, payout_amount_sompi: sompiNumber(payout.payout_amount_sompi) }));
}

/** Sandbox settlement reference used as the receipt txid of a simulated payment. */
export function sandboxRef(sessionId: string): string {
  return sha256Hex(SANDBOX_REF_TAG + "\n" + sessionId);
}

/** The signed bytes of a receipt: every field except gateway_signature (and the auto.js-only demo flag). */
export function receiptSignedPayload(receipt: KasgateReceiptV1): string {
  const fields: Record<string, unknown> = { ...receipt };
  delete fields.gateway_signature;
  delete fields.demo;
  return canonicalJson(fields);
}

/** Structural check of a KasGate Pay kasgate-receipt-v1 (not a signature check). */
export function isKasgateReceiptV1(value: unknown): value is KasgateReceiptV1 {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const r = value as Record<string, unknown>;
  const hex64 = (v: unknown) => typeof v === "string" && /^[0-9a-f]{64}$/.test(v);
  const demo = r.demo === true;
  return (
    r.scheme === KASGATE_RECEIPT_SCHEME &&
    typeof r.endpoint_slug === "string" &&
    /^pay(-sandbox)?\//.test(r.endpoint_slug) &&
    (hex64(r.key_id) || (demo && r.key_id === "demo-unsigned")) &&
    hex64(r.request_sha256) &&
    hex64(r.response_sha256) &&
    typeof r.response_status === "number" &&
    typeof r.settled_at === "string" &&
    hex64(r.txid) &&
    ((typeof r.gateway_signature === "string" && /^[0-9a-f]{128}$/.test(r.gateway_signature)) || (demo && r.gateway_signature === null))
  );
}

/** KAS amount in sompi for a USD amount at a USD-per-KAS rate (rounded up, like the gateway's quote_sompi). */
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
export function buildEmbedSnippet(opts: { merchant: string; settlement: SettlementRailId | "kusdt:kaspa"; address: string; stablecoinEndpoint?: string }): string {
  const endpoint = opts.stablecoinEndpoint ? parseStablecoinEndpoint(opts.stablecoinEndpoint) : null;
  return (
    '<script src="' +
    KASGATE_PAY_SCRIPT_URL +
    '" data-merchant="' +
    escapeAttr(opts.merchant) +
    '" data-settlement="' +
    opts.settlement +
    '" data-address="' +
    escapeAttr(opts.address) +
    '" data-mode="' +
    (PAY_IS_MAINNET ? "mainnet" : "testnet") +
    '"' +
    (endpoint ? ' data-stablecoin-endpoint="' + escapeAttr(endpoint) + '"' : "") +
    " async><\/script>"
  );
}

/**
 * data-stablecoin-endpoint: the base URL of the merchant's own server proxy for the gateway's merchant-authenticated
 * /v1/pay/stablecoin/* routes. https only (http only for localhost); no credentials, query or fragment. Mirrors auto.js.
 */
export function parseStablecoinEndpoint(value: string): string | null {
  try {
    const u = new URL(value.trim());
    const localhost = u.hostname === "localhost" || u.hostname === "127.0.0.1" || u.hostname === "[::1]";
    if (u.protocol !== "https:" && !(u.protocol === "http:" && localhost)) return null;
    if (u.username || u.password || u.search || u.hash) return null;
    return u.origin + u.pathname.replace(/\/+$/, "");
  } catch {
    return null;
  }
}

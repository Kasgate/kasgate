import { KASPA_NETWORK, MAX_SOMPI, SOMPI_PER_KAS } from "./config";
import { isKaspaPayAddress } from "./kasgate-pay";
import { getKasware, isWalletRejection, txIdFromSendResult, walletErrorText } from "./kasware";
import type { KaspaNetwork } from "./types";

/**
 * Canonical Kaspa payment URI builder and 1-tap wallet deep-link helpers.
 * Uses exact network HRP (kaspa: on mainnet, kaspatest: on testnet-10) with zero double-prefixing
 * and integer-sompi BigInt arithmetic (1 KAS = 100,000,000 sompi) for zero float drift.
 */

export const MAX_KASPA_URI_MEMO_CHARS = 80;
export const MAX_KASPA_URI_LABEL_CHARS = 64;

const MAINNET_ADDR_RE = /^kaspa:[a-z0-9]{61,63}$/;
const TESTNET_ADDR_RE = /^kaspatest:[a-z0-9]{61,63}$/;
const DOUBLE_PREFIX_RE = /^(?:kaspa|kaspatest):(?:kaspa|kaspatest):/i;
const CONTROL_CHARS_RE = /[\u0000-\u001f\u007f]/g;
const DECIMAL_KAS_RE = /^(0|[1-9][0-9]{0,9})(?:\.([0-9]{1,8}))?$/;

export function networkHrp(network: KaspaNetwork = KASPA_NETWORK): "kaspa:" | "kaspatest:" {
  return network === "kaspa:mainnet" ? "kaspa:" : "kaspatest:";
}

/**
 * Validates and normalizes a Kaspa address for the target network.
 * Rejects double-prefixed addresses (e.g. kaspa:kaspa:...) and mismatched HRPs.
 */
export function normalizeKaspaAddress(address: string, network: KaspaNetwork = KASPA_NETWORK): string {
  if (typeof address !== "string") throw new Error("Kaspa address must be a string.");
  const trimmed = address.trim().toLowerCase();
  if (!trimmed) throw new Error("Kaspa address is required.");
  if (DOUBLE_PREFIX_RE.test(trimmed)) {
    throw new Error("Kaspa address must not be double-prefixed.");
  }
  const expectedHrp = networkHrp(network);
  if (!trimmed.startsWith(expectedHrp)) {
    throw new Error(`Kaspa address must start with ${expectedHrp} for ${network}.`);
  }
  const re = network === "kaspa:mainnet" ? MAINNET_ADDR_RE : TESTNET_ADDR_RE;
  if (!re.test(trimmed) || !isKaspaPayAddress(trimmed, network)) {
    throw new Error("Invalid Kaspa address format or checksum.");
  }
  return trimmed;
}

/** Parses a positive integer sompi amount as BigInt without floating-point rounding. */
export function parseSompiAmount(value: bigint | number | string): bigint {
  let sompi: bigint;
  if (typeof value === "bigint") {
    sompi = value;
  } else if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) {
      throw new Error("Sompi number must be a safe integer.");
    }
    sompi = BigInt(value);
  } else if (typeof value === "string") {
    const trimmed = value.trim();
    if (!/^[0-9]{1,18}$/.test(trimmed)) {
      throw new Error("Sompi string must contain 1 to 18 decimal digits.");
    }
    sompi = BigInt(trimmed);
  } else {
    throw new Error("Unsupported sompi value.");
  }
  if (sompi <= 0n) throw new Error("Amount must be greater than zero.");
  if (sompi > MAX_SOMPI) throw new Error("Amount exceeds maximum supported sompi.");
  return sompi;
}

/**
 * Converts integer sompi to an exact decimal KAS string using BigInt arithmetic.
 * Trims trailing fractional zeros cleanly:
 *   100_000_000n -> "1"
 *   125_000_000n -> "1.25"
 *   1n           -> "0.00000001"
 */
export function sompiToKasDecimal(value: bigint | number | string): string {
  const sompi = parseSompiAmount(value);
  const whole = sompi / SOMPI_PER_KAS;
  const remainder = sompi % SOMPI_PER_KAS;
  if (remainder === 0n) return whole.toString();
  const frac = remainder.toString().padStart(8, "0").replace(/0+$/, "");
  return `${whole.toString()}.${frac}`;
}

/** Converts an exact decimal KAS string (up to 8 decimal places) to integer sompi BigInt with zero float drift. */
export function kasDecimalToSompi(kas: string): bigint {
  if (typeof kas !== "string") throw new Error("KAS amount must be a string.");
  const trimmed = kas.trim();
  const match = DECIMAL_KAS_RE.exec(trimmed);
  if (!match) throw new Error("Invalid KAS decimal amount.");
  const whole = BigInt(match[1]!);
  const fracStr = (match[2] ?? "").padEnd(8, "0");
  const frac = BigInt(fracStr);
  const total = whole * SOMPI_PER_KAS + frac;
  if (total <= 0n || total > MAX_SOMPI) throw new Error("KAS amount out of range.");
  return total;
}

export interface CanonicalKaspaUriInput {
  address: string;
  /** Exact amount in integer sompi (BigInt, safe integer, or base-10 integer string). */
  amountSompi?: bigint | number | string;
  /** Optional exact decimal KAS string (used only if amountSompi is omitted). */
  amountKas?: string;
  /** Short payment memo or intent ID bound to the checkout order. */
  memo?: string;
  /** Optional merchant or item label. */
  label?: string;
  /** Target Kaspa network (defaults to configured KASPA_NETWORK). */
  network?: KaspaNetwork;
}

function sanitizeParamText(value: string, maxChars: number): string {
  const cleaned = value.replace(CONTROL_CHARS_RE, " ").trim().replace(/\s+/g, " ");
  if (!cleaned) return "";
  return cleaned.slice(0, maxChars);
}

/**
 * Builds a canonical kaspa: (or kaspatest:) payment URI:
 *   kaspa:<payload>?amount=<exact_kas>&message=<encoded_memo>
 * Guarantees exact network HRP, zero double-prefixing, and BigInt-exact amount formatting.
 */
export function buildCanonicalKaspaUri(input: CanonicalKaspaUriInput): string {
  const network = input.network ?? KASPA_NETWORK;
  const normalizedAddress = normalizeKaspaAddress(input.address, network);
  const params: string[] = [];

  if (input.amountSompi !== undefined) {
    params.push("amount=" + sompiToKasDecimal(input.amountSompi));
  } else if (input.amountKas !== undefined && input.amountKas.trim() !== "") {
    const sompi = kasDecimalToSompi(input.amountKas);
    params.push("amount=" + sompiToKasDecimal(sompi));
  }

  if (input.label) {
    const cleanLabel = sanitizeParamText(input.label, MAX_KASPA_URI_LABEL_CHARS);
    if (cleanLabel) params.push("label=" + encodeURIComponent(cleanLabel));
  }

  if (input.memo) {
    const cleanMemo = sanitizeParamText(input.memo, MAX_KASPA_URI_MEMO_CHARS);
    if (cleanMemo) params.push("message=" + encodeURIComponent(cleanMemo));
  }

  return params.length > 0 ? `${normalizedAddress}?${params.join("&")}` : normalizedAddress;
}

export type WalletTargetId = "kasware" | "kastle" | "kaspacom" | "kaspium" | "tangem" | "ledger";

export interface WalletTarget {
  id: WalletTargetId;
  name: string;
  category: "browser" | "mobile" | "hardware";
  hint: string;
  supportsExtension: boolean;
}

export const WALLET_TARGETS: readonly WalletTarget[] = [
  { id: "kasware", name: "KasWare", category: "browser", hint: "Browser extension or URI", supportsExtension: true },
  { id: "kastle", name: "Kastle", category: "browser", hint: "Browser extension or URI", supportsExtension: true },
  { id: "kaspacom", name: "KaspaCom", category: "mobile", hint: "Mobile app deep link", supportsExtension: false },
  { id: "kaspium", name: "Kaspium", category: "mobile", hint: "Mobile app deep link", supportsExtension: false },
  { id: "tangem", name: "Tangem", category: "hardware", hint: "Tap card & scan QR", supportsExtension: false },
  { id: "ledger", name: "Ledger", category: "hardware", hint: "Hardware signer & QR", supportsExtension: false },
];

/** Validates that a URI is strictly a canonical kaspa: or kaspatest: URI before using it in an href. */
export function buildWalletDeepLink(_walletId: WalletTargetId, kaspaUri: string, network: KaspaNetwork = KASPA_NETWORK): string {
  const expectedHrp = networkHrp(network);
  const trimmed = kaspaUri.trim();
  if (!trimmed.startsWith(expectedHrp) || DOUBLE_PREFIX_RE.test(trimmed)) {
    throw new Error("Invalid Kaspa payment URI for target network.");
  }
  const qIndex = trimmed.indexOf("?");
  const addr = qIndex === -1 ? trimmed : trimmed.slice(0, qIndex);
  normalizeKaspaAddress(addr, network);
  if (/[\s\u0000-\u001f\u007f<>"'`\\]/.test(trimmed)) {
    throw new Error("Payment URI contains unsafe characters.");
  }
  return trimmed;
}

export interface InjectedKastleProvider {
  requestAccounts?: () => Promise<string[]>;
  connect?: () => Promise<unknown>;
  sendKaspa?: (toAddress: string, sompi: number) => Promise<unknown>;
}

interface BrowserWalletWindow {
  kasware?: unknown;
  kastle?: InjectedKastleProvider;
}

export function detectInjectedWallets(win: unknown = typeof window !== "undefined" ? window : undefined): {
  kasware: boolean;
  kastle: boolean;
} {
  if (!win || typeof win !== "object") return { kasware: false, kastle: false };
  const w = win as BrowserWalletWindow;
  const hasKasware = Boolean(w.kasware && typeof (w.kasware as { sendKaspa?: unknown }).sendKaspa === "function");
  const hasKastle = Boolean(w.kastle && typeof w.kastle.sendKaspa === "function");
  return { kasware: hasKasware, kastle: hasKastle };
}

export type DirectWalletPayOutcome =
  | { kind: "broadcast"; txid: string }
  | { kind: "fallback_uri"; uri: string; note: string }
  | { kind: "rejected"; message: string }
  | { kind: "error"; message: string };

/**
 * Attempts a 1-tap browser-extension send for KasWare or Kastle when installed,
 * otherwise falls back cleanly to the canonical kaspa: URI handoff.
 */
export async function payWithWalletTarget(
  walletId: WalletTargetId,
  address: string,
  amountSompi: bigint,
  kaspaUri: string,
  network: KaspaNetwork = KASPA_NETWORK,
): Promise<DirectWalletPayOutcome> {
  const safeUri = buildWalletDeepLink(walletId, kaspaUri, network);
  const normalizedAddress = normalizeKaspaAddress(address, network);
  const numericSompi = Number(amountSompi);

  if (walletId === "kasware") {
    const provider = getKasware();
    if (provider && typeof provider.sendKaspa === "function") {
      if (!Number.isSafeInteger(numericSompi) || amountSompi <= 0n) {
        return { kind: "error", message: "Payment amount is out of range for KasWare." };
      }
      try {
        await provider.requestAccounts();
        const txid = txIdFromSendResult(await provider.sendKaspa(normalizedAddress, numericSompi));
        return txid ? { kind: "broadcast", txid } : { kind: "error", message: "KasWare did not return a transaction ID." };
      } catch (err) {
        return isWalletRejection(err)
          ? { kind: "rejected", message: "Payment cancelled in KasWare." }
          : { kind: "error", message: walletErrorText(err) };
      }
    }
    return { kind: "fallback_uri", uri: safeUri, note: "Opening Kaspa payment link (install KasWare for 1-click browser signing)." };
  }

  if (walletId === "kastle") {
    const w = typeof window !== "undefined" ? (window as unknown as BrowserWalletWindow) : undefined;
    const provider = w?.kastle;
    if (provider && typeof provider.sendKaspa === "function") {
      if (!Number.isSafeInteger(numericSompi) || amountSompi <= 0n) {
        return { kind: "error", message: "Payment amount is out of range for Kastle." };
      }
      try {
        if (typeof provider.requestAccounts === "function") await provider.requestAccounts();
        else if (typeof provider.connect === "function") await provider.connect();
        const txid = txIdFromSendResult(await provider.sendKaspa(normalizedAddress, numericSompi));
        return txid ? { kind: "broadcast", txid } : { kind: "error", message: "Kastle did not return a transaction ID." };
      } catch (err) {
        return isWalletRejection(err)
          ? { kind: "rejected", message: "Payment cancelled in Kastle." }
          : { kind: "error", message: walletErrorText(err) };
      }
    }
    return { kind: "fallback_uri", uri: safeUri, note: "Opening Kaspa payment link (install Kastle for 1-click browser signing)." };
  }

  const target = WALLET_TARGETS.find((t) => t.id === walletId);
  return {
    kind: "fallback_uri",
    uri: safeUri,
    note: target?.category === "hardware"
      ? `Scan the QR code with ${target.name} or open your companion wallet app.`
      : `Opening payment in ${target?.name ?? "your Kaspa wallet"}.`,
  };
}

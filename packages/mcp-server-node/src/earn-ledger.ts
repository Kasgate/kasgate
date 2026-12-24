/** Receipt-bound earn hooks (kasgate-receipt-v1 / v2 BIP-340 verification) and unified earn/spend ledger. */

import fs from "node:fs";
import path from "node:path";
import { utf8ToBytes } from "@noble/hashes/utils.js";
import {
  bip340TaggedHash,
  canonicalJson,
  sha256Hex,
  timingSafeHexEqual,
  verifyBip340Schnorr,
  type KaspaAgentKey,
} from "./crypto.js";
import { computeSpendHeadroom, type ParsedPolicy } from "./policy.js";
import { parseSompiString, sompiToKas } from "./sompi.js";
import {
  atomicWriteSecureFile,
  expandHome,
  readSecureFileIfExists,
  SpendLedger,
  withFileLock,
  type FileLockOptions,
} from "./storage.js";
import type {
  AgentBucketSummary,
  AgentKeyPublicSummary,
  AgentLedgerSummaryResult,
  CaipNetwork,
  EarnLedgerEntry,
  EarnLedgerFile,
  KusdtSettlementReceiptBlock,
  LedgerAsset,
  UnifiedLedgerRow,
} from "./types.js";

export const RECEIPT_SCHEME_V1 = "kasgate-receipt-v1" as const;
export const RECEIPT_TAG_V1 = "KasGate-Receipt-v1" as const;
export const RECEIPT_SCHEME_V2 = "kasgate-receipt-v2" as const;
export const RECEIPT_TAG_V2 = "KasGate-Receipt-v2" as const;
export const V1_RECEIPT_NETWORK: CaipNetwork = "kaspa:testnet-10";
export const KUSDT_DECIMALS = 6 as const;
export const KUSDT_UNITS_PER_TOKEN = 1_000_000n;
export const MAINNET_KUSDT_COVENANT_ID =
  "50b3477e7368d0c5bfbd64483b4607350ec411377972f33e40b2d4b6d1513fd3" as const;

const HEX64_RE = /^[0-9a-f]{64}$/;
const HEX128_RE = /^[0-9a-f]{128}$/;
const KUSDT_SETTLEMENT_KEYS = new Set([
  "covenant_id",
  "amount_units",
  "decimals",
  "output_index",
  "txid",
  "network",
]);

/** Strictly parse a non-negative integer kUSDT base-unit string (6 decimals). */
export function parseKusdtUnitsString(value: string, fieldName = "amountUnits"): bigint {
  if (typeof value !== "string" || !/^[0-9]+$/.test(value.trim())) {
    throw new EarnLedgerError(`${fieldName} must be a non-negative integer string`);
  }
  return BigInt(value.trim());
}

/** Convert a decimal kUSDT string (up to 6 decimal places) into exact integer base units. */
export function kusdtToUnits(amountText: string): bigint {
  const trimmed = amountText.trim();
  if (!/^[0-9]+(?:\.[0-9]{1,6})?$/.test(trimmed)) {
    throw new EarnLedgerError(`Invalid kUSDT decimal amount: ${JSON.stringify(amountText)}`);
  }
  const [whole, frac = ""] = trimmed.split(".");
  const padded = frac.padEnd(KUSDT_DECIMALS, "0");
  return BigInt(whole!) * KUSDT_UNITS_PER_TOKEN + BigInt(padded);
}

/** Format an integer kUSDT base-unit amount (signed or unsigned) with 6 decimal places. */
export function unitsToKusdt(units: bigint): string {
  const neg = units < 0n;
  const abs = neg ? -units : units;
  const whole = abs / KUSDT_UNITS_PER_TOKEN;
  const frac = (abs % KUSDT_UNITS_PER_TOKEN).toString().padStart(KUSDT_DECIMALS, "0");
  return `${neg ? "-" : ""}${whole.toString()}.${frac}`;
}

function parseKusdtSettlementBlock(value: unknown): KusdtSettlementReceiptBlock {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new EarnReceiptError("kusdt_settlement must be a JSON object");
  }
  const rec = value as Record<string, unknown>;
  for (const key of Object.keys(rec)) {
    if (!KUSDT_SETTLEMENT_KEYS.has(key)) {
      throw new EarnReceiptError(`kusdt_settlement contains unexpected field ${key}`);
    }
  }
  if (typeof rec.covenant_id !== "string" || !HEX64_RE.test(rec.covenant_id)) {
    throw new EarnReceiptError("kusdt_settlement.covenant_id must be 64 lowercase hex characters");
  }
  if (rec.covenant_id === MAINNET_KUSDT_COVENANT_ID) {
    throw new EarnReceiptError("mainnet kUSDT covenant_id is not allowed");
  }
  if (
    typeof rec.amount_units !== "number" ||
    !Number.isSafeInteger(rec.amount_units) ||
    rec.amount_units < 1
  ) {
    throw new EarnReceiptError("kusdt_settlement.amount_units must be a positive integer");
  }
  if (typeof rec.decimals !== "number" || rec.decimals !== KUSDT_DECIMALS) {
    throw new EarnReceiptError("kusdt_settlement.decimals must be 6");
  }
  if (
    typeof rec.output_index !== "number" ||
    !Number.isSafeInteger(rec.output_index) ||
    rec.output_index < 0
  ) {
    throw new EarnReceiptError("kusdt_settlement.output_index must be a non-negative integer");
  }
  if (typeof rec.txid !== "string" || !HEX64_RE.test(rec.txid)) {
    throw new EarnReceiptError("kusdt_settlement.txid must be 64 lowercase hex characters");
  }
  if (rec.network !== "kaspa:testnet-10") {
    throw new EarnReceiptError("kusdt_settlement.network must be kaspa:testnet-10");
  }
  return {
    covenant_id: rec.covenant_id,
    amount_units: rec.amount_units,
    decimals: 6,
    output_index: rec.output_index,
    txid: rec.txid,
    network: "kaspa:testnet-10",
  };
}

export class EarnReceiptError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "EarnReceiptError";
  }
}

export class EarnLedgerError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "EarnLedgerError";
  }
}

export function defaultEarnLedgerPath(walletPath: string, env: NodeJS.ProcessEnv = process.env): string {
  const configured = env.KASGATE_EARN_LEDGER_PATH?.trim();
  if (configured) {
    return expandHome(configured);
  }
  return path.join(path.dirname(walletPath), "earn-ledger.json");
}

/** Return the BIP-340 tag for a receipt scheme, matching apps/gateway/app/receipts.py byte-for-byte. */
export function receiptTagForScheme(scheme: unknown): string {
  if (scheme === RECEIPT_SCHEME_V1) return RECEIPT_TAG_V1;
  if (scheme === RECEIPT_SCHEME_V2) return RECEIPT_TAG_V2;
  throw new EarnReceiptError(`Unknown receipt scheme: ${JSON.stringify(scheme)}`);
}

/** Compute the exact 32-byte BIP-340 tagged hash signed by KasGate gateway receipts. */
export function receiptDigest(fields: Record<string, unknown>): Uint8Array {
  const tag = receiptTagForScheme(fields.scheme ?? RECEIPT_SCHEME_V1);
  return bip340TaggedHash(tag, utf8ToBytes(canonicalJson(fields)));
}

/** Sign a receipt object with a gateway signing key (primarily for testing and local verification). */
export function signKasGateReceipt(
  fields: Record<string, unknown>,
  gatewayKey: KaspaAgentKey,
): Record<string, unknown> {
  const signedFields: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(fields)) {
    if (k !== "gateway_signature" && v !== undefined) {
      signedFields[k] = v;
    }
  }
  const digest = receiptDigest(signedFields);
  return {
    ...signedFields,
    gateway_signature: gatewayKey.signDigest(digest),
  };
}

export interface VerifiedKasGateReceipt {
  receiptId: string;
  scheme: string;
  keyId: string;
  endpointSlug: string;
  requestSha256: string;
  responseSha256: string;
  responseStatus: number;
  settledAt: string;
  txid: string | null;
  destination: string | null;
  amountSompi: string | null;
  kusdtSettlement: KusdtSettlementReceiptBlock | null;
  raw: Record<string, unknown>;
}

/**
 * Verify a KasGate gateway delivery receipt (kasgate-receipt-v1 or kasgate-receipt-v2)
 * byte-for-byte against apps/gateway/app/receipts.py's JCS + BIP-340 tagged-hash rules.
 */
export function verifyKasGateReceipt(
  receipt: unknown,
  opts: {
    gatewayPubkey: string | readonly string[];
    network?: CaipNetwork;
    gatewayOrigin?: string;
  },
): VerifiedKasGateReceipt {
  if (typeof receipt !== "object" || receipt === null || Array.isArray(receipt)) {
    throw new EarnReceiptError("Receipt must be a JSON object");
  }
  const rec = receipt as Record<string, unknown>;
  const signature = rec.gateway_signature;
  if (typeof signature !== "string" || !HEX128_RE.test(signature)) {
    throw new EarnReceiptError("Receipt gateway_signature must be 128 lowercase hex characters");
  }

  const fields: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(rec)) {
    if (k !== "gateway_signature") {
      fields[k] = v;
    }
  }

  const scheme = fields.scheme;
  if (scheme !== RECEIPT_SCHEME_V1 && scheme !== RECEIPT_SCHEME_V2) {
    throw new EarnReceiptError(`Unsupported receipt scheme: ${JSON.stringify(scheme)}`);
  }

  if (scheme === RECEIPT_SCHEME_V1) {
    if ("network" in fields || "gateway_origin" in fields) {
      throw new EarnReceiptError("kasgate-receipt-v1 must not carry network or gateway_origin");
    }
    if (opts.network !== undefined && opts.network !== V1_RECEIPT_NETWORK) {
      throw new EarnReceiptError(
        `kasgate-receipt-v1 is valid on ${V1_RECEIPT_NETWORK} only, not ${opts.network}`,
      );
    }
  } else {
    if (typeof fields.network !== "string") {
      throw new EarnReceiptError("kasgate-receipt-v2 requires a network field");
    }
    if (opts.network !== undefined && fields.network !== opts.network) {
      throw new EarnReceiptError(
        `Receipt network ${JSON.stringify(fields.network)} does not match expected ${opts.network}`,
      );
    }
    if (opts.gatewayOrigin !== undefined && fields.gateway_origin !== opts.gatewayOrigin) {
      throw new EarnReceiptError(
        `Receipt gateway_origin ${JSON.stringify(fields.gateway_origin)} does not match ${opts.gatewayOrigin}`,
      );
    }
  }

  const endpointSlug = fields.endpoint_slug;
  const keyId = fields.key_id;
  const requestSha256 = fields.request_sha256;
  const responseSha256 = fields.response_sha256;
  const responseStatus = fields.response_status;
  const settledAt = fields.settled_at;

  if (typeof endpointSlug !== "string" || endpointSlug.trim().length === 0) {
    throw new EarnReceiptError("Receipt is missing endpoint_slug");
  }
  if (typeof keyId !== "string" || !HEX64_RE.test(keyId)) {
    throw new EarnReceiptError("Receipt key_id must be 64 lowercase hex characters");
  }
  if (typeof requestSha256 !== "string" || !HEX64_RE.test(requestSha256)) {
    throw new EarnReceiptError("Receipt request_sha256 must be 64 lowercase hex characters");
  }
  if (typeof responseSha256 !== "string" || !HEX64_RE.test(responseSha256)) {
    throw new EarnReceiptError("Receipt response_sha256 must be 64 lowercase hex characters");
  }
  if (typeof responseStatus !== "number" || !Number.isInteger(responseStatus)) {
    throw new EarnReceiptError("Receipt response_status must be an integer");
  }
  if (typeof settledAt !== "string" || settledAt.trim().length === 0) {
    throw new EarnReceiptError("Receipt is missing settled_at");
  }

  if ("response_bytes" in fields && fields.response_bytes !== undefined) {
    const size = fields.response_bytes;
    if (typeof size !== "number" || !Number.isSafeInteger(size) || size < 0) {
      throw new EarnReceiptError("Receipt response_bytes must be a non-negative JSON integer");
    }
  }

  const isChannel = fields.payment_kind === "channel";
  let txid: string | null = null;
  let derivedReceiptId: string;
  if (isChannel) {
    if (typeof fields.channel_id !== "string" || !HEX64_RE.test(fields.channel_id)) {
      throw new EarnReceiptError("Channel receipt is missing valid channel_id");
    }
    if (typeof fields.sequence !== "number" || !Number.isInteger(fields.sequence) || fields.sequence <= 0) {
      throw new EarnReceiptError("Channel receipt is missing valid positive sequence");
    }
    derivedReceiptId = `channel:${fields.channel_id}:${fields.sequence}`;
  } else {
    if (typeof fields.txid !== "string" || fields.txid.trim().length === 0) {
      throw new EarnReceiptError("Receipt is missing txid");
    }
    txid = fields.txid;
    derivedReceiptId = txid;
  }

  const explicitReceiptId =
    typeof fields.receipt_id === "string" && fields.receipt_id.trim().length > 0
      ? fields.receipt_id.trim()
      : derivedReceiptId;

  const allowedKeys = new Set(
    (typeof opts.gatewayPubkey === "string" ? [opts.gatewayPubkey] : [...opts.gatewayPubkey]).map((k) =>
      k.trim().toLowerCase(),
    ),
  );
  if (!allowedKeys.has(keyId)) {
    throw new EarnReceiptError("Receipt key_id does not match trusted gatewayPubkey");
  }

  const digest = receiptDigest(fields);
  if (!verifyBip340Schnorr(digest, keyId, signature)) {
    throw new EarnReceiptError("Receipt gateway_signature failed BIP-340 verification");
  }

  // Extract payout destination from signed receipt fields if present
  let destination: string | null = null;
  if (typeof fields.payout_destination === "string" && fields.payout_destination.trim().length > 0) {
    destination = fields.payout_destination.trim();
  } else if (typeof fields.destination === "string" && fields.destination.trim().length > 0) {
    destination = fields.destination.trim();
  } else if (
    typeof fields.stablecoin_settlement === "object" &&
    fields.stablecoin_settlement !== null &&
    !Array.isArray(fields.stablecoin_settlement)
  ) {
    const dest = (fields.stablecoin_settlement as Record<string, unknown>).destination_address;
    if (typeof dest === "string" && dest.trim().length > 0) {
      destination = dest.trim();
    }
  }

  // Extract amount in sompi if present in signed receipt
  let amountSompi: string | null = null;
  const rawAmount = fields.amount_sompi ?? fields.settled_sompi;
  if (typeof rawAmount === "string" && rawAmount.trim().length > 0) {
    try {
      amountSompi = parseSompiString(rawAmount, "receipt amount_sompi").toString();
    } catch (err) {
      throw new EarnReceiptError(err instanceof Error ? err.message : String(err));
    }
  } else if (typeof rawAmount === "number" && Number.isSafeInteger(rawAmount) && rawAmount >= 0) {
    amountSompi = BigInt(rawAmount).toString();
  }

  let kusdtSettlement: KusdtSettlementReceiptBlock | null = null;
  if ("kusdt_settlement" in fields && fields.kusdt_settlement !== undefined && fields.kusdt_settlement !== null) {
    if (scheme !== RECEIPT_SCHEME_V2) {
      throw new EarnReceiptError("kusdt_settlement is only valid on kasgate-receipt-v2");
    }
    const parsedKusdt = parseKusdtSettlementBlock(fields.kusdt_settlement);
    if (parsedKusdt.network !== fields.network) {
      throw new EarnReceiptError("kusdt_settlement.network must match receipt network");
    }
    if (txid === null || parsedKusdt.txid !== txid) {
      throw new EarnReceiptError("kusdt_settlement.txid must match receipt txid");
    }
    kusdtSettlement = parsedKusdt;
  }

  return {
    receiptId: explicitReceiptId,
    scheme,
    keyId,
    endpointSlug,
    requestSha256,
    responseSha256,
    responseStatus,
    settledAt,
    txid,
    destination,
    amountSompi,
    kusdtSettlement,
    raw: { ...rec },
  };
}

/**
 * Atomic 0600 earn ledger with cross-process lockfile (PID-liveness stale-lock check)
 * and strict receipt_id replay protection.
 */
export class EarnLedger {
  readonly filePath: string;
  readonly #now: () => number;
  readonly #lockOptions: FileLockOptions;

  constructor(
    filePath: string,
    now: () => number = () => Date.now(),
    lockOptions: FileLockOptions = {},
  ) {
    this.filePath = path.resolve(filePath);
    this.#now = now;
    this.#lockOptions = lockOptions;
  }

  async withLock<T>(fn: () => Promise<T>): Promise<T> {
    return withFileLock(this.filePath, fn, this.#lockOptions);
  }

  private readEntries(): EarnLedgerEntry[] {
    // Only ENOENT means an empty ledger; dangling symlinks and insecure files fail closed.
    const text = readSecureFileIfExists(this.filePath);
    if (text === null) {
      return [];
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch {
      throw new EarnLedgerError(`Earn ledger at ${this.filePath} is corrupted (invalid JSON)`);
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new EarnLedgerError(`Earn ledger at ${this.filePath} has invalid root structure`);
    }
    const rec = parsed as Record<string, unknown>;
    if (rec.version !== 1 || !Array.isArray(rec.entries)) {
      throw new EarnLedgerError(`Earn ledger at ${this.filePath} has unsupported version or entries field`);
    }
    const entries: EarnLedgerEntry[] = [];
    for (const item of rec.entries) {
      if (typeof item !== "object" || item === null || Array.isArray(item)) {
        throw new EarnLedgerError("Earn ledger contains malformed entry");
      }
      const entry = item as Record<string, unknown>;
      if (
        typeof entry.receiptId !== "string" ||
        typeof entry.timestampMs !== "number" ||
        !Number.isFinite(entry.timestampMs) ||
        typeof entry.settledAt !== "string" ||
        typeof entry.endpointSlug !== "string" ||
        typeof entry.amountSompi !== "string" ||
        typeof entry.destination !== "string" ||
        typeof entry.responseSha256 !== "string" ||
        typeof entry.scheme !== "string" ||
        typeof entry.keyId !== "string"
      ) {
        throw new EarnLedgerError("Earn ledger entry is missing required fields");
      }
      parseSompiString(entry.amountSompi, "earn ledger amountSompi");
      let assetFields: {
        asset?: LedgerAsset;
        amountUnits?: string;
        kusdtSettlement?: KusdtSettlementReceiptBlock | null;
      } = {};
      if (entry.asset !== undefined) {
        if (entry.asset !== "KAS" && entry.asset !== "KUSDT") {
          throw new EarnLedgerError("Earn ledger entry has unsupported asset");
        }
        if (entry.asset === "KUSDT") {
          if (typeof entry.amountUnits !== "string") {
            throw new EarnLedgerError("Earn ledger KUSDT entry requires amountUnits");
          }
          const units = parseKusdtUnitsString(entry.amountUnits, "earn ledger amountUnits");
          if (units <= 0n) {
            throw new EarnLedgerError("Earn ledger KUSDT amountUnits must be positive");
          }
          const ks =
            entry.kusdtSettlement !== undefined && entry.kusdtSettlement !== null
              ? parseKusdtSettlementBlock(entry.kusdtSettlement)
              : null;
          assetFields = { asset: "KUSDT", amountUnits: units.toString(), kusdtSettlement: ks };
        } else {
          assetFields = { asset: "KAS" };
        }
      }
      entries.push({
        receiptId: entry.receiptId,
        timestampMs: entry.timestampMs,
        settledAt: entry.settledAt,
        endpointSlug: entry.endpointSlug,
        amountSompi: entry.amountSompi,
        ...assetFields,
        destination: entry.destination,
        responseSha256: entry.responseSha256,
        scheme: entry.scheme,
        keyId: entry.keyId,
        agentKeyId: typeof entry.agentKeyId === "string" ? entry.agentKeyId : null,
        txid: typeof entry.txid === "string" ? entry.txid : null,
      });
    }
    return entries;
  }

  private writeEntries(entries: readonly EarnLedgerEntry[]): void {
    const file: EarnLedgerFile = {
      version: 1,
      entries: [...entries],
    };
    atomicWriteSecureFile(this.filePath, JSON.stringify(file, null, 2) + "\n");
  }

  listEntries(filter?: { agentKeyId?: string }): EarnLedgerEntry[] {
    const entries = this.readEntries();
    if (filter?.agentKeyId) {
      return entries.filter((entry) => entry.agentKeyId === filter.agentKeyId);
    }
    return entries;
  }

  hasReceiptId(receiptId: string): boolean {
    return this.readEntries().some((entry) => entry.receiptId === receiptId);
  }

  /** Append a verified earn entry under lock, rejecting duplicate/replayed receiptIds. */
  async appendVerifiedEntry(entry: Omit<EarnLedgerEntry, "timestampMs"> & { timestampMs?: number }): Promise<EarnLedgerEntry> {
    return this.withLock(async () => {
      // Validate the amount before persisting so no malformed or negative sompi string can brick the ledger.
      let normalizedAmount: string;
      try {
        normalizedAmount = parseSompiString(entry.amountSompi, "earn ledger amountSompi").toString();
      } catch (err) {
        throw new EarnReceiptError(
          `Invalid earn amountSompi ${JSON.stringify(entry.amountSompi)}: ${err instanceof Error ? err.message : String(err)}`,
        );
      }
      const existing = this.readEntries();
      if (existing.some((e) => e.receiptId === entry.receiptId)) {
        throw new EarnReceiptError(`Duplicate/replayed receipt_id "${entry.receiptId}" refused`);
      }
      let normalizedKusdtUnits: string | undefined = entry.amountUnits;
      if (entry.asset === "KUSDT") {
        if (typeof entry.amountUnits !== "string") {
          throw new EarnReceiptError("KUSDT earn entry requires positive integer amountUnits");
        }
        const parsedUnits = parseKusdtUnitsString(entry.amountUnits, "earn ledger amountUnits");
        if (parsedUnits <= 0n) {
          throw new EarnReceiptError("KUSDT earn amountUnits must be positive");
        }
        normalizedKusdtUnits = parsedUnits.toString();
      }
      const record: EarnLedgerEntry = {
        ...entry,
        amountSompi: normalizedAmount,
        ...(normalizedKusdtUnits !== undefined ? { amountUnits: normalizedKusdtUnits } : {}),
        timestampMs: entry.timestampMs ?? this.#now(),
      };
      this.writeEntries([...existing, record]);
      return record;
    });
  }
}

export interface VerifyAndRecordEarnOptions {
  earnLedgerPath?: string;
  earnLedger?: EarnLedger;
  agentKeyId?: string | null;
  amountSompi?: string | bigint;
  /** Optional out-of-band settlement destination when using a base v1 receipt without a destination field. */
  receiptDestination?: string;
  network?: CaipNetwork;
  gatewayOrigin?: string;
}

/**
 * Verify a gateway-signed kasgate-receipt-v1/v2 delivery receipt and atomically record the earning:
 * 1. Verifies the BIP-340 gateway signature against gatewayPubkey.
 * 2. Verifies response_sha256 === sha256(responseBody) in constant time.
 * 3. Verifies payout destination matches expectedDestination.
 * 4. Rejects duplicate/replayed receipt_ids under cross-process lock.
 * 5. Atomically appends to ~/.kasgate/earn-ledger.json (0600).
 */
export async function verifyAndRecordEarnedReceipt(
  receipt: unknown,
  responseBody: string | Uint8Array,
  expectedDestination: string,
  gatewayPubkey: string | readonly string[],
  options: VerifyAndRecordEarnOptions = {},
): Promise<EarnLedgerEntry> {
  const expectedDestNorm = expectedDestination.trim().toLowerCase();
  if (expectedDestNorm.length === 0) {
    throw new EarnReceiptError("expectedDestination must be a non-empty KAS or KasGate Pay destination");
  }

  const verified = verifyKasGateReceipt(receipt, {
    gatewayPubkey,
    network: options.network,
    gatewayOrigin: options.gatewayOrigin,
  });

  // 2. Verify exact response_sha256 binding
  const actualBodySha256 = sha256Hex(responseBody);
  if (!timingSafeHexEqual(actualBodySha256, verified.responseSha256)) {
    throw new EarnReceiptError(
      `Receipt response_sha256 mismatch: expected ${verified.responseSha256}, got ${actualBodySha256}`,
    );
  }
  const signedBytes = verified.raw.response_bytes;
  if (typeof signedBytes === "number") {
    const actualBytes =
      typeof responseBody === "string" ? utf8ToBytes(responseBody).byteLength : responseBody.byteLength;
    if (signedBytes !== actualBytes) {
      throw new EarnReceiptError(
        `Receipt response_bytes mismatch: expected ${signedBytes}, got ${actualBytes}`,
      );
    }
  }

  // 3. Verify payout destination matches owner's expected destination
  const effectiveDest = verified.destination ?? options.receiptDestination?.trim() ?? null;
  if (effectiveDest === null || effectiveDest.length === 0) {
    throw new EarnReceiptError("Receipt is missing payout destination; refusing unattributed earning");
  }
  if (effectiveDest.toLowerCase() !== expectedDestNorm) {
    throw new EarnReceiptError(
      `Receipt payout destination ${JSON.stringify(effectiveDest)} does not match expected ${JSON.stringify(expectedDestination)}`,
    );
  }

  // 4. Resolve amount (kUSDT base units when kusdt_settlement is present, else KAS sompi)
  if (verified.kusdtSettlement !== null) {
    if (options.network !== undefined && options.network !== "kaspa:testnet-10") {
      throw new EarnReceiptError("kusdt_settlement receipts are valid on kaspa:testnet-10 only");
    }
    const ledger =
      options.earnLedger ??
      new EarnLedger(
        options.earnLedgerPath ??
          defaultEarnLedgerPath(path.join(expandHome("~/.kasgate"), "wallet.json")),
      );
    return ledger.appendVerifiedEntry({
      receiptId: verified.receiptId,
      settledAt: verified.settledAt,
      endpointSlug: verified.endpointSlug,
      amountSompi: "0",
      asset: "KUSDT",
      amountUnits: String(verified.kusdtSettlement.amount_units),
      kusdtSettlement: verified.kusdtSettlement,
      destination: effectiveDest,
      responseSha256: verified.responseSha256,
      scheme: verified.scheme,
      keyId: verified.keyId,
      agentKeyId: options.agentKeyId ?? null,
      txid: verified.txid,
    });
  }

  let amountSompiStr: string;
  if (verified.amountSompi !== null) {
    amountSompiStr = verified.amountSompi;
  } else if (options.amountSompi !== undefined) {
    if (typeof options.amountSompi === "bigint") {
      if (options.amountSompi < 0n) {
        throw new EarnReceiptError("amountSompi must not be negative");
      }
      amountSompiStr = options.amountSompi.toString();
    } else {
      try {
        amountSompiStr = parseSompiString(options.amountSompi, "amountSompi").toString();
      } catch (err) {
        throw new EarnReceiptError(err instanceof Error ? err.message : String(err));
      }
    }
  } else {
    amountSompiStr = "0";
  }

  // 5. Append atomically with replay check under file lock
  const ledger =
    options.earnLedger ??
    new EarnLedger(options.earnLedgerPath ?? defaultEarnLedgerPath(path.join(expandHome("~"), ".kasgate", "wallet.json")));

  return ledger.appendVerifiedEntry({
    receiptId: verified.receiptId,
    settledAt: verified.settledAt,
    endpointSlug: verified.endpointSlug,
    amountSompi: amountSompiStr,
    destination: effectiveDest,
    responseSha256: verified.responseSha256,
    scheme: verified.scheme,
    keyId: verified.keyId,
    agentKeyId: options.agentKeyId ?? null,
    txid: verified.txid,
  });
}

function formatSignedSompiToKas(sompi: bigint): string {
  if (sompi < 0n) {
    return `-${sompiToKas(-sompi)}`;
  }
  return sompiToKas(sompi);
}

/** Neutralize spreadsheet formula injection and RFC 4180 quote a CSV cell. */
function csvCell(value: string | number | null | undefined): string {
  const raw = value === null || value === undefined ? "" : String(value);
  const safe = /^(?:[\s]*[=+\-@]|[\t\r\n])/.test(raw) ? `'${raw}` : raw;
  if (/[",\n\r]/.test(safe)) {
    return `"${safe.replace(/"/g, '""')}"`;
  }
  return safe;
}

/** Build unified chronological earn + spend rows and per-agent summary totals. */
export function collectUnifiedLedger(input: {
  spendLedger: SpendLedger;
  earnLedger: EarnLedger;
  agentKeyId?: string;
}): {
  rows: UnifiedLedgerRow[];
  spendTotalSompi: bigint;
  earnTotalSompi: bigint;
  netSompi: bigint;
  spendTotalKusdtUnits: bigint;
  earnTotalKusdtUnits: bigint;
  netKusdtUnits: bigint;
  spendCount: number;
  earnCount: number;
  byAgentKey: AgentBucketSummary[];
} {
  const filter = input.agentKeyId ? { agentKeyId: input.agentKeyId } : undefined;
  const spends = input.spendLedger.listEntries(filter);
  const earns = input.earnLedger.listEntries(filter);

  const rows: UnifiedLedgerRow[] = [];
  let spendTotalSompi = 0n;
  let earnTotalSompi = 0n;
  let spendTotalKusdtUnits = 0n;
  let earnTotalKusdtUnits = 0n;

  const buckets = new Map<
    string,
    { spendSompi: bigint; earnSompi: bigint; spendCount: number; earnCount: number }
  >();
  const touchBucket = (key: string) => {
    let b = buckets.get(key);
    if (!b) {
      b = { spendSompi: 0n, earnSompi: 0n, spendCount: 0, earnCount: 0 };
      buckets.set(key, b);
    }
    return b;
  };

  for (const s of spends) {
    const amt = parseSompiString(s.amountSompi, "spend amountSompi");
    if (s.asset === "KUSDT" && s.amountUnits !== undefined) {
      spendTotalKusdtUnits += parseKusdtUnitsString(s.amountUnits, "spend amountUnits");
    } else {
      spendTotalSompi += amt;
    }
    const bucketKey = s.agentKeyId ?? "treasury";
    const bucket = touchBucket(bucketKey);
    if (s.asset !== "KUSDT") {
      bucket.spendSompi += amt;
    }
    bucket.spendCount += 1;

    rows.push({
      type: "spend",
      id: s.id,
      timestampMs: s.timestampMs,
      timestampIso: new Date(s.timestampMs).toISOString(),
      agentKeyId: s.agentKeyId ?? null,
      slug: s.slug,
      amountSompi: s.amountSompi,
      amountKas: sompiToKas(amt),
      railOrScheme: s.rail,
      reference: s.reference,
      destination: null,
    });
  }

  for (const e of earns) {
    const amt = parseSompiString(e.amountSompi, "earn amountSompi");
    if (e.asset === "KUSDT" && e.amountUnits !== undefined) {
      earnTotalKusdtUnits += parseKusdtUnitsString(e.amountUnits, "earn amountUnits");
    } else {
      earnTotalSompi += amt;
    }
    const bucketKey = e.agentKeyId ?? "treasury";
    const bucket = touchBucket(bucketKey);
    if (e.asset !== "KUSDT") {
      bucket.earnSompi += amt;
    }
    bucket.earnCount += 1;

    rows.push({
      type: "earn",
      id: e.receiptId,
      timestampMs: e.timestampMs,
      timestampIso: new Date(e.timestampMs).toISOString(),
      agentKeyId: e.agentKeyId,
      slug: e.endpointSlug,
      amountSompi: e.amountSompi,
      amountKas: sompiToKas(amt),
      railOrScheme: e.scheme,
      reference: e.txid ?? e.receiptId,
      destination: e.destination,
    });
  }

  rows.sort((a, b) => a.timestampMs - b.timestampMs);

  const byAgentKey: AgentBucketSummary[] = [...buckets.entries()]
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .map(([agentKeyId, b]) => {
      const net = b.earnSompi - b.spendSompi;
      return {
        agentKeyId,
        spendTotalSompi: b.spendSompi.toString(),
        spendTotalKas: sompiToKas(b.spendSompi),
        earnTotalSompi: b.earnSompi.toString(),
        earnTotalKas: sompiToKas(b.earnSompi),
        netSompi: net.toString(),
        netKas: formatSignedSompiToKas(net),
        spendCount: b.spendCount,
        earnCount: b.earnCount,
      };
    });

  return {
    rows,
    spendTotalSompi,
    earnTotalSompi,
    netSompi: earnTotalSompi - spendTotalSompi,
    spendTotalKusdtUnits,
    earnTotalKusdtUnits,
    netKusdtUnits: earnTotalKusdtUnits - spendTotalKusdtUnits,
    spendCount: spends.length,
    earnCount: earns.length,
    byAgentKey,
  };
}

/** Export the unified per-agent earn/spend ledger as JSON or formula-safe CSV. */
export function exportUnifiedLedger(input: {
  spendLedger: SpendLedger;
  earnLedger: EarnLedger;
  format: "json" | "csv";
  agentKeyId?: string;
}): string {
  const collected = collectUnifiedLedger(input);

  if (input.format === "json") {
    return (
      JSON.stringify(
        {
          exportedAt: new Date().toISOString(),
          filterAgentKeyId: input.agentKeyId ?? null,
          summary: {
            spendTotalSompi: collected.spendTotalSompi.toString(),
            spendTotalKas: sompiToKas(collected.spendTotalSompi),
            earnTotalSompi: collected.earnTotalSompi.toString(),
            earnTotalKas: sompiToKas(collected.earnTotalSompi),
            netSompi: collected.netSompi.toString(),
            netKas: formatSignedSompiToKas(collected.netSompi),
            spendCount: collected.spendCount,
            earnCount: collected.earnCount,
            byAgentKey: collected.byAgentKey,
          },
          entries: collected.rows,
        },
        null,
        2,
      ) + "\n"
    );
  }

  const header = [
    "type",
    "id",
    "timestamp_iso",
    "agent_key_id",
    "slug",
    "amount_sompi",
    "amount_kas",
    "rail_or_scheme",
    "reference",
    "destination",
  ].join(",");

  const lines = [header];
  for (const row of collected.rows) {
    lines.push(
      [
        csvCell(row.type),
        csvCell(row.id),
        csvCell(row.timestampIso),
        csvCell(row.agentKeyId ?? ""),
        csvCell(row.slug),
        csvCell(row.amountSompi),
        csvCell(row.amountKas),
        csvCell(row.railOrScheme),
        csvCell(row.reference ?? ""),
        csvCell(row.destination ?? ""),
      ].join(","),
    );
  }
  return lines.join("\n") + "\n";
}

/** Build the read-only summary returned by the agent_ledger_summary MCP tool. */
export function buildAgentLedgerSummary(input: {
  spendLedger: SpendLedger;
  earnLedger: EarnLedger;
  policy: ParsedPolicy;
  mode: "treasury-wallet" | "agent-sub-key";
  activeAgentKey: AgentKeyPublicSummary | null;
  filterAgentKeyId?: string;
}): AgentLedgerSummaryResult {
  let effectiveFilter = input.filterAgentKeyId ?? input.activeAgentKey?.agentKeyId ?? undefined;
  if (input.activeAgentKey !== null) {
    // Agent sub-key mode: a sub-key may only ever see its own totals, never another sub-key's or the global view.
    const own = input.activeAgentKey.agentKeyId;
    if (input.filterAgentKeyId !== undefined && input.filterAgentKeyId !== own) {
      throw new EarnLedgerError(
        `agent_ledger_summary in agent sub-key mode can only report its own agent key "${own}"`,
      );
    }
    effectiveFilter = own;
  }
  const collected = collectUnifiedLedger({
    spendLedger: input.spendLedger,
    earnLedger: input.earnLedger,
    agentKeyId: effectiveFilter,
  });
  const usage24h = input.spendLedger.getUsage24h(
    input.activeAgentKey ? { agentKeyId: input.activeAgentKey.agentKeyId } : undefined,
  );

  return {
    mode: input.mode,
    filterAgentKeyId: effectiveFilter ?? null,
    activeAgentKey: input.activeAgentKey,
    spendTotalSompi: collected.spendTotalSompi.toString(),
    spendTotalKas: sompiToKas(collected.spendTotalSompi),
    earnTotalSompi: collected.earnTotalSompi.toString(),
    earnTotalKas: sompiToKas(collected.earnTotalSompi),
    netSompi: collected.netSompi.toString(),
    netKas: formatSignedSompiToKas(collected.netSompi),
    spendTotalKusdtUnits: collected.spendTotalKusdtUnits.toString(),
    spendTotalKusdt: unitsToKusdt(collected.spendTotalKusdtUnits),
    earnTotalKusdtUnits: collected.earnTotalKusdtUnits.toString(),
    earnTotalKusdt: unitsToKusdt(collected.earnTotalKusdtUnits),
    netKusdtUnits: collected.netKusdtUnits.toString(),
    netKusdt: unitsToKusdt(collected.netKusdtUnits),
    spendCount: collected.spendCount,
    earnCount: collected.earnCount,
    spendHeadroom: computeSpendHeadroom(input.policy, usage24h.usedSompi, usage24h.txCount),
    byAgentKey: collected.byAgentKey,
  };
}

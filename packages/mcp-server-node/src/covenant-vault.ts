/** Non-custodial covenant-backed Streaming Micro-Call Vault signing, storage, and guardrails for kasgate-mcp. */

import { randomBytes } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { schnorr } from "@noble/curves/secp256k1.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, hexToBytes, utf8ToBytes } from "@noble/hashes/utils.js";
import { atomicWriteSecureFile, ensureSecureDir, readSecureFile } from "./storage.js";
import type { NetworkName } from "./types.js";

export const COVENANT_NETWORK: NetworkName = "testnet-10";
export const COVENANT_CAIP_NETWORK = "kaspa:testnet-10";
export const COVENANT_NETWORK_BYTE = 0x02;
export const MIN_OUT_SOMPI = 20_000_000n;
export const MIN_VAULT_CLOSE_SOMPI = 41_000_000n;
export const MAX_MINER_FEE_SOMPI = 2_000_000n;
export const COVENANT_FEE_PER_MILLE = 15n;
export const COVENANT_FEE_DENOMINATOR = 1000n;
export const MAX_SCRIPT_INT = (1n << 63n) - 1n;
export const MAX_FEE_BASE_SOMPI = (MAX_SCRIPT_INT - 999n) / COVENANT_FEE_PER_MILLE;
export const DEFAULT_VAULT_TIMEOUT_DAA = 864_000n;
export const DEFAULT_CLOSE_BUFFER_DAA = 36_000n;
export const ZERO_COVENANT_ID = "0".repeat(64);

export const STREAMING_STATE_TAG = "KasGate-Streaming-State-v1";
export const BATCH_VOUCHER_TAG = "KasGate-Streaming-Vault-v1";
export const COOP_CLOSE_TAG = "KasGate-Streaming-CoopClose-v1";
export const REFUND_TAG = "KasGate-Streaming-Refund-v1";

const HEX64_RE = /^[0-9a-f]{64}$/;
const HEX128_RE = /^[0-9a-f]{128}$/;
const VAULT_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;

const STALE_LOCK_MS = 60_000;
const LOCK_TIMEOUT_MS = 30_000;
const inProcessVaultLocks = new Map<string, Promise<void>>();

export type VaultStatus = "open" | "closed_coop" | "closed_batch" | "refunded";
export type VaultClosePath = "coop_close" | "batch_close" | "refund";

export class CovenantVaultError extends Error {
  readonly code: string;
  constructor(code: string, message: string) {
    super(`${code}: ${message}`);
    this.name = "CovenantVaultError";
    this.code = code;
  }
}

export interface CovenantSettlementFigures {
  settledSompi: string;
  sellerSompi: string;
  treasuryFeeSompi: string;
  buyerChangeSompi: string;
  minerFeeSompi: string;
}

export interface StoredVaultRecord {
  vaultId: string;
  ownerScope: string;
  covenantId: string;
  network: "testnet-10";
  utxoTxid: string;
  utxoVout: number;
  buyerPubkey: string;
  sellerPubkey: string;
  capacitySompi: string;
  expiryDaa: string;
  closeBufferDaa: string;
  maxMinerFeeSompi: string;
  sessionCapSompi: string | null;
  status: VaultStatus;
  sequence: number;
  cumulativeSettledSompi: string;
  lastResponseSha256: string | null;
  lastVoucherSig: string | null;
  lastBatchVoucherSig: string | null;
  createdAt: string;
  updatedAt: string;
}

export interface VaultPublicStatus {
  vaultId: string;
  ownerScope: string;
  covenantId: string;
  network: "kaspa:testnet-10";
  utxoTxid: string;
  utxoVout: number;
  buyerPubkey: string;
  sellerPubkey: string;
  capacitySompi: string;
  cumulativeSettledSompi: string;
  remainingSompi: string;
  sequence: number;
  expiryDaa: string;
  closeBufferDaa: string;
  closeCutoffDaa: string;
  sessionCapSompi: string | null;
  status: VaultStatus;
  lastResponseSha256: string | null;
}

export interface VaultCloseOutput {
  vaultId: string;
  covenantId: string;
  closePath: VaultClosePath;
  status: VaultStatus;
  finalSequence: number;
  buyerSignature: string;
  digestHex: string;
  figures: CovenantSettlementFigures;
}

interface VaultStoreFile {
  version: 1;
  vaults: Record<string, StoredVaultRecord>;
}

function u64le(value: bigint, name: string): Uint8Array {
  if (value < 0n || value > MAX_SCRIPT_INT) {
    throw new CovenantVaultError("out_of_range", `${name} must be between 0 and 2^63-1`);
  }
  const buf = new Uint8Array(8);
  let v = value;
  for (let i = 0; i < 8; i += 1) {
    buf[i] = Number(v & 0xffn);
    v >>= 8n;
  }
  return buf;
}

function concatBytes(...chunks: Uint8Array[]): Uint8Array {
  const total = chunks.reduce((acc, c) => acc + c.length, 0);
  const out = new Uint8Array(total);
  let offset = 0;
  for (const c of chunks) {
    out.set(c, offset);
    offset += c.length;
  }
  return out;
}

/** BIP-340 tagged hash: SHA256(SHA256(tag) || SHA256(tag) || message). */
export function taggedHash(tag: string, message: Uint8Array): Uint8Array {
  const th = sha256(utf8ToBytes(tag));
  return sha256(concatBytes(th, th, message));
}

export function parsePositiveBigIntSompi(value: unknown, name: string): bigint {
  if (typeof value === "bigint") {
    if (value <= 0n) throw new CovenantVaultError("invalid_amount", `${name} must be a positive integer`);
    return value;
  }
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value) || value <= 0) {
      throw new CovenantVaultError("invalid_amount", `${name} must be a positive safe integer`);
    }
    return BigInt(value);
  }
  if (typeof value === "string" && /^[0-9]+$/.test(value.trim())) {
    const parsed = BigInt(value.trim());
    if (parsed <= 0n) throw new CovenantVaultError("invalid_amount", `${name} must be > 0`);
    return parsed;
  }
  throw new CovenantVaultError("invalid_amount", `${name} must be a positive integer sompi amount`);
}

export function parseNonNegativeBigInt(value: unknown, name: string): bigint {
  if (typeof value === "bigint") {
    if (value < 0n) throw new CovenantVaultError("invalid_amount", `${name} must be >= 0`);
    return value;
  }
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value) || value < 0) {
      throw new CovenantVaultError("invalid_amount", `${name} must be a non-negative safe integer`);
    }
    return BigInt(value);
  }
  if (typeof value === "string" && /^[0-9]+$/.test(value.trim())) {
    return BigInt(value.trim());
  }
  throw new CovenantVaultError("invalid_amount", `${name} must be a non-negative integer`);
}

function requireHex64(value: string, name: string, forbidZero = false): Uint8Array {
  if (typeof value !== "string" || !HEX64_RE.test(value)) {
    throw new CovenantVaultError("bad_hex", `${name} must be 64 lowercase hex characters`);
  }
  if (forbidZero && value === ZERO_COVENANT_ID) {
    throw new CovenantVaultError("zero_covenant_id", `${name} must not be all-zero`);
  }
  return hexToBytes(value);
}

function requireCovenantNetwork(network: NetworkName): Uint8Array {
  if (network !== COVENANT_NETWORK) {
    throw new CovenantVaultError("wrong_network", "Covenant vaults are only enabled on testnet-10");
  }
  return Uint8Array.of(COVENANT_NETWORK_BYTE);
}

export function streamingStateDigest(params: {
  covenantId: string;
  sequence: number;
  cumulativeSettledSompi: bigint;
  responseSha256: string;
  network?: NetworkName;
}): Uint8Array {
  const net = requireCovenantNetwork(params.network ?? COVENANT_NETWORK);
  const cov = requireHex64(params.covenantId, "covenantId", true);
  if (!Number.isSafeInteger(params.sequence) || params.sequence < 1) {
    throw new CovenantVaultError("out_of_range", "sequence must be >= 1");
  }
  const settled = parsePositiveBigIntSompi(params.cumulativeSettledSompi, "cumulativeSettledSompi");
  if (settled > MAX_FEE_BASE_SOMPI) {
    throw new CovenantVaultError("out_of_range", "cumulativeSettledSompi exceeds MAX_FEE_BASE_SOMPI");
  }
  const resp = requireHex64(params.responseSha256, "responseSha256");
  return taggedHash(
    STREAMING_STATE_TAG,
    concatBytes(net, cov, u64le(BigInt(params.sequence), "sequence"), u64le(settled, "cumulativeSettledSompi"), resp),
  );
}

export function batchVoucherDigest(params: {
  covenantId: string;
  sequence: number;
  batchCalls: number;
  settledSompi: bigint;
  network?: NetworkName;
}): Uint8Array {
  const net = requireCovenantNetwork(params.network ?? COVENANT_NETWORK);
  const cov = requireHex64(params.covenantId, "covenantId", true);
  if (!Number.isSafeInteger(params.sequence) || params.sequence < 1) {
    throw new CovenantVaultError("out_of_range", "sequence must be >= 1");
  }
  if (!Number.isSafeInteger(params.batchCalls) || params.batchCalls < 1) {
    throw new CovenantVaultError("out_of_range", "batchCalls must be >= 1");
  }
  const settled = parsePositiveBigIntSompi(params.settledSompi, "settledSompi");
  return taggedHash(
    BATCH_VOUCHER_TAG,
    concatBytes(
      net,
      cov,
      u64le(BigInt(params.sequence), "sequence"),
      u64le(BigInt(params.batchCalls), "batchCalls"),
      u64le(settled, "settledSompi"),
    ),
  );
}

export function coopCloseDigest(params: {
  covenantId: string;
  finalSequence: number;
  settledSompi: bigint;
  network?: NetworkName;
}): Uint8Array {
  const net = requireCovenantNetwork(params.network ?? COVENANT_NETWORK);
  const cov = requireHex64(params.covenantId, "covenantId", true);
  if (!Number.isSafeInteger(params.finalSequence) || params.finalSequence < 0) {
    throw new CovenantVaultError("out_of_range", "finalSequence must be >= 0");
  }
  const settled = parsePositiveBigIntSompi(params.settledSompi, "settledSompi");
  if (settled < MIN_VAULT_CLOSE_SOMPI) {
    throw new CovenantVaultError("below_min_vault_close", "settledSompi must be at least 0.41 KAS (41000000 sompi)");
  }
  return taggedHash(
    COOP_CLOSE_TAG,
    concatBytes(net, cov, u64le(BigInt(params.finalSequence), "finalSequence"), u64le(settled, "settledSompi")),
  );
}

export function refundDigest(params: {
  covenantId: string;
  refundSompi: bigint;
  network?: NetworkName;
}): Uint8Array {
  const net = requireCovenantNetwork(params.network ?? COVENANT_NETWORK);
  const cov = requireHex64(params.covenantId, "covenantId", true);
  const amount = parsePositiveBigIntSompi(params.refundSompi, "refundSompi");
  if (amount < MIN_OUT_SOMPI) {
    throw new CovenantVaultError("below_min_out", "refundSompi must be >= MIN_OUT");
  }
  return taggedHash(REFUND_TAG, concatBytes(net, cov, u64le(amount, "refundSompi")));
}

export function signDigestBip340(digest: Uint8Array, privateKeyHex: string): string {
  if (digest.length !== 32) {
    throw new CovenantVaultError("bad_length", "digest must be 32 bytes");
  }
  const sig = schnorr.sign(digest, hexToBytes(privateKeyHex), new Uint8Array(32));
  return bytesToHex(sig);
}

export function verifyDigestBip340(digest: Uint8Array, publicKeyHex: string, signatureHex: string): boolean {
  if (digest.length !== 32 || !HEX64_RE.test(publicKeyHex) || !HEX128_RE.test(signatureHex)) {
    return false;
  }
  try {
    return schnorr.verify(hexToBytes(signatureHex), digest, hexToBytes(publicKeyHex));
  } catch {
    return false;
  }
}

export function computeCovenantFee(amountSompi: bigint): bigint {
  const amt = parsePositiveBigIntSompi(amountSompi, "amountSompi");
  if (amt > MAX_FEE_BASE_SOMPI) {
    throw new CovenantVaultError("out_of_range", "amountSompi exceeds MAX_FEE_BASE_SOMPI");
  }
  const pct = (amt * COVENANT_FEE_PER_MILLE + COVENANT_FEE_DENOMINATOR - 1n) / COVENANT_FEE_DENOMINATOR;
  return pct > MIN_OUT_SOMPI ? pct : MIN_OUT_SOMPI;
}

export function computeCovenantSettlementFigures(
  capacitySompi: bigint,
  settledSompi: bigint,
  maxMinerFeeSompi: bigint = MAX_MINER_FEE_SOMPI,
): CovenantSettlementFigures {
  if (settledSompi < MIN_VAULT_CLOSE_SOMPI) {
    throw new CovenantVaultError(
      "below_min_vault_close",
      `settledSompi (${settledSompi}) is below the 0.41 KAS (${MIN_VAULT_CLOSE_SOMPI} sompi) minimum vault close`,
    );
  }
  if (settledSompi > capacitySompi) {
    throw new CovenantVaultError("over_capacity", "settledSompi exceeds vault capacity");
  }
  const fee = computeCovenantFee(settledSompi);
  const sellerOut = settledSompi - fee;
  if (sellerOut < MIN_OUT_SOMPI) {
    throw new CovenantVaultError("below_min_out", "seller payout is below 0.2 KAS MIN_OUT");
  }
  const remainder = capacitySompi - settledSompi;
  let buyerChange = 0n;
  let minerFee = remainder;
  if (remainder - maxMinerFeeSompi >= MIN_OUT_SOMPI) {
    buyerChange = remainder - maxMinerFeeSompi;
    minerFee = maxMinerFeeSompi;
  }
  return {
    settledSompi: settledSompi.toString(),
    sellerSompi: sellerOut.toString(),
    treasuryFeeSompi: fee.toString(),
    buyerChangeSompi: buyerChange.toString(),
    minerFeeSompi: minerFee.toString(),
  };
}

function toPublicStatus(record: StoredVaultRecord): VaultPublicStatus {
  const cap = BigInt(record.capacitySompi);
  const settled = BigInt(record.cumulativeSettledSompi);
  const remaining = cap > settled ? cap - settled : 0n;
  const expiry = BigInt(record.expiryDaa);
  const buffer = BigInt(record.closeBufferDaa);
  return {
    vaultId: record.vaultId,
    ownerScope: record.ownerScope,
    covenantId: record.covenantId,
    network: COVENANT_CAIP_NETWORK,
    utxoTxid: record.utxoTxid,
    utxoVout: record.utxoVout,
    buyerPubkey: record.buyerPubkey,
    sellerPubkey: record.sellerPubkey,
    capacitySompi: record.capacitySompi,
    cumulativeSettledSompi: record.cumulativeSettledSompi,
    remainingSompi: remaining.toString(),
    sequence: record.sequence,
    expiryDaa: record.expiryDaa,
    closeBufferDaa: record.closeBufferDaa,
    closeCutoffDaa: (expiry - buffer).toString(),
    sessionCapSompi: record.sessionCapSompi,
    status: record.status,
    lastResponseSha256: record.lastResponseSha256,
  };
}

async function sleep(ms: number): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, ms));
}

export class CovenantVaultStore {
  readonly filePath: string;
  readonly #lockPath: string;

  constructor(filePath: string) {
    this.filePath = path.resolve(filePath);
    this.#lockPath = `${this.filePath}.lock`;
  }

  private async withLock<T>(fn: () => Promise<T> | T): Promise<T> {
    const key = this.filePath;
    const prev = inProcessVaultLocks.get(key) ?? Promise.resolve();
    let releaseInProc!: () => void;
    const next = new Promise<void>((resolve) => {
      releaseInProc = resolve;
    });
    inProcessVaultLocks.set(key, next);
    await prev;

    const dir = path.dirname(this.filePath);
    ensureSecureDir(dir);
    const deadline = Date.now() + LOCK_TIMEOUT_MS;
    let lockFd: number | undefined;
    const lockFlags =
      fs.constants.O_WRONLY |
      fs.constants.O_CREAT |
      fs.constants.O_EXCL |
      (typeof fs.constants.O_NOFOLLOW === "number" ? fs.constants.O_NOFOLLOW : 0);

    try {
      this.assertNotSymlink(this.filePath, "vault store");
      this.assertNotSymlink(this.#lockPath, "vault lock");
      while (lockFd === undefined) {
        try {
          lockFd = fs.openSync(this.#lockPath, lockFlags, 0o600);
          fs.writeFileSync(lockFd, `${process.pid}:${Date.now()}:${randomBytes(4).toString("hex")}`);
          fs.closeSync(lockFd);
        } catch (err) {
          const code = (err as NodeJS.ErrnoException).code;
          if (code !== "EEXIST") throw err;
          try {
            const st = fs.lstatSync(this.#lockPath);
            if (Date.now() - st.mtimeMs > STALE_LOCK_MS) {
              fs.unlinkSync(this.#lockPath);
              continue;
            }
          } catch {
            // Lock vanished between checks
          }
          if (Date.now() >= deadline) {
            throw new CovenantVaultError("lock_timeout", "Timed out waiting for covenant vault lock");
          }
          await sleep(10);
        }
      }
      return await fn();
    } finally {
      try {
        fs.unlinkSync(this.#lockPath);
      } catch {
        // Ignore cleanup failure
      }
      releaseInProc();
      if (inProcessVaultLocks.get(key) === next) {
        inProcessVaultLocks.delete(key);
      }
    }
  }

  /** Reject a symbolic link (including a dangling one) at filePath using lstat, which never follows links. */
  private assertNotSymlink(filePath: string, label: string): void {
    let st: fs.Stats;
    try {
      st = fs.lstatSync(filePath);
    } catch (err) {
      if ((err as NodeJS.ErrnoException | undefined)?.code === "ENOENT") return;
      throw err;
    }
    if (st.isSymbolicLink()) {
      throw new CovenantVaultError("symlink_rejected", `Refusing to use symlinked ${label}: ${filePath}`);
    }
  }

  private loadUnlocked(): VaultStoreFile {
    this.assertNotSymlink(this.filePath, "vault store");
    let raw: string;
    try {
      raw = readSecureFile(this.filePath);
    } catch (err) {
      if ((err as NodeJS.ErrnoException | undefined)?.code === "ENOENT") {
        return { version: 1, vaults: {} };
      }
      throw err;
    }
    const parsed = JSON.parse(raw) as Partial<VaultStoreFile>;
    if (parsed.version !== 1 || typeof parsed.vaults !== "object" || parsed.vaults === null) {
      throw new CovenantVaultError("corrupt_vault_store", "Covenant vault store file is invalid");
    }
    return { version: 1, vaults: parsed.vaults };
  }

  private saveUnlocked(data: VaultStoreFile): void {
    atomicWriteSecureFile(this.filePath, JSON.stringify(data, null, 2) + "\n");
  }

  async openVault(params: {
    vaultId: string;
    ownerScope: string;
    covenantId: string;
    network: NetworkName;
    utxoTxid: string;
    utxoVout: number;
    buyerPubkey: string;
    sellerPubkey: string;
    capacitySompi: bigint;
    expiryDaa: bigint;
    closeBufferDaa?: bigint;
    maxMinerFeeSompi?: bigint;
    sessionCapSompi?: bigint | null;
    maxDailyCapSompi: bigint;
    existingDailySpendSompi?: bigint | (() => bigint);
  }): Promise<VaultPublicStatus> {
    requireCovenantNetwork(params.network);
    if (!VAULT_ID_RE.test(params.vaultId)) {
      throw new CovenantVaultError("invalid_vault_id", "vaultId must be 1..128 alphanumeric/._- characters");
    }
    requireHex64(params.covenantId, "covenantId", true);
    requireHex64(params.utxoTxid, "utxoTxid");
    requireHex64(params.buyerPubkey, "buyerPubkey");
    requireHex64(params.sellerPubkey, "sellerPubkey");
    if (params.buyerPubkey === params.sellerPubkey) {
      throw new CovenantVaultError("same_party", "buyerPubkey and sellerPubkey must differ");
    }
    if (!Number.isSafeInteger(params.utxoVout) || params.utxoVout < 0) {
      throw new CovenantVaultError("invalid_utxo_vout", "utxoVout must be a non-negative integer");
    }
    const capacity = parsePositiveBigIntSompi(params.capacitySompi, "capacitySompi");
    if (capacity < MIN_VAULT_CLOSE_SOMPI) {
      throw new CovenantVaultError(
        "below_min_vault_close",
        `Vault capacity (${capacity}) must be at least 0.41 KAS (${MIN_VAULT_CLOSE_SOMPI} sompi)`,
      );
    }
    if (capacity > params.maxDailyCapSompi) {
      throw new CovenantVaultError(
        "over_daily_cap",
        `Vault capacity (${capacity}) exceeds active wallet daily cap (${params.maxDailyCapSompi} sompi)`,
      );
    }
    const expiryDaa = parsePositiveBigIntSompi(params.expiryDaa, "expiryDaa");
    const closeBufferDaa = parseNonNegativeBigInt(params.closeBufferDaa ?? DEFAULT_CLOSE_BUFFER_DAA, "closeBufferDaa");
    if (expiryDaa <= closeBufferDaa) {
      throw new CovenantVaultError("invalid_expiry", "expiryDaa must be greater than closeBufferDaa");
    }
    const maxMinerFee = parseNonNegativeBigInt(params.maxMinerFeeSompi ?? MAX_MINER_FEE_SOMPI, "maxMinerFeeSompi");
    if (maxMinerFee >= capacity) {
      throw new CovenantVaultError("invalid_miner_fee", "maxMinerFeeSompi must be less than capacitySompi");
    }
    const sessionCap =
      params.sessionCapSompi !== undefined && params.sessionCapSompi !== null
        ? parsePositiveBigIntSompi(params.sessionCapSompi, "sessionCapSompi")
        : null;

    return this.withLock(() => {
      const store = this.loadUnlocked();
      if (store.vaults[params.vaultId]) {
        throw new CovenantVaultError("vault_exists", `Vault "${params.vaultId}" already exists`);
      }
      // Uniqueness across every stored vault (open or finalized): no second vaultId may alias the same
      // covenantId or the same funding outpoint (utxoTxid, utxoVout), which would restart sequence at 0.
      const normCov = params.covenantId.toLowerCase();
      const normTxid = params.utxoTxid.toLowerCase();
      let openRemainingForScope = 0n;
      for (const existing of Object.values(store.vaults)) {
        if (existing.covenantId.toLowerCase() === normCov) {
          throw new CovenantVaultError(
            "duplicate_covenant_id",
            `covenantId is already registered to vault "${existing.vaultId}"`,
          );
        }
        if (existing.utxoTxid.toLowerCase() === normTxid && existing.utxoVout === params.utxoVout) {
          throw new CovenantVaultError(
            "duplicate_vault_utxo",
            `Vault UTXO outpoint is already registered to vault "${existing.vaultId}"`,
          );
        }
        if (existing.status === "open" && existing.ownerScope === params.ownerScope) {
          const cap = BigInt(existing.capacitySompi);
          const settled = BigInt(existing.cumulativeSettledSompi);
          openRemainingForScope += cap > settled ? cap - settled : 0n;
        }
      }
      // Daily cap: existing rolling 24h ledger spend + remaining capacity of this scope's open vaults +
      // the new vault capacity must stay within the active daily cap.
      const spendSource = params.existingDailySpendSompi;
      const existingSpend = typeof spendSource === "function" ? spendSource() : (spendSource ?? 0n);
      if (typeof existingSpend !== "bigint" || existingSpend < 0n) {
        throw new CovenantVaultError("invalid_amount", "existingDailySpendSompi must be a non-negative bigint");
      }
      const projected = existingSpend + openRemainingForScope + capacity;
      if (projected > params.maxDailyCapSompi) {
        throw new CovenantVaultError(
          "over_daily_cap",
          `24h spend (${existingSpend}) + open vaults remaining (${openRemainingForScope}) + new capacity (${capacity}) = ${projected} sompi exceeds daily cap (${params.maxDailyCapSompi} sompi)`,
        );
      }
      const now = new Date().toISOString();
      const record: StoredVaultRecord = {
        vaultId: params.vaultId,
        ownerScope: params.ownerScope,
        covenantId: params.covenantId,
        network: "testnet-10",
        utxoTxid: params.utxoTxid,
        utxoVout: params.utxoVout,
        buyerPubkey: params.buyerPubkey,
        sellerPubkey: params.sellerPubkey,
        capacitySompi: capacity.toString(),
        expiryDaa: expiryDaa.toString(),
        closeBufferDaa: closeBufferDaa.toString(),
        maxMinerFeeSompi: maxMinerFee.toString(),
        sessionCapSompi: sessionCap !== null ? sessionCap.toString() : null,
        status: "open",
        sequence: 0,
        cumulativeSettledSompi: "0",
        lastResponseSha256: null,
        lastVoucherSig: null,
        lastBatchVoucherSig: null,
        createdAt: now,
        updatedAt: now,
      };
      store.vaults[params.vaultId] = record;
      this.saveUnlocked(store);
      return toPublicStatus(record);
    });
  }

  async checkVault(vaultId: string, ownerScope: string): Promise<VaultPublicStatus> {
    return this.withLock(() => {
      const store = this.loadUnlocked();
      const record = store.vaults[vaultId];
      if (!record) {
        throw new CovenantVaultError("vault_not_found", `Unknown vault "${vaultId}"`);
      }
      if (record.ownerScope !== ownerScope) {
        throw new CovenantVaultError("vault_scope_denied", "Active key is not authorized to access this vault");
      }
      return toPublicStatus(record);
    });
  }

  async signNextStreamingVoucher(params: {
    vaultId: string;
    ownerScope: string;
    signDigest: (digest32: Uint8Array) => string;
    priceSompi: bigint;
    responseSha256: string;
    currentDaa: bigint;
    maxPerPaymentSompi: bigint;
  }): Promise<{
    vaultId: string;
    covenantId: string;
    sequence: number;
    cumulativeSettledSompi: string;
    responseSha256: string;
    buyerSig: string;
    batchVoucherSig: string;
  }> {
    const price = parsePositiveBigIntSompi(params.priceSompi, "priceSompi");
    requireHex64(params.responseSha256, "responseSha256");
    const currentDaa = parseNonNegativeBigInt(params.currentDaa, "currentDaa");

    return this.withLock(() => {
      const store = this.loadUnlocked();
      const record = store.vaults[params.vaultId];
      if (!record) {
        throw new CovenantVaultError("vault_not_found", `Unknown vault "${params.vaultId}"`);
      }
      if (record.ownerScope !== params.ownerScope) {
        throw new CovenantVaultError("vault_scope_denied", "Active key is not authorized to sign for this vault");
      }
      if (record.status !== "open") {
        throw new CovenantVaultError("vault_not_open", `Vault "${params.vaultId}" is ${record.status}`);
      }
      if (price > params.maxPerPaymentSompi) {
        throw new CovenantVaultError("over_per_call_cap", "Call price exceeds per-payment policy cap");
      }
      const cap = BigInt(record.capacitySompi);
      const prevSettled = BigInt(record.cumulativeSettledSompi);
      const nextSettled = prevSettled + price;
      if (nextSettled > cap) {
        throw new CovenantVaultError("insufficient_allowance", "Call price exceeds vault remaining allowance");
      }
      if (record.sessionCapSompi !== null && nextSettled > BigInt(record.sessionCapSompi)) {
        throw new CovenantVaultError("over_session_cap", "Cumulative vault spend exceeds session cap");
      }
      const cutoff = BigInt(record.expiryDaa) - BigInt(record.closeBufferDaa);
      if (currentDaa >= cutoff) {
        throw new CovenantVaultError("past_close_cutoff", "Current DAA reached vault close cut-off");
      }

      const nextSeq = record.sequence + 1;
      const stateDig = streamingStateDigest({
        covenantId: record.covenantId,
        sequence: nextSeq,
        cumulativeSettledSompi: nextSettled,
        responseSha256: params.responseSha256,
        network: record.network,
      });
      const batchDig = batchVoucherDigest({
        covenantId: record.covenantId,
        sequence: nextSeq,
        batchCalls: nextSeq,
        settledSompi: nextSettled,
        network: record.network,
      });
      const buyerSig = params.signDigest(stateDig);
      const batchVoucherSig = params.signDigest(batchDig);

      record.sequence = nextSeq;
      record.cumulativeSettledSompi = nextSettled.toString();
      record.lastResponseSha256 = params.responseSha256;
      record.lastVoucherSig = buyerSig;
      record.lastBatchVoucherSig = batchVoucherSig;
      record.updatedAt = new Date().toISOString();
      this.saveUnlocked(store);

      return {
        vaultId: record.vaultId,
        covenantId: record.covenantId,
        sequence: nextSeq,
        cumulativeSettledSompi: nextSettled.toString(),
        responseSha256: params.responseSha256,
        buyerSig,
        batchVoucherSig,
      };
    });
  }

  async closeVault(params: {
    vaultId: string;
    ownerScope: string;
    signDigest: (digest32: Uint8Array) => string;
    closePath: VaultClosePath;
    settledSompi?: bigint;
    currentDaa?: bigint;
  }): Promise<VaultCloseOutput> {
    return this.withLock(() => {
      const store = this.loadUnlocked();
      const record = store.vaults[params.vaultId];
      if (!record) {
        throw new CovenantVaultError("vault_not_found", `Unknown vault "${params.vaultId}"`);
      }
      if (record.ownerScope !== params.ownerScope) {
        throw new CovenantVaultError("vault_scope_denied", "Active key is not authorized to close this vault");
      }
      if (record.status !== "open") {
        throw new CovenantVaultError("vault_not_open", `Vault "${params.vaultId}" is already ${record.status}`);
      }

      const cap = BigInt(record.capacitySompi);
      const minerFeeAllow = BigInt(record.maxMinerFeeSompi);
      const expiry = BigInt(record.expiryDaa);
      const buffer = BigInt(record.closeBufferDaa);

      if (params.closePath === "refund") {
        if (params.currentDaa === undefined) {
          throw new CovenantVaultError("missing_current_daa", "currentDaa is required for timeout refund");
        }
        const daa = parseNonNegativeBigInt(params.currentDaa, "currentDaa");
        if (daa < expiry) {
          throw new CovenantVaultError("vault_not_expired", "Vault cannot be refunded before expiryDaa");
        }
        const refundSompi = cap - minerFeeAllow;
        const digest = refundDigest({ covenantId: record.covenantId, refundSompi, network: record.network });
        const sig = params.signDigest(digest);
        record.status = "refunded";
        record.updatedAt = new Date().toISOString();
        this.saveUnlocked(store);
        return {
          vaultId: record.vaultId,
          covenantId: record.covenantId,
          closePath: "refund",
          status: "refunded",
          finalSequence: record.sequence,
          buyerSignature: sig,
          digestHex: bytesToHex(digest),
          figures: {
            settledSompi: "0",
            sellerSompi: "0",
            treasuryFeeSompi: "0",
            buyerChangeSompi: refundSompi.toString(),
            minerFeeSompi: minerFeeAllow.toString(),
          },
        };
      }

      const settled =
        params.settledSompi !== undefined
          ? parsePositiveBigIntSompi(params.settledSompi, "settledSompi")
          : BigInt(record.cumulativeSettledSompi);
      if (settled < BigInt(record.cumulativeSettledSompi)) {
        throw new CovenantVaultError("settled_decreased", "settledSompi cannot be below cumulativeSettledSompi");
      }
      const figures = computeCovenantSettlementFigures(cap, settled, minerFeeAllow);

      if (params.closePath === "batch_close") {
        if (params.currentDaa === undefined) {
          throw new CovenantVaultError("missing_current_daa", "currentDaa is required for batch_close");
        }
        const daa = parseNonNegativeBigInt(params.currentDaa, "currentDaa");
        if (daa >= expiry - buffer) {
          throw new CovenantVaultError("past_close_cutoff", "batch_close rejected past close cut-off");
        }
        const seq = Math.max(1, record.sequence);
        const digest = batchVoucherDigest({
          covenantId: record.covenantId,
          sequence: seq,
          batchCalls: seq,
          settledSompi: settled,
          network: record.network,
        });
        const sig = params.signDigest(digest);
        record.status = "closed_batch";
        record.sequence = seq;
        record.cumulativeSettledSompi = settled.toString();
        record.updatedAt = new Date().toISOString();
        this.saveUnlocked(store);
        return {
          vaultId: record.vaultId,
          covenantId: record.covenantId,
          closePath: "batch_close",
          status: "closed_batch",
          finalSequence: seq,
          buyerSignature: sig,
          digestHex: bytesToHex(digest),
          figures,
        };
      }

      // coop_close
      const digest = coopCloseDigest({
        covenantId: record.covenantId,
        finalSequence: record.sequence,
        settledSompi: settled,
        network: record.network,
      });
      const sig = params.signDigest(digest);
      record.status = "closed_coop";
      record.cumulativeSettledSompi = settled.toString();
      record.updatedAt = new Date().toISOString();
      this.saveUnlocked(store);
      return {
        vaultId: record.vaultId,
        covenantId: record.covenantId,
        closePath: "coop_close",
        status: "closed_coop",
        finalSequence: record.sequence,
        buyerSignature: sig,
        digestHex: bytesToHex(digest),
        figures,
      };
    });
  }
}

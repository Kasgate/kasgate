/** Strict 0600 wallet and locked atomic 24h spend-ledger persistence. */

import { randomBytes, randomUUID } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { generatePrivateKeyHex, KaspaAgentKey } from "./crypto.js";
import { compilePolicy, defaultPolicy } from "./policy.js";
import { parseSompiString } from "./sompi.js";
import {
  ROLLING_WINDOW_MS,
  type NetworkName,
  type CaipNetwork,
  type LedgerAsset,
  type PaymentRail,
  type SpendLedgerEntry,
  type SpendLedgerFile,
  type WalletFile,
  type WalletPolicy,
} from "./types.js";
import { validateGatewayUrl, validateNetworkName } from "./validation.js";

const DEFAULT_STALE_LOCK_MS = 60_000;
const LOCK_RETRY_MIN_MS = 10;
const LOCK_RETRY_MAX_MS = 100;
const DEFAULT_LOCK_ACQUIRE_TIMEOUT_MS = 30_000;

/** In-process async mutexes keyed by canonical file path. */
const inProcessLocks = new Map<string, Promise<void>>();

export class StorageSecurityError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "StorageSecurityError";
  }
}

export class SpendLedgerError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "SpendLedgerError";
  }
}

export function expandHome(filePath: string): string {
  if (filePath === "~") return os.homedir();
  if (filePath.startsWith("~/") || filePath.startsWith("~\\")) {
    return path.join(os.homedir(), filePath.slice(2));
  }
  return path.resolve(filePath);
}

export function defaultWalletPath(env: NodeJS.ProcessEnv = process.env): string {
  const configured = env.KASGATE_WALLET_PATH?.trim();
  if (configured) {
    return expandHome(configured);
  }
  return path.join(os.homedir(), ".kasgate", "wallet.json");
}

export function defaultLedgerPath(walletPath: string, env: NodeJS.ProcessEnv = process.env): string {
  const configured = env.KASGATE_LEDGER_PATH?.trim();
  if (configured) {
    return expandHome(configured);
  }
  return path.join(path.dirname(walletPath), "spend-ledger.json");
}

/** Ensure parent directory exists with owner-only 0700 permissions on POSIX. */
export function ensureSecureDir(dirPath: string): void {
  // lstat first: a symlinked ~/.kasgate (or other secret directory) is refused instead of followed.
  let existing: fs.Stats | null = null;
  try {
    existing = fs.lstatSync(dirPath);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException | undefined)?.code;
    if (code !== "ENOENT" && code !== "ENOTDIR") throw err;
  }
  if (existing !== null && existing.isSymbolicLink()) {
    throw new StorageSecurityError(`Refusing to use symlinked directory ${dirPath}`);
  }
  fs.mkdirSync(dirPath, { recursive: true, mode: 0o700 });
  if (process.platform !== "win32") {
    try {
      fs.chmodSync(dirPath, 0o700);
    } catch {
      // Best-effort tightening if directory already exists with different owner
    }
  }
}

/** Atomically write a secret or ledger file with strict 0600 permissions, cleaning up temp file on error. */
export function atomicWriteSecureFile(filePath: string, content: string): void {
  const dir = path.dirname(filePath);
  ensureSecureDir(dir);
  const tmpName = `.${path.basename(filePath)}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`;
  const tmpPath = path.join(dir, tmpName);
  let fd: number | undefined;
  try {
    fd = fs.openSync(tmpPath, fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL, 0o600);
    fs.writeFileSync(fd, content, { encoding: "utf8" });
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = undefined;
    if (process.platform !== "win32") {
      fs.chmodSync(tmpPath, 0o600);
    }
    fs.renameSync(tmpPath, filePath);
  } catch (err) {
    if (fd !== undefined) {
      try {
        fs.closeSync(fd);
      } catch {
        // Ignore close error during cleanup
      }
    }
    try {
      fs.unlinkSync(tmpPath);
    } catch {
      // Ignore unlink error if tmpPath was already moved or never created
    }
    throw err;
  }
}

/**
 * Create a new sensitive file exclusively with O_CREAT | O_EXCL and mode 0600.
 * Returns true if the file was created, or false if it already existed (never overwrites).
 */
export function atomicCreateExclusiveSecureFile(filePath: string, content: string): boolean {
  const dir = path.dirname(filePath);
  ensureSecureDir(dir);
  let fd: number | undefined;
  try {
    fd = fs.openSync(
      filePath,
      fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_EXCL,
      0o600,
    );
    fs.writeFileSync(fd, content, { encoding: "utf8" });
    fs.fsyncSync(fd);
    fs.closeSync(fd);
    fd = undefined;
    if (process.platform !== "win32") {
      fs.chmodSync(filePath, 0o600);
    }
    return true;
  } catch (err) {
    if (fd !== undefined) {
      try {
        fs.closeSync(fd);
      } catch {
        // Ignore close error
      }
    }
    const code = (err as NodeJS.ErrnoException | undefined)?.code;
    if (code === "EEXIST") {
      return false;
    }
    throw err;
  }
}

/**
 * Open and read a sensitive file with O_NOFOLLOW while asserting on the opened descriptor that it is
 * a regular file with no group/other permission bits (0600 or stricter) on POSIX systems.
 */
export function readSecureFile(filePath: string): string {
  const flags =
    fs.constants.O_RDONLY |
    (typeof fs.constants.O_NONBLOCK === "number" ? fs.constants.O_NONBLOCK : 0) |
    (typeof fs.constants.O_NOFOLLOW === "number" ? fs.constants.O_NOFOLLOW : 0);

  let fd: number;
  try {
    fd = fs.openSync(filePath, flags);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException | undefined)?.code;
    if (code === "ELOOP") {
      throw new StorageSecurityError(`Refusing to load symlinked file: ${filePath}`);
    }
    throw err;
  }

  try {
    const stat = fs.fstatSync(fd);
    if (!stat.isFile()) {
      throw new StorageSecurityError(`Refusing to load non-regular file: ${filePath}`);
    }
    if (process.platform !== "win32") {
      const modeBits = stat.mode & 0o777;
      if ((modeBits & 0o077) !== 0) {
        const octal = modeBits.toString(8).padStart(4, "0");
        throw new StorageSecurityError(
          `Refusing to load insecure file ${filePath} (mode ${octal}): run chmod 600 "${filePath}"`,
        );
      }
    }
    return fs.readFileSync(fd, { encoding: "utf8" });
  } finally {
    fs.closeSync(fd);
  }
}

/** Return true if a POSIX process with the given PID is currently alive. */
export function isProcessAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    const code = (err as NodeJS.ErrnoException | undefined)?.code;
    return code === "EPERM";
  }
}

export interface FileLockOptions {
  staleLockMs?: number;
  timeoutMs?: number;
  isPidAlive?: (pid: number) => boolean;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * Execute an async critical section serialized by both an in-process mutex and a cross-process
 * lockfile (<targetPath>.lock, O_CREAT | O_EXCL, mode 0600) with PID-liveness stale-lock eviction:
 * - A lock held by a live PID is NEVER evicted (even if older than staleLockMs).
 * - A lock whose recorded PID is dead IS evicted.
 * - A corrupt/unparseable lockfile is evicted only after staleLockMs.
 */
export async function withFileLock<T>(
  targetPath: string,
  fn: () => Promise<T>,
  opts: FileLockOptions = {},
): Promise<T> {
  const key = path.resolve(targetPath);
  const prev = inProcessLocks.get(key) ?? Promise.resolve();
  let releaseInProcess!: () => void;
  const next = new Promise<void>((resolve) => {
    releaseInProcess = resolve;
  });
  const chained = prev.then(() => next);
  inProcessLocks.set(key, chained);

  await prev;
  const lockPath = `${key}.lock`;
  const staleLockMs = opts.staleLockMs ?? DEFAULT_STALE_LOCK_MS;
  const timeoutMs = opts.timeoutMs ?? DEFAULT_LOCK_ACQUIRE_TIMEOUT_MS;
  const checkPidAlive = opts.isPidAlive ?? isProcessAlive;

  let acquired = false;
  try {
    ensureSecureDir(path.dirname(lockPath));
    const deadline = Date.now() + timeoutMs;
    let attempt = 0;

    while (true) {
      try {
        const fd = fs.openSync(
          lockPath,
          fs.constants.O_CREAT | fs.constants.O_EXCL | fs.constants.O_RDWR,
          0o600,
        );
        try {
          fs.writeFileSync(fd, JSON.stringify({ pid: process.pid, createdAtMs: Date.now() }), "utf8");
        } finally {
          fs.closeSync(fd);
        }
        acquired = true;
        break;
      } catch (err) {
        const code = (err as NodeJS.ErrnoException | undefined)?.code;
        if (code !== "EEXIST") {
          throw err;
        }

        // Inspect existing lockfile with PID liveness check before deciding whether to evict
        let shouldEvict = false;
        try {
          const stat = fs.lstatSync(lockPath);
          let lockPid: number | null = null;
          try {
            const raw = fs.readFileSync(lockPath, "utf8");
            const parsed = JSON.parse(raw) as { pid?: unknown };
            if (typeof parsed.pid === "number" && Number.isInteger(parsed.pid) && parsed.pid > 0) {
              lockPid = parsed.pid;
            }
          } catch {
            // Unparseable or mid-write lockfile; fall back to mtime age check
          }

          if (lockPid !== null) {
            if (!checkPidAlive(lockPid)) {
              shouldEvict = true;
            }
            // If lockPid IS alive, never evict it even if older than staleLockMs
          } else if (Date.now() - stat.mtimeMs > staleLockMs) {
            shouldEvict = true;
          }
        } catch {
          // Lockfile vanished between openSync and lstatSync; retry immediately
          continue;
        }

        if (shouldEvict) {
          try {
            fs.unlinkSync(lockPath);
            continue;
          } catch {
            // Another process may have already unlinked it
          }
        }

        if (Date.now() >= deadline) {
          throw new SpendLedgerError(`Timed out waiting for file lock: ${lockPath}`);
        }
        attempt += 1;
        const delay = Math.min(LOCK_RETRY_MAX_MS, LOCK_RETRY_MIN_MS * attempt);
        await sleep(delay);
      }
    }

    return await fn();
  } finally {
    if (acquired) {
      try {
        fs.unlinkSync(lockPath);
      } catch {
        // Ignore if lockfile was already removed
      }
    }
    releaseInProcess();
    if (inProcessLocks.get(key) === chained) {
      inProcessLocks.delete(key);
    }
  }
}

/**
 * Read a secure file, returning null ONLY when the path does not exist (ENOENT). Symlinks (ELOOP via
 * O_NOFOLLOW), insecure permissions, and non regular files still throw, so dangling symlinks fail closed
 * instead of being mistaken for a missing file by an existsSync() pre-check.
 */
export function readSecureFileIfExists(filePath: string): string | null {
  assertDirectoryNotSymlink(path.dirname(filePath));
  try {
    return readSecureFile(filePath);
  } catch (err) {
    if ((err as NodeJS.ErrnoException | undefined)?.code === "ENOENT") return null;
    throw err;
  }
}

/**
 * Return true when any directory entry exists at filePath, including a dangling symlink (lstat, never
 * follows links), so a dangling symlink is never treated as an absent file.
 */
export function pathEntryExists(filePath: string): boolean {
  try {
    fs.lstatSync(filePath);
    return true;
  } catch (err) {
    if ((err as NodeJS.ErrnoException | undefined)?.code === "ENOENT") return false;
    throw err;
  }
}

function validateWalletFile(raw: unknown): WalletFile {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    throw new StorageSecurityError("Wallet file must contain a JSON object");
  }
  const rec = raw as Record<string, unknown>;
  if (rec.version !== 1) {
    throw new StorageSecurityError(`Unsupported wallet file version: ${JSON.stringify(rec.version)}`);
  }
  const network = validateNetworkName(rec.network);
  if (typeof rec.privateKeyHex !== "string") {
    throw new StorageSecurityError("Wallet file is missing privateKeyHex");
  }
  const key = KaspaAgentKey.fromHex(rec.privateKeyHex, network);
  if (typeof rec.address === "string" && rec.address !== key.address) {
    throw new StorageSecurityError("Wallet file address does not match derived public key");
  }
  const rawPolicy =
    typeof rec.policy === "object" && rec.policy !== null && !Array.isArray(rec.policy)
      ? (rec.policy as Partial<WalletPolicy>)
      : {};
  const defaults = defaultPolicy();
  const compiled = compilePolicy({
    maxPerPaymentKas: rawPolicy.maxPerPaymentKas ?? defaults.maxPerPaymentKas,
    dailyCapKas: rawPolicy.dailyCapKas ?? defaults.dailyCapKas,
    allowlistMode: rawPolicy.allowlistMode ?? defaults.allowlistMode,
    allowedSlugs: Array.isArray(rawPolicy.allowedSlugs) ? rawPolicy.allowedSlugs : defaults.allowedSlugs,
  });

  const gatewayUrl =
    typeof rec.gatewayUrl === "string" && rec.gatewayUrl.trim() !== ""
      ? validateGatewayUrl(rec.gatewayUrl)
      : undefined;

  return {
    version: 1,
    network,
    privateKeyHex: rec.privateKeyHex.trim().toLowerCase(),
    address: key.address,
    ...(gatewayUrl !== undefined ? { gatewayUrl } : {}),
    createdAt: typeof rec.createdAt === "string" ? rec.createdAt : new Date().toISOString(),
    policy: compiled.raw,
  };
}

/** Refuse a symlinked parent directory (for example a symlinked ~/.kasgate) before touching the wallet file. */
export function assertDirectoryNotSymlink(dirPath: string): void {
  let stat: fs.Stats;
  try {
    stat = fs.lstatSync(dirPath);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException | undefined)?.code;
    if (code === "ENOENT" || code === "ENOTDIR") return;
    throw err;
  }
  if (stat.isSymbolicLink()) {
    throw new StorageSecurityError(`Refusing to use symlinked directory ${dirPath}`);
  }
}

export function loadWallet(walletPath: string): { wallet: WalletFile; key: KaspaAgentKey } {
  assertDirectoryNotSymlink(path.dirname(walletPath));
  const text = readSecureFile(walletPath);
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new StorageSecurityError(`Wallet file at ${walletPath} contains invalid JSON`);
  }
  const wallet = validateWalletFile(parsed);
  const key = KaspaAgentKey.fromHex(wallet.privateKeyHex, wallet.network);
  return { wallet, key };
}

export function createWallet(opts: {
  walletPath: string;
  network?: NetworkName;
  policy?: Partial<WalletPolicy>;
  gatewayUrl?: string;
  privateKeyHex?: string;
}): { wallet: WalletFile; key: KaspaAgentKey } {
  const network = opts.network ?? "mainnet";
  const privateKeyHex = opts.privateKeyHex ?? generatePrivateKeyHex();
  const key = KaspaAgentKey.fromHex(privateKeyHex, network);
  const defaults = defaultPolicy();
  const compiled = compilePolicy({
    maxPerPaymentKas: opts.policy?.maxPerPaymentKas ?? defaults.maxPerPaymentKas,
    dailyCapKas: opts.policy?.dailyCapKas ?? defaults.dailyCapKas,
    allowlistMode: opts.policy?.allowlistMode ?? defaults.allowlistMode,
    allowedSlugs: opts.policy?.allowedSlugs ?? defaults.allowedSlugs,
  });
  const gatewayUrl =
    opts.gatewayUrl !== undefined && opts.gatewayUrl.trim() !== ""
      ? validateGatewayUrl(opts.gatewayUrl)
      : undefined;

  const wallet: WalletFile = {
    version: 1,
    network,
    privateKeyHex: privateKeyHex.trim().toLowerCase(),
    address: key.address,
    ...(gatewayUrl !== undefined ? { gatewayUrl } : {}),
    createdAt: new Date().toISOString(),
    policy: compiled.raw,
  };

  atomicWriteSecureFile(opts.walletPath, JSON.stringify(wallet, null, 2) + "\n");
  return { wallet, key };
}

export function loadOrCreateWallet(opts: {
  walletPath: string;
  network?: NetworkName;
  policy?: Partial<WalletPolicy>;
  gatewayUrl?: string;
}): { wallet: WalletFile; key: KaspaAgentKey; created: boolean } {
  // lstat (not existsSync) so a dangling symlink at the wallet path fails closed in loadWallet instead of
  // being silently replaced by a freshly created wallet.
  if (pathEntryExists(opts.walletPath)) {
    const loaded = loadWallet(opts.walletPath);
    return { ...loaded, created: false };
  }
  const network = opts.network ?? "mainnet";
  const privateKeyHex = generatePrivateKeyHex();
  const key = KaspaAgentKey.fromHex(privateKeyHex, network);
  const defaults = defaultPolicy();
  const compiled = compilePolicy({
    maxPerPaymentKas: opts.policy?.maxPerPaymentKas ?? defaults.maxPerPaymentKas,
    dailyCapKas: opts.policy?.dailyCapKas ?? defaults.dailyCapKas,
    allowlistMode: opts.policy?.allowlistMode ?? defaults.allowlistMode,
    allowedSlugs: opts.policy?.allowedSlugs ?? defaults.allowedSlugs,
  });
  const gatewayUrl =
    opts.gatewayUrl !== undefined && opts.gatewayUrl.trim() !== ""
      ? validateGatewayUrl(opts.gatewayUrl)
      : undefined;

  const wallet: WalletFile = {
    version: 1,
    network,
    privateKeyHex: privateKeyHex.trim().toLowerCase(),
    address: key.address,
    ...(gatewayUrl !== undefined ? { gatewayUrl } : {}),
    createdAt: new Date().toISOString(),
    policy: compiled.raw,
  };

  // Exclusive creation (O_CREAT | O_EXCL, mode 0600) guarantees an existing wallet is never clobbered on race.
  const created = atomicCreateExclusiveSecureFile(opts.walletPath, JSON.stringify(wallet, null, 2) + "\n");
  if (!created) {
    const loaded = loadWallet(opts.walletPath);
    return { ...loaded, created: false };
  }
  return { wallet, key, created: true };
}

export function updateWalletPolicy(
  walletPath: string,
  updates: Partial<WalletPolicy> & { network?: NetworkName; gatewayUrl?: string },
): { wallet: WalletFile; key: KaspaAgentKey } {
  const { wallet } = loadWallet(walletPath);
  const nextNetwork = updates.network ?? wallet.network;
  const key = KaspaAgentKey.fromHex(wallet.privateKeyHex, nextNetwork);
  const compiled = compilePolicy({
    maxPerPaymentKas: updates.maxPerPaymentKas ?? wallet.policy.maxPerPaymentKas,
    dailyCapKas: updates.dailyCapKas ?? wallet.policy.dailyCapKas,
    allowlistMode: updates.allowlistMode ?? wallet.policy.allowlistMode,
    allowedSlugs: updates.allowedSlugs ?? wallet.policy.allowedSlugs,
  });
  const nextGatewayUrl =
    updates.gatewayUrl !== undefined
      ? updates.gatewayUrl.trim() === ""
        ? undefined
        : validateGatewayUrl(updates.gatewayUrl)
      : wallet.gatewayUrl;

  const updated: WalletFile = {
    ...wallet,
    network: nextNetwork,
    address: key.address,
    ...(nextGatewayUrl !== undefined ? { gatewayUrl: nextGatewayUrl } : {}),
    policy: compiled.raw,
  };
  if (nextGatewayUrl === undefined) {
    delete updated.gatewayUrl;
  }

  atomicWriteSecureFile(walletPath, JSON.stringify(updated, null, 2) + "\n");
  return { wallet: updated, key };
}

/**
 * Persistent rolling 24-hour spend ledger with in-process mutex + cross-process lockfile,
 * PID-liveness stale-lock eviction, atomic 0600 writes, reservation/rollback support,
 * and fail-closed corruption handling.
 */
export class SpendLedger {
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

  private readEntries(): SpendLedgerEntry[] {
    const text = readSecureFileIfExists(this.filePath);
    if (text === null) {
      return [];
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch {
      throw new SpendLedgerError(`Spend ledger at ${this.filePath} is corrupted (invalid JSON)`);
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new SpendLedgerError(`Spend ledger at ${this.filePath} has invalid root structure`);
    }
    const rec = parsed as Record<string, unknown>;
    if (rec.version !== 1 || !Array.isArray(rec.entries)) {
      throw new SpendLedgerError(`Spend ledger at ${this.filePath} has unsupported version or entries field`);
    }
    const valid: SpendLedgerEntry[] = [];
    for (const item of rec.entries) {
      if (typeof item !== "object" || item === null || Array.isArray(item)) {
        throw new SpendLedgerError("Spend ledger contains malformed entry");
      }
      const entry = item as Record<string, unknown>;
      if (
        typeof entry.id !== "string" ||
        typeof entry.timestampMs !== "number" ||
        !Number.isFinite(entry.timestampMs) ||
        typeof entry.slug !== "string" ||
        typeof entry.amountSompi !== "string" ||
        typeof entry.rail !== "string"
      ) {
        throw new SpendLedgerError("Spend ledger entry is missing required fields");
      }
      parseSompiString(entry.amountSompi, "ledger amountSompi");
      let assetField: { asset?: LedgerAsset; amountUnits?: string } = {};
      if (entry.asset !== undefined) {
        if (entry.asset !== "KAS" && entry.asset !== "KUSDT") {
          throw new SpendLedgerError("Spend ledger entry has unsupported asset");
        }
        if (entry.asset === "KUSDT") {
          if (typeof entry.amountUnits !== "string" || !/^[0-9]+$/.test(entry.amountUnits) || BigInt(entry.amountUnits) <= 0n) {
            throw new SpendLedgerError("Spend ledger KUSDT entry requires positive integer amountUnits");
          }
          assetField = { asset: "KUSDT", amountUnits: entry.amountUnits };
        } else {
          assetField = { asset: "KAS" };
        }
      }
      valid.push({
        id: entry.id,
        timestampMs: entry.timestampMs,
        slug: entry.slug,
        amountSompi: entry.amountSompi,
        rail: entry.rail as PaymentRail,
        reference: typeof entry.reference === "string" ? entry.reference : null,
        ...assetField,
        ...(typeof entry.agentKeyId === "string" ? { agentKeyId: entry.agentKeyId } : {}),
        ...(typeof entry.agentLabel === "string" ? { agentLabel: entry.agentLabel } : {}),
        ...(typeof entry.budgetKeyId === "string" ? { budgetKeyId: entry.budgetKeyId } : {}),
        ...(entry.state === "reserved" ? { state: "reserved" as const } : {}),
      });
    }
    return valid;
  }

  private activeEntries(entries: readonly SpendLedgerEntry[], nowMs: number): SpendLedgerEntry[] {
    const cutoff = nowMs - ROLLING_WINDOW_MS;
    return entries.filter((entry) => entry.timestampMs > cutoff);
  }

  private writeEntries(entries: readonly SpendLedgerEntry[]): void {
    const nextFile: SpendLedgerFile = {
      version: 1,
      entries: [...entries],
    };
    atomicWriteSecureFile(this.filePath, JSON.stringify(nextFile, null, 2) + "\n");
  }

  /** Return all stored spend ledger entries (optionally filtered by agentKeyId). */
  listEntries(filter?: { agentKeyId?: string }): SpendLedgerEntry[] {
    const entries = this.readEntries();
    if (filter?.agentKeyId) {
      return entries.filter((entry) => entry.agentKeyId === filter.agentKeyId);
    }
    return entries;
  }

  /** Return total KAS spend in sompi and transaction count over the rolling 24h window. */
  getUsage24h(filter?: { agentKeyId?: string }): { usedSompi: bigint; txCount: number } {
    const nowMs = this.#now();
    let active = this.activeEntries(this.readEntries(), nowMs).filter(
      (entry) => entry.asset === undefined || entry.asset === "KAS",
    );
    if (filter?.agentKeyId) {
      active = active.filter((entry) => entry.agentKeyId === filter.agentKeyId);
    }
    let total = 0n;
    for (const entry of active) {
      total += parseSompiString(entry.amountSompi, "ledger amountSompi");
    }
    return { usedSompi: total, txCount: active.length };
  }

  /** Return total KAS spend in sompi and transaction count for the current UTC calendar day (YYYY-MM-DD). */
  getUsageUtcDay(filter?: { agentKeyId?: string }): { dateUtc: string; usedSompi: bigint; txCount: number } {
    const todayUtc = new Date(this.#now()).toISOString().slice(0, 10);
    let active = this.readEntries().filter(
      (entry) =>
        (entry.asset === undefined || entry.asset === "KAS") &&
        new Date(entry.timestampMs).toISOString().slice(0, 10) === todayUtc,
    );
    if (filter?.agentKeyId) {
      active = active.filter((entry) => entry.agentKeyId === filter.agentKeyId);
    }
    let total = 0n;
    for (const entry of active) {
      total += parseSompiString(entry.amountSompi, "ledger amountSompi");
    }
    return { dateUtc: todayUtc, usedSompi: total, txCount: active.length };
  }

  /** Return total kUSDT spend in 6-decimal base units and transaction count over the rolling 24h window. */
  getKusdtUsage24h(filter?: { agentKeyId?: string }): { usedKusdtUnits: bigint; txCount: number } {
    const nowMs = this.#now();
    let active = this.activeEntries(this.readEntries(), nowMs).filter((entry) => entry.asset === "KUSDT");
    if (filter?.agentKeyId) {
      active = active.filter((entry) => entry.agentKeyId === filter.agentKeyId);
    }
    let total = 0n;
    for (const entry of active) {
      if (entry.amountUnits === undefined || !/^[0-9]+$/.test(entry.amountUnits)) {
        throw new SpendLedgerError("Spend ledger KUSDT entry is missing valid amountUnits");
      }
      total += BigInt(entry.amountUnits);
    }
    return { usedKusdtUnits: total, txCount: active.length };
  }

  /**
   * Atomically enforce dailyCapKusdtUnits and record a Testnet 10 kUSDT spend under file lock (0600 + O_NOFOLLOW).
   * Mainnet fails closed.
   */
  async checkAndRecordKusdtSpend(input: {
    slug: string;
    amountUnits: bigint;
    dailyCapKusdtUnits: bigint;
    network: NetworkName | CaipNetwork;
    reference?: string | null;
    agentKeyId?: string | null;
    agentLabel?: string | null;
  }): Promise<SpendLedgerEntry> {
    if (input.network !== "testnet-10" && input.network !== "kaspa:testnet-10") {
      throw new SpendLedgerError("kUSDT spend is supported on kaspa:testnet-10 only (Mainnet fails closed)");
    }
    // Runtime type guard: a non-bigint (Infinity, NaN, number, string, null, ...) compares without throwing and
    // would bypass the cap, so fail closed.
    if (typeof input.amountUnits !== "bigint") {
      throw new SpendLedgerError("Recorded kUSDT spend amountUnits must be a bigint");
    }
    if (typeof input.dailyCapKusdtUnits !== "bigint") {
      throw new SpendLedgerError("dailyCapKusdtUnits must be a bigint");
    }
    if (input.amountUnits <= 0n) {
      throw new SpendLedgerError("Recorded kUSDT spend amountUnits must be positive");
    }
    if (input.dailyCapKusdtUnits <= 0n) {
      throw new SpendLedgerError("dailyCapKusdtUnits must be positive");
    }
    return this.withLock(async () => {
      const nowMs = this.#now();
      const active = this.activeEntries(this.readEntries(), nowMs);
      let used = 0n;
      for (const existing of active) {
        if (existing.asset !== "KUSDT") continue;
        if (input.agentKeyId && existing.agentKeyId !== input.agentKeyId) continue;
        if (existing.amountUnits !== undefined && /^[0-9]+$/.test(existing.amountUnits)) {
          used += BigInt(existing.amountUnits);
        }
      }
      if (used + input.amountUnits > input.dailyCapKusdtUnits) {
        const remaining = input.dailyCapKusdtUnits > used ? input.dailyCapKusdtUnits - used : 0n;
        throw new SpendLedgerError(
          `kUSDT spend ${input.amountUnits.toString()} units exceeds remaining 24h dailyCapKusdtUnits (${remaining.toString()} remaining of ${input.dailyCapKusdtUnits.toString()})`,
        );
      }
      const entry: SpendLedgerEntry = {
        id: randomUUID(),
        timestampMs: nowMs,
        slug: input.slug,
        amountSompi: "0",
        asset: "KUSDT",
        amountUnits: input.amountUnits.toString(),
        rail: "x402",
        reference: input.reference ?? null,
        ...(input.agentKeyId ? { agentKeyId: input.agentKeyId } : {}),
        ...(input.agentLabel ? { agentLabel: input.agentLabel } : {}),
      };
      this.writeEntries([...active, entry]);
      return entry;
    });
  }

  /** Atomically append a spend record or reservation, pruning expired (>24h) entries, with 0600 permissions. */
  recordSpend(input: {
    slug: string;
    amountSompi: bigint;
    rail: PaymentRail;
    reference?: string | null;
    agentKeyId?: string | null;
    agentLabel?: string | null;
    budgetKeyId?: string | null;
    state?: "reserved" | "committed";
  }): SpendLedgerEntry {
    if (input.amountSompi <= 0n) {
      throw new SpendLedgerError("Recorded spend amount must be positive");
    }
    const nowMs = this.#now();
    const active = this.activeEntries(this.readEntries(), nowMs);
    const entry: SpendLedgerEntry = {
      id: randomUUID(),
      timestampMs: nowMs,
      slug: input.slug,
      amountSompi: input.amountSompi.toString(),
      rail: input.rail,
      reference: input.reference ?? null,
      ...(input.agentKeyId ? { agentKeyId: input.agentKeyId } : {}),
      ...(input.agentLabel ? { agentLabel: input.agentLabel } : {}),
      ...(input.budgetKeyId ? { budgetKeyId: input.budgetKeyId } : {}),
      ...(input.state === "reserved" ? { state: "reserved" as const } : {}),
    };
    this.writeEntries([...active, entry]);
    return entry;
  }

  /** Update a previously reserved ledger entry with final reference/amount on settlement. */
  commitSpend(id: string, updates?: { amountSompi?: bigint; reference?: string | null }): void {
    const nowMs = this.#now();
    const active = this.activeEntries(this.readEntries(), nowMs);
    const next = active.map((entry) => {
      if (entry.id !== id) return entry;
      if (updates?.amountSompi !== undefined && updates.amountSompi <= 0n) {
        throw new SpendLedgerError("Committed spend amount must be positive");
      }
      const { state: _state, ...rest } = entry;
      return {
        ...rest,
        ...(updates?.amountSompi !== undefined ? { amountSompi: updates.amountSompi.toString() } : {}),
        ...(updates?.reference !== undefined ? { reference: updates.reference } : {}),
      };
    });
    this.writeEntries(next);
  }

  /** Roll back a reserved spend entry when the gateway rejects without settlement. */
  releaseSpend(id: string): void {
    const nowMs = this.#now();
    const active = this.activeEntries(this.readEntries(), nowMs);
    const filtered = active.filter((entry) => entry.id !== id);
    this.writeEntries(filtered);
  }
  /** UTC calendar day KAS usage for entries matching a predicate, split into committed and in flight reserved. */
  getScopedUsageUtcDay(match: (entry: SpendLedgerEntry) => boolean): {
    dateUtc: string;
    committedSompi: bigint;
    reservedSompi: bigint;
  } {
    const todayUtc = new Date(this.#now()).toISOString().slice(0, 10);
    let committedSompi = 0n;
    let reservedSompi = 0n;
    for (const entry of this.readEntries()) {
      if (entry.asset !== undefined && entry.asset !== "KAS") continue;
      if (new Date(entry.timestampMs).toISOString().slice(0, 10) !== todayUtc) continue;
      if (!match(entry)) continue;
      const amount = parseSompiString(entry.amountSompi, "ledger amountSompi");
      if (entry.state === "reserved") reservedSompi += amount;
      else committedSompi += amount;
    }
    return { dateUtc: todayUtc, committedSompi, reservedSompi };
  }

}


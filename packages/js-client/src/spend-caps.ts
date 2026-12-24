/**
 * Client-side local spend caps (KASGATE_MAX_PER_CALL_KAS, KASGATE_DAILY_LIMIT_KAS),
 * persistent UTC daily spend ledger (~/.kasgate/spend-ledger.json), and scoped
 * agent budget key (KASGATE_AGENT_BUDGET_KEY) validation for @kasgate/client.
 */

import { randomBytes, randomUUID } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { SOMPI_PER_KAS } from "./constants.js";
import { ConfigurationError, LocalSpendCapError } from "./errors.js";

export const HEADER_AGENT_BUDGET_KEY = "X-KasGate-Agent-Key";

const DECIMAL_RE = /^([0-9]+)(?:\.([0-9]{1,8}))?$/;
const SOMPI_INT_RE = /^(?:0|[1-9][0-9]{0,19})$/;
const MAX_UINT64_SOMPI = 18_446_744_073_709_551_615n;
const AGENT_BUDGET_KEY_RE = /^kgb_[A-Za-z0-9_.-]{1,256}$/;
const RETENTION_MS = 48 * 60 * 60 * 1000;
const DEFAULT_STALE_LOCK_MS = 60_000;
const DEFAULT_LOCK_TIMEOUT_MS = 30_000;
const LOCK_RETRY_MIN_MS = 10;
const LOCK_RETRY_MAX_MS = 50;

export interface LocalSpendLedgerEntry {
  id: string;
  timestampMs: number;
  slug: string;
  amountSompi: string;
  rail: string;
  reference: string | null;
}

interface LocalSpendLedgerFile {
  version: 1;
  entries: LocalSpendLedgerEntry[];
}

/** Format non-negative BigInt sompi as a clean KAS decimal string (e.g. 50000000n -> "0.5"). */
export function formatSompiAsKas(sompi: bigint): string {
  if (sompi < 0n) {
    throw new ConfigurationError("sompi amount cannot be negative");
  }
  const whole = sompi / SOMPI_PER_KAS;
  const frac = sompi % SOMPI_PER_KAS;
  if (frac === 0n) {
    return whole.toString();
  }
  const fracStr = frac.toString().padStart(8, "0").replace(/0+$/, "");
  return `${whole.toString()}.${fracStr}`;
}

/**
 * Parse a positive KAS cap value (decimal string or finite number) into exact integer BigInt sompi.
 * Fails closed on boolean, null, undefined, NaN, Infinity, <= 0, empty/whitespace strings,
 * scientific notation strings, sub-sompi (>8 decimals) precision, or uint64 overflow.
 */
export function parseKasCapToSompi(value: unknown, label: string): bigint {
  if (typeof value === "boolean" || value === null || value === undefined) {
    throw new ConfigurationError(`Invalid ${label}: must be a positive KAS decimal amount`);
  }
  let raw: string;
  if (typeof value === "number") {
    if (!Number.isFinite(value) || value <= 0) {
      throw new ConfigurationError(`Invalid ${label}: must be a finite positive number`);
    }
    raw = value.toString();
    if (raw.includes("e") || raw.includes("E")) {
      const fixed12 = value.toFixed(12);
      const fracPart = fixed12.split(".")[1] ?? "";
      if (fracPart.slice(8).replace(/0/g, "").length > 0) {
        throw new ConfigurationError(`Invalid ${label}: exceeds 8 decimal places (sub-sompi precision)`);
      }
      raw = value.toFixed(8).replace(/\.?0+$/, "");
    }
  } else if (typeof value === "string") {
    raw = value.trim();
    if (raw === "") {
      throw new ConfigurationError(`Invalid ${label}: must be a positive KAS decimal amount`);
    }
  } else {
    throw new ConfigurationError(`Invalid ${label}: expected decimal string or number`);
  }

  const match = DECIMAL_RE.exec(raw);
  if (match === null || match[1] === undefined) {
    throw new ConfigurationError(
      `Invalid ${label}: expected positive decimal KAS string with up to 8 decimal places`,
    );
  }
  const whole = BigInt(match[1]);
  const fracPadded = (match[2] ?? "").padEnd(8, "0");
  const total = whole * SOMPI_PER_KAS + BigInt(fracPadded);
  if (total <= 0n) {
    throw new ConfigurationError(`Invalid ${label}: must be greater than zero`);
  }
  if (total > MAX_UINT64_SOMPI) {
    throw new ConfigurationError(`Invalid ${label}: exceeds uint64 sompi maximum`);
  }
  return total;
}

/**
 * Validate a scoped KasGate agent budget key (kgb_...).
 * Fails closed on invalid format, whitespace, or CRLF/control characters without echoing the secret.
 */
export function validateAgentBudgetKey(value: unknown): string {
  if (typeof value !== "string" || !AGENT_BUDGET_KEY_RE.test(value)) {
    throw new ConfigurationError(
      "Invalid agentBudgetKey / KASGATE_AGENT_BUDGET_KEY: must start with kgb_ and contain only ASCII token characters with no whitespace or control characters",
    );
  }
  return value;
}

/**
 * Normalize a configured KasGate gateway URL to its origin (scheme://host[:port]).
 * Returns null when unset; fails closed on a malformed or non-http(s) value.
 */
export function normalizeGatewayOrigin(value: unknown, label = "gatewayUrl"): string | null {
  if (value === undefined || value === null) return null;
  if (typeof value !== "string") {
    throw new ConfigurationError(`Invalid ${label}: expected an http(s) URL string`);
  }
  const trimmed = value.trim();
  if (trimmed === "") return null;
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new ConfigurationError(`Invalid ${label}: expected an absolute http(s) URL`);
  }
  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
    throw new ConfigurationError(`Invalid ${label}: expected an absolute http(s) URL`);
  }
  return parsed.origin;
}

/**
 * X-KasGate-Agent-Key is attached ONLY to /p/{slug} requests whose origin equals the configured
 * KasGate gateway origin. With no configured gateway origin the header is never attached (fail closed).
 */
export function shouldAttachAgentBudgetKey(url: string, gatewayOrigin: string | null): boolean {
  if (gatewayOrigin === null) return false;
  try {
    const parsed = new URL(url);
    return parsed.origin === gatewayOrigin && parsed.pathname.startsWith("/p/");
  } catch {
    return false;
  }
}

export function defaultSpendLedgerPath(): string {
  return path.join(os.homedir(), ".kasgate", "spend-ledger.json");
}

function expandHome(filePath: string): string {
  if (filePath === "~") return os.homedir();
  if (filePath.startsWith("~/") || filePath.startsWith("~\\")) {
    return path.join(os.homedir(), filePath.slice(2));
  }
  return path.resolve(filePath);
}

function lstatOrNull(p: string): fs.Stats | null {
  try {
    return fs.lstatSync(p);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException | undefined)?.code;
    if (code === "ENOENT" || code === "ENOTDIR") return null;
    throw err;
  }
}

/**
 * Ensure the ledger directory exists as a real directory (never a symlink), created with mode 0700.
 * An existing directory with group/other write bits is refused (fail closed).
 */
function ensureSecureDir(dirPath: string): void {
  let stat = lstatOrNull(dirPath);
  if (stat === null) {
    fs.mkdirSync(dirPath, { recursive: true, mode: 0o700 });
    stat = lstatOrNull(dirPath);
  }
  if (stat === null) {
    throw new ConfigurationError(`Spend ledger directory ${dirPath} could not be created`);
  }
  if (stat.isSymbolicLink()) {
    throw new ConfigurationError(`Refusing to use symlinked spend ledger directory ${dirPath}`);
  }
  if (!stat.isDirectory()) {
    throw new ConfigurationError(`Spend ledger directory ${dirPath} is not a directory`);
  }
  if (process.platform !== "win32" && (stat.mode & 0o022) !== 0) {
    const octal = (stat.mode & 0o777).toString(8).padStart(4, "0");
    throw new ConfigurationError(
      `Refusing to use group or world writable spend ledger directory ${dirPath} (mode ${octal})`,
    );
  }
}

/** Reject a symlinked ledger file and (on POSIX) a ledger readable or writable by group/other. */
function assertSecureLedgerFile(filePath: string): fs.Stats | null {
  const stat = lstatOrNull(filePath);
  if (stat === null) return null;
  if (stat.isSymbolicLink()) {
    throw new ConfigurationError(`Refusing to use symlinked spend ledger ${filePath}`);
  }
  if (!stat.isFile()) {
    throw new ConfigurationError(`Spend ledger ${filePath} is not a regular file`);
  }
  if (process.platform !== "win32" && (stat.mode & 0o077) !== 0) {
    const octal = (stat.mode & 0o777).toString(8).padStart(4, "0");
    throw new ConfigurationError(
      `Refusing to use spend ledger ${filePath} with mode ${octal}: run chmod 600 on it`,
    );
  }
  return stat;
}

function atomicWriteSecureFile(filePath: string, content: string): void {
  const dir = path.dirname(filePath);
  ensureSecureDir(dir);
  assertSecureLedgerFile(filePath);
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
        // Ignore close error
      }
    }
    try {
      fs.unlinkSync(tmpPath);
    } catch {
      // Ignore cleanup error
    }
    throw err;
  }
}

function utcDateKey(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

function sleepSync(ms: number): void {
  const view = new Int32Array(new SharedArrayBuffer(4));
  Atomics.wait(view, 0, 0, ms);
}

function isProcessAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return (err as NodeJS.ErrnoException | undefined)?.code === "EPERM";
  }
}

/** In-process mutual exclusion per ledger path (sync critical sections never interleave within one process). */
const inProcessLocks = new Set<string>();

export interface SpendReservation {
  readonly id: string;
  readonly amountSompi: bigint;
}

export interface FileLockOptions {
  staleLockMs?: number;
  timeoutMs?: number;
}

/**
 * Persistent UTC daily spend ledger stored at ~/.kasgate/spend-ledger.json
 * (dir 0700, file 0600, atomic temp-file + chmod + rename, fail-closed on corruption,
 * symlinked directory or file, and group/other readable ledger).
 *
 * Spend is RESERVED before signing inside a cross-process lockfile (<ledger>.lock, O_CREAT | O_EXCL)
 * so concurrent processes cannot exceed the daily limit or lose writes. A reservation is released
 * only when signing or building fails locally before anything was sent; once a signed payment may
 * have left the process the reservation is kept (finalized with the txid when known).
 */
export class UtcDailySpendLedger {
  readonly filePath: string;
  readonly #now: () => Date;
  readonly #lockOptions: FileLockOptions;

  constructor(
    filePath: string = defaultSpendLedgerPath(),
    now: () => Date = () => new Date(),
    lockOptions: FileLockOptions = {},
  ) {
    this.filePath = expandHome(filePath);
    this.#now = now;
    this.#lockOptions = lockOptions;
  }

  /** Run fn while holding the cross-process lockfile for this ledger. */
  withLock<T>(fn: () => T): T {
    const key = this.filePath;
    if (inProcessLocks.has(key)) {
      throw new ConfigurationError(`Spend ledger ${key} is already locked by this process (re-entrant lock)`);
    }
    const lockPath = `${key}.lock`;
    const staleLockMs = this.#lockOptions.staleLockMs ?? DEFAULT_STALE_LOCK_MS;
    const timeoutMs = this.#lockOptions.timeoutMs ?? DEFAULT_LOCK_TIMEOUT_MS;
    ensureSecureDir(path.dirname(lockPath));
    inProcessLocks.add(key);
    let acquired = false;
    try {
      const deadline = Date.now() + timeoutMs;
      let attempt = 0;
      while (true) {
        try {
          const fd = fs.openSync(lockPath, fs.constants.O_CREAT | fs.constants.O_EXCL | fs.constants.O_RDWR, 0o600);
          try {
            fs.writeFileSync(fd, JSON.stringify({ pid: process.pid, createdAtMs: Date.now() }), "utf8");
          } finally {
            fs.closeSync(fd);
          }
          acquired = true;
          break;
        } catch (err) {
          if ((err as NodeJS.ErrnoException | undefined)?.code !== "EEXIST") throw err;
          let shouldEvict = false;
          const stat = lstatOrNull(lockPath);
          if (stat === null) continue;
          if (stat.isSymbolicLink()) {
            throw new ConfigurationError(`Refusing to use symlinked spend ledger lock ${lockPath}`);
          }
          let lockPid: number | null = null;
          try {
            const parsed = JSON.parse(fs.readFileSync(lockPath, "utf8")) as { pid?: unknown };
            if (typeof parsed.pid === "number" && Number.isInteger(parsed.pid) && parsed.pid > 0) {
              lockPid = parsed.pid;
            }
          } catch {
            // Unparseable or mid-write lockfile; fall back to the mtime age check
          }
          if (lockPid !== null) {
            shouldEvict = !isProcessAlive(lockPid);
          } else if (Date.now() - stat.mtimeMs > staleLockMs) {
            shouldEvict = true;
          }
          if (shouldEvict) {
            try {
              fs.unlinkSync(lockPath);
            } catch {
              // Another process already removed it
            }
            continue;
          }
          if (Date.now() >= deadline) {
            throw new ConfigurationError(`Timed out waiting for spend ledger lock ${lockPath}`);
          }
          attempt += 1;
          sleepSync(Math.min(LOCK_RETRY_MAX_MS, LOCK_RETRY_MIN_MS * attempt));
        }
      }
      return fn();
    } finally {
      if (acquired) {
        try {
          fs.unlinkSync(lockPath);
        } catch {
          // Ignore unlock error
        }
      }
      inProcessLocks.delete(key);
    }
  }

  private readEntries(): LocalSpendLedgerEntry[] {
    const dir = path.dirname(this.filePath);
    if (lstatOrNull(dir) !== null) ensureSecureDir(dir);
    if (assertSecureLedgerFile(this.filePath) === null) {
      return [];
    }
    let text: string;
    let fd: number | undefined;
    try {
      const flags =
        fs.constants.O_RDONLY | (typeof fs.constants.O_NOFOLLOW === "number" ? fs.constants.O_NOFOLLOW : 0);
      fd = fs.openSync(this.filePath, flags);
      text = fs.readFileSync(fd, { encoding: "utf8" });
    } catch (err) {
      const code = (err as NodeJS.ErrnoException | undefined)?.code;
      if (code === "ENOENT") return [];
      if (code === "ELOOP") {
        throw new ConfigurationError(`Refusing to use symlinked spend ledger ${this.filePath}`);
      }
      throw new ConfigurationError(
        `Failed to read spend ledger at ${this.filePath}: ${err instanceof Error ? err.message : String(err)}`,
      );
    } finally {
      if (fd !== undefined) fs.closeSync(fd);
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch {
      throw new ConfigurationError(`Spend ledger at ${this.filePath} is corrupted (invalid JSON)`);
    }
    if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
      throw new ConfigurationError(`Spend ledger at ${this.filePath} has invalid root structure`);
    }
    const rec = parsed as Record<string, unknown>;
    if (rec.version !== 1 || !Array.isArray(rec.entries)) {
      throw new ConfigurationError(`Spend ledger at ${this.filePath} has invalid version or entries field`);
    }
    const valid: LocalSpendLedgerEntry[] = [];
    for (const item of rec.entries) {
      if (typeof item !== "object" || item === null || Array.isArray(item)) {
        throw new ConfigurationError("Spend ledger contains malformed entry");
      }
      const entry = item as Record<string, unknown>;
      if (
        typeof entry.id !== "string" ||
        typeof entry.timestampMs !== "number" ||
        !Number.isFinite(entry.timestampMs) ||
        typeof entry.slug !== "string" ||
        typeof entry.amountSompi !== "string" ||
        !SOMPI_INT_RE.test(entry.amountSompi) ||
        typeof entry.rail !== "string"
      ) {
        throw new ConfigurationError("Spend ledger entry is missing required fields or has invalid amountSompi");
      }
      valid.push({
        id: entry.id,
        timestampMs: entry.timestampMs,
        slug: entry.slug,
        amountSompi: entry.amountSompi,
        rail: entry.rail,
        reference: typeof entry.reference === "string" ? entry.reference : null,
      });
    }
    return valid;
  }

  private writeEntries(entries: readonly LocalSpendLedgerEntry[]): void {
    const nextFile: LocalSpendLedgerFile = { version: 1, entries: [...entries] };
    atomicWriteSecureFile(this.filePath, JSON.stringify(nextFile, null, 2) + "\n");
  }

  private spentTodayFrom(entries: readonly LocalSpendLedgerEntry[]): bigint {
    const today = utcDateKey(this.#now().getTime());
    let total = 0n;
    for (const entry of entries) {
      if (utcDateKey(entry.timestampMs) === today) {
        total += BigInt(entry.amountSompi);
      }
    }
    return total;
  }

  /** Total KAS sompi spent (including open reservations) on the current UTC calendar day (YYYY-MM-DD). */
  spentTodaySompi(): bigint {
    return this.withLock(() => this.spentTodayFrom(this.readEntries()));
  }

  /** Fail closed before signing if spent_today + amount > daily_limit (read-only check). */
  assertWithinDailyLimit(amountSompi: bigint, dailyLimitSompi: bigint): void {
    const spent = this.spentTodaySompi();
    if (spent + amountSompi > dailyLimitSompi) {
      throw new LocalSpendCapError({
        code: "daily_limit",
        amountSompi,
        capSompi: dailyLimitSompi,
        spentTodaySompi: spent,
      });
    }
  }

  /**
   * Atomically check the daily limit and persist a reservation BEFORE signing or broadcasting.
   * Throws LocalSpendCapError (daily_limit) without writing when spent_today + amount > daily_limit.
   */
  reserveSpend(params: {
    amountSompi: bigint;
    dailyLimitSompi: bigint;
    slug: string;
    rail: string;
  }): SpendReservation {
    return this.withLock(() => {
      const nowMs = this.#now().getTime();
      const entries = this.readEntries();
      const spent = this.spentTodayFrom(entries);
      if (spent + params.amountSompi > params.dailyLimitSompi) {
        throw new LocalSpendCapError({
          code: "daily_limit",
          amountSompi: params.amountSompi,
          capSompi: params.dailyLimitSompi,
          spentTodaySompi: spent,
        });
      }
      const cutoff = nowMs - RETENTION_MS;
      const entry: LocalSpendLedgerEntry = {
        id: randomUUID(),
        timestampMs: nowMs,
        slug: params.slug,
        amountSompi: params.amountSompi.toString(),
        rail: params.rail,
        reference: null,
      };
      this.writeEntries([...entries.filter((e) => e.timestampMs > cutoff), entry]);
      return { id: entry.id, amountSompi: params.amountSompi };
    });
  }

  /** Release a reservation ONLY when signing or building failed locally before anything was sent. */
  releaseReservation(reservation: SpendReservation | null): void {
    if (reservation === null) return;
    this.withLock(() => {
      const entries = this.readEntries();
      const next = entries.filter((e) => e.id !== reservation.id);
      if (next.length !== entries.length) this.writeEntries(next);
    });
  }

  /** Keep a reservation as spent and attach the txid reference when known. */
  finalizeReservation(reservation: SpendReservation | null, reference: string | null): void {
    if (reservation === null || reference === null) return;
    this.withLock(() => {
      const entries = this.readEntries();
      let changed = false;
      const next = entries.map((e) => {
        if (e.id !== reservation.id) return e;
        changed = true;
        return { ...e, reference };
      });
      if (changed) this.writeEntries(next);
    });
  }

  /** Atomically record a completed or in-flight spend entry to the ledger. */
  recordSpend(params: {
    amountSompi: bigint;
    slug: string;
    rail: string;
    reference?: string | null;
  }): LocalSpendLedgerEntry {
    return this.withLock(() => {
      const nowMs = this.#now().getTime();
      const cutoff = nowMs - RETENTION_MS;
      const existing = this.readEntries().filter((e) => e.timestampMs > cutoff);
      const entry: LocalSpendLedgerEntry = {
        id: randomUUID(),
        timestampMs: nowMs,
        slug: params.slug,
        amountSompi: params.amountSompi.toString(),
        rail: params.rail,
        reference: params.reference ?? null,
      };
      this.writeEntries([...existing, entry]);
      return entry;
    });
  }
}

/** @deprecated Use shouldAttachAgentBudgetKey with the configured gateway origin. */
export function isPaidEndpointUrl(url: string): boolean {
  try {
    return new URL(url).pathname.startsWith("/p/");
  } catch {
    return false;
  }
}

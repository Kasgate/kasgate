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

function ensureSecureDir(dirPath: string): void {
  fs.mkdirSync(dirPath, { recursive: true, mode: 0o700 });
  if (process.platform !== "win32") {
    try {
      fs.chmodSync(dirPath, 0o700);
    } catch {
      // Best-effort tighten if directory already existed
    }
  }
}

function atomicWriteSecureFile(filePath: string, content: string): void {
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

/**
 * Persistent UTC daily spend ledger stored at ~/.kasgate/spend-ledger.json
 * (dir 0700, file 0600, atomic temp-file + chmod + rename, fail-closed on corruption).
 */
export class UtcDailySpendLedger {
  readonly filePath: string;
  readonly #now: () => Date;

  constructor(filePath: string = defaultSpendLedgerPath(), now: () => Date = () => new Date()) {
    this.filePath = expandHome(filePath);
    this.#now = now;
  }

  private readEntries(): LocalSpendLedgerEntry[] {
    if (!fs.existsSync(this.filePath)) {
      return [];
    }
    let text: string;
    try {
      text = fs.readFileSync(this.filePath, "utf8");
    } catch (err) {
      throw new ConfigurationError(
        `Failed to read spend ledger at ${this.filePath}: ${err instanceof Error ? err.message : String(err)}`,
      );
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

  /** Total KAS sompi spent so far on the current UTC calendar day (YYYY-MM-DD). */
  spentTodaySompi(): bigint {
    const today = utcDateKey(this.#now().getTime());
    const entries = this.readEntries();
    let total = 0n;
    for (const entry of entries) {
      if (utcDateKey(entry.timestampMs) === today) {
        total += BigInt(entry.amountSompi);
      }
    }
    return total;
  }

  /** Fail closed before signing if spent_today + amount > daily_limit. */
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

  /** Atomically record a completed or in-flight spend entry to the ledger. */
  recordSpend(params: {
    amountSompi: bigint;
    slug: string;
    rail: string;
    reference?: string | null;
  }): LocalSpendLedgerEntry {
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
    const nextFile: LocalSpendLedgerFile = {
      version: 1,
      entries: [...existing, entry],
    };
    atomicWriteSecureFile(this.filePath, JSON.stringify(nextFile, null, 2) + "\n");
    return entry;
  }
}

/** Check whether a URL targets a KasGate /p/{slug} endpoint. */
export function isPaidEndpointUrl(url: string): boolean {
  try {
    return new URL(url).pathname.startsWith("/p/");
  } catch {
    return false;
  }
}

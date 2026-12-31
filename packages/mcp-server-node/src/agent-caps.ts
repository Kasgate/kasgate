/** Per agent spend caps: operator config, server side agent budget key limits, and effective cap resolution. */

import { createHash } from "node:crypto";
import path from "node:path";
import { parseStrictEnvKasCap, PolicyError } from "./policy.js";
import { kasToSompi, sompiToKas } from "./sompi.js";
import { expandHome, readSecureFileIfExists } from "./storage.js";

export type CapSource = "local" | "server" | "none";

export interface AgentCapEntry {
  maxPerCallSompi?: bigint;
  dailyLimitSompi?: bigint;
}

export interface AgentCapsConfig {
  agents: Map<string, AgentCapEntry>;
  defaultCaps: AgentCapEntry | null;
  /** True when the operator configured at least one per agent cap entry or default. */
  configured: boolean;
}

export interface ServerAgentBudgetLimits {
  keyPrefix: string;
  status: string;
  maxPerCallSompi: bigint;
  dailyLimitSompi: bigint;
  totalLimitSompi: bigint | null;
  spentTodaySompi: bigint;
  spentTotalSompi: bigint | null;
}

export const AGENT_BUDGET_KEYS_PATH = "/api/agent-budgets/keys";

/** Stable non secret identifier for an agent budget key: sha256 hex of the raw key (matches gateway key_hash). */
export function agentBudgetKeyHash(rawKey: string): string {
  return createHash("sha256").update(rawKey, "utf8").digest("hex");
}

/** Public prefix of an agent budget key (first 12 characters, as shown by the gateway). */
export function agentBudgetKeyPrefix(rawKey: string): string {
  return rawKey.slice(0, 12);
}

function parseCapValue(value: unknown, where: string): bigint {
  if (typeof value !== "string" && typeof value !== "number") {
    throw new PolicyError(`Invalid agent caps config: ${where} must be a positive KAS decimal string`);
  }
  try {
    return kasToSompi(typeof value === "number" ? value : value.trim(), { allowZero: false });
  } catch (err) {
    throw new PolicyError(
      `Invalid agent caps config: ${where} (${JSON.stringify(value)}): ${err instanceof Error ? err.message : String(err)}`,
    );
  }
}

function parseEntry(value: unknown, where: string): AgentCapEntry {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new PolicyError(`Invalid agent caps config: ${where} must be an object`);
  }
  const rec = value as Record<string, unknown>;
  for (const k of Object.keys(rec)) {
    if (k !== "maxPerCallKas" && k !== "dailyLimitKas") {
      throw new PolicyError(`Invalid agent caps config: ${where} has unknown field ${JSON.stringify(k)}`);
    }
  }
  const entry: AgentCapEntry = {};
  if (rec.maxPerCallKas !== undefined) entry.maxPerCallSompi = parseCapValue(rec.maxPerCallKas, `${where}.maxPerCallKas`);
  if (rec.dailyLimitKas !== undefined) entry.dailyLimitSompi = parseCapValue(rec.dailyLimitKas, `${where}.dailyLimitKas`);
  if (entry.maxPerCallSompi === undefined && entry.dailyLimitSompi === undefined) {
    throw new PolicyError(`Invalid agent caps config: ${where} must set maxPerCallKas or dailyLimitKas`);
  }
  return entry;
}

const AGENT_ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/;

/** Parse the per agent caps JSON document. Fails closed on any malformed content. */
export function parseAgentCapsJson(text: string, origin: string): AgentCapsConfig {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new PolicyError(`Invalid agent caps config in ${origin}: not valid JSON`);
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    throw new PolicyError(`Invalid agent caps config in ${origin}: root must be an object`);
  }
  const root = parsed as Record<string, unknown>;
  for (const k of Object.keys(root)) {
    if (k !== "agents" && k !== "default") {
      throw new PolicyError(`Invalid agent caps config in ${origin}: unknown field ${JSON.stringify(k)}`);
    }
  }
  const agents = new Map<string, AgentCapEntry>();
  if (root.agents !== undefined) {
    if (typeof root.agents !== "object" || root.agents === null || Array.isArray(root.agents)) {
      throw new PolicyError(`Invalid agent caps config in ${origin}: agents must be an object`);
    }
    for (const [id, value] of Object.entries(root.agents as Record<string, unknown>)) {
      if (!AGENT_ID_RE.test(id) || id === "__proto__" || id === "constructor" || id === "prototype") {
        throw new PolicyError(`Invalid agent caps config in ${origin}: agent id ${JSON.stringify(id)} is not allowed`);
      }
      if (id.startsWith("kgb_") && id.length > 12) {
        throw new PolicyError(
          `Invalid agent caps config in ${origin}: use the 12 character public prefix or the sha256 id of an agent budget key, never the full key`,
        );
      }
      agents.set(id, parseEntry(value, `agents.${id}`));
    }
  }
  const defaultCaps = root.default !== undefined ? parseEntry(root.default, "default") : null;
  return { agents, defaultCaps, configured: agents.size > 0 || defaultCaps !== null };
}

export function emptyAgentCaps(): AgentCapsConfig {
  return { agents: new Map(), defaultCaps: null, configured: false };
}

/**
 * Load operator per agent caps from KASGATE_AGENT_CAPS (inline JSON) or KASGATE_AGENT_CAPS_FILE
 * (defaults to agent-caps.json next to the spend ledger when present). An empty KASGATE_AGENT_CAPS_FILE is treated as unset.
 * When both sources define the same agent and field, the stricter value wins.
 */
export function loadAgentCapsConfig(env: NodeJS.ProcessEnv, ledgerPath: string): AgentCapsConfig {
  let fromFile: AgentCapsConfig | null = null;
  const explicitPath = env.KASGATE_AGENT_CAPS_FILE?.trim();
  const filePath = explicitPath ? expandHome(explicitPath) : path.join(path.dirname(ledgerPath), "agent-caps.json");
  let text: string | null;
  try {
    text = readSecureFileIfExists(filePath);
  } catch (err) {
    const code = (err as NodeJS.ErrnoException | undefined)?.code;
    const reason = typeof code === "string" ? code : "file is insecure, a symlink, or otherwise unreadable";
    const label = explicitPath ? "Invalid KASGATE_AGENT_CAPS_FILE" : "Invalid default agent caps file";
    throw new PolicyError(label + ": cannot read " + path.basename(filePath) + ": " + reason);
  }
  if (text === null && explicitPath) {
    throw new PolicyError("Invalid KASGATE_AGENT_CAPS_FILE: " + path.basename(filePath) + " does not exist");
  }
  if (text !== null) fromFile = parseAgentCapsJson(text, path.basename(filePath));

  let fromEnv: AgentCapsConfig | null = null;
  if (env.KASGATE_AGENT_CAPS !== undefined) {
    if (env.KASGATE_AGENT_CAPS.trim() === "") {
      throw new PolicyError("Invalid KASGATE_AGENT_CAPS: must be a JSON object (got empty string)");
    }
    fromEnv = parseAgentCapsJson(env.KASGATE_AGENT_CAPS, "KASGATE_AGENT_CAPS");
  }

  if (fromFile === null && fromEnv === null) return emptyAgentCaps();
  if (fromFile === null) return fromEnv!;
  if (fromEnv === null) return fromFile;
  const agents = new Map(fromFile.agents);
  for (const [id, entry] of fromEnv.agents) {
    const prev = agents.get(id);
    agents.set(id, prev ? stricterEntry(prev, entry) : entry);
  }
  const defaultCaps =
    fromFile.defaultCaps && fromEnv.defaultCaps
      ? stricterEntry(fromFile.defaultCaps, fromEnv.defaultCaps)
      : (fromEnv.defaultCaps ?? fromFile.defaultCaps);
  return { agents, defaultCaps, configured: agents.size > 0 || defaultCaps !== null };
}

function minDefined(a: bigint | undefined, b: bigint | undefined): bigint | undefined {
  if (a === undefined) return b;
  if (b === undefined) return a;
  return a < b ? a : b;
}

function stricterEntry(a: AgentCapEntry, b: AgentCapEntry): AgentCapEntry {
  const out: AgentCapEntry = {};
  const m = minDefined(a.maxPerCallSompi, b.maxPerCallSompi);
  const d = minDefined(a.dailyLimitSompi, b.dailyLimitSompi);
  if (m !== undefined) out.maxPerCallSompi = m;
  if (d !== undefined) out.dailyLimitSompi = d;
  return out;
}

/** Look up the operator caps for an agent by its candidate identifiers (first match wins), falling back to default. */
export function lookupAgentCaps(config: AgentCapsConfig, ids: readonly string[]): AgentCapEntry | null {
  for (const id of ids) {
    const hit = config.agents.get(id);
    if (hit) return hit;
  }
  return config.defaultCaps;
}

export interface EffectiveCap {
  sompi: bigint | null;
  source: CapSource;
}

/** Stricter of local and server caps. */
export function stricterCap(local: bigint | undefined, server: bigint | undefined): EffectiveCap {
  if (local !== undefined && server !== undefined) {
    return local <= server ? { sompi: local, source: "local" } : { sompi: server, source: "server" };
  }
  if (local !== undefined) return { sompi: local, source: "local" };
  if (server !== undefined) return { sompi: server, source: "server" };
  return { sompi: null, source: "none" };
}

function sompiField(rec: Record<string, unknown>, name: string, required: boolean): bigint | null {
  const v = rec[name];
  if (v === undefined) {
    if (required) throw new PolicyError(`Server agent budget response missing ${name}`);
    return null;
  }
  if (typeof v === "number" && Number.isSafeInteger(v) && v >= 0) return BigInt(v);
  if (typeof v === "string" && /^[0-9]+$/.test(v)) return BigInt(v);
  throw new PolicyError(`Server agent budget response has invalid ${name}`);
}

/**
 * Find this agent's budget key in a GET /api/agent-budgets/keys response ({ keys: [...] }).
 * Matches on key_prefix. Fails closed when the shape is invalid.
 */
export function parseServerAgentBudgetList(body: unknown, keyPrefix: string): ServerAgentBudgetLimits | null {
  if (typeof body !== "object" || body === null || !Array.isArray((body as Record<string, unknown>).keys)) {
    throw new PolicyError("Server agent budget response has invalid shape");
  }
  const keys = (body as Record<string, unknown>).keys as unknown[];
  for (const item of keys) {
    if (typeof item !== "object" || item === null) continue;
    const rec = item as Record<string, unknown>;
    if (rec.key_prefix !== keyPrefix) continue;
    return {
      keyPrefix,
      status: typeof rec.status === "string" ? rec.status : "unknown",
      maxPerCallSompi: sompiField(rec, "max_per_call_sompi", true)!,
      dailyLimitSompi: sompiField(rec, "daily_limit_sompi", true)!,
      totalLimitSompi: sompiField(rec, "total_limit_sompi", false),
      spentTodaySompi: sompiField(rec, "spent_today_sompi", false) ?? 0n,
      spentTotalSompi: sompiField(rec, "spent_total_sompi", false),
    };
  }
  return null;
}

/** Keep the smaller known cap. -1n marks a learned field whose limit is not yet known. */
export function tighterServerCap(a: bigint, b: bigint): bigint {
  if (a < 0n) return b;
  if (b < 0n) return a;
  return a < b ? a : b;
}

/** Merge server limits so caps only ever tighten. */
export function mergeServerLimits(
  previous: ServerAgentBudgetLimits | null,
  next: ServerAgentBudgetLimits,
): ServerAgentBudgetLimits {
  if (previous === null) return next;
  let total = next.totalLimitSompi;
  if (previous.totalLimitSompi !== null && next.totalLimitSompi !== null) {
    total = previous.totalLimitSompi < next.totalLimitSompi ? previous.totalLimitSompi : next.totalLimitSompi;
  } else if (previous.totalLimitSompi !== null) {
    total = previous.totalLimitSompi;
  }
  return {
    ...next,
    maxPerCallSompi: tighterServerCap(previous.maxPerCallSompi, next.maxPerCallSompi),
    dailyLimitSompi: tighterServerCap(previous.dailyLimitSompi, next.dailyLimitSompi),
    totalLimitSompi: total,
  };
}

/** Parse a future self limits response for the active agent budget key. Throws on malformed limits. */
export function parseServerAgentSelfLimits(body: unknown, keyPrefix: string): ServerAgentBudgetLimits {
  const found = parseServerAgentBudgetList({ keys: [body] }, keyPrefix);
  if (found === null) throw new PolicyError("Server agent budget response does not match the active agent budget key");
  return found;
}

/**
 * Learn server limits from a gateway rejection of an agent budget key call.
 * per_call_limit_exceeded carries max_per_call_sompi; daily_limit_exceeded carries daily_limit_sompi and spent_today_sompi.
 * Throws on malformed limits. Learned caps only tighten.
 */
export function learnServerLimitsFromRejection(
  body: unknown,
  keyPrefix: string,
  previous: ServerAgentBudgetLimits | null,
): ServerAgentBudgetLimits | null {
  if (typeof body !== "object" || body === null || Array.isArray(body)) return previous;
  const outer = body as Record<string, unknown>;
  const rec =
    typeof outer.detail === "object" && outer.detail !== null ? (outer.detail as Record<string, unknown>) : outer;
  const code = rec.code ?? rec.error;
  if (
    code !== "per_call_limit_exceeded" &&
    code !== "daily_limit_exceeded" &&
    code !== "total_limit_exceeded"
  ) {
    return previous;
  }
  const max = sompiField(rec, "max_per_call_sompi", code === "per_call_limit_exceeded");
  const daily = sompiField(rec, "daily_limit_sompi", code === "daily_limit_exceeded");
  const total = sompiField(rec, "total_limit_sompi", code === "total_limit_exceeded");
  const spentToday = sompiField(rec, "spent_today_sompi", false);
  const spentTotal = sompiField(rec, "spent_total_sompi", false);
  return mergeServerLimits(previous, {
    keyPrefix,
    status: previous?.status ?? "active",
    maxPerCallSompi: max ?? -1n,
    dailyLimitSompi: daily ?? -1n,
    totalLimitSompi: total,
    spentTodaySompi: spentToday ?? previous?.spentTodaySompi ?? 0n,
    spentTotalSompi: spentTotal ?? previous?.spentTotalSompi ?? null,
  });
}

export const HEADER_PREPAID_RECEIPT = "X-KasGate-Prepaid-Receipt";

// Gateway refusals issued by _pay_with_agent_key before any debit. These responses carry no prepaid receipt.
const PRE_DEBIT_AGENT_REFUSALS: ReadonlyMap<string, number> = new Map([
  ["invalid_agent_key", 401],
  ["agent_key_revoked", 401],
  ["agent_key_expired", 401],
  ["endpoint_not_allowed", 403],
  ["per_call_limit_exceeded", 403],
  ["daily_limit_exceeded", 403],
  ["total_limit_exceeded", 403],
  ["insufficient_prepaid_balance", 403],
  ["bad_request", 400],
  ["payload_too_large", 413],
]);

export type AgentBudgetSettlement = "gateway_refused" | "refunded" | "debited_or_unknown";

/**
 * Decide whether an agent budget key response was not charged.
 * The gateway debits before calling upstream and adds X-KasGate-Prepaid-Receipt to every post debit response,
 * including upstream 4xx (status "debited"). Only upstream failures and 5xx are refunded.
 */
export function classifyAgentBudgetSettlement(
  status: number,
  receiptHeader: string | null,
  body: unknown,
): AgentBudgetSettlement {
  if (receiptHeader !== null) {
    try {
      const value = receiptHeader.trim();
      if (
        value.length === 0 ||
        value.length > 65536 ||
        value.length % 4 !== 0 ||
        !/^[A-Za-z0-9+/]+={0,2}$/.test(value)
      ) {
        return "debited_or_unknown";
      }
      const decoded = new TextDecoder("utf-8", { fatal: true }).decode(Buffer.from(value, "base64"));
      const parsed: unknown = JSON.parse(decoded);
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return "debited_or_unknown";
      const rec = parsed as Record<string, unknown>;
      if (
        rec.status === "refunded" &&
        typeof rec.debitId === "string" &&
        rec.debitId.length > 0 &&
        typeof rec.nonce === "string" &&
        rec.nonce.length > 0 &&
        typeof rec.amountSompi === "string" &&
        /^[0-9]+$/.test(rec.amountSompi) &&
        typeof rec.balanceSompi === "string" &&
        /^-?[0-9]+$/.test(rec.balanceSompi) &&
        (rec.chargedSompi === undefined || rec.chargedSompi === null || rec.chargedSompi === "0")
      ) {
        return "refunded";
      }
    } catch {
      return "debited_or_unknown";
    }
    return "debited_or_unknown";
  }
  if (status >= 400 && status < 500 && typeof body === "object" && body !== null && !Array.isArray(body)) {
    const rec = body as Record<string, unknown>;
    const code = rec.code ?? rec.error;
    if (typeof code === "string" && PRE_DEBIT_AGENT_REFUSALS.get(code) === status) {
      if (code === "bad_request" || code === "payload_too_large") {
        if (rec.error === code) return "gateway_refused";
      } else if (rec.error === code && rec.code === code) {
        return "gateway_refused";
      }
    }
  }
  return "debited_or_unknown";
}

export function kasOf(sompi: bigint | null): string | null {
  return sompi === null ? null : sompiToKas(sompi);
}

export { parseStrictEnvKasCap };

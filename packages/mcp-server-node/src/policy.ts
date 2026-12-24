/** Fail-closed Agent Wallet policy resolution and enforcement. */

import { kasToSompi, sompiToKas } from "./sompi.js";
import {
  DEFAULT_DAILY_CAP_KAS,
  DEFAULT_MAX_PER_PAYMENT_KAS,
  type AllowlistMode,
  type PolicyEvaluation,
  type SpendHeadroom,
  type WalletPolicy,
} from "./types.js";
import { validateSlug } from "./validation.js";

export class PolicyError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "PolicyError";
  }
}

export type DailyCapWindow = "rolling24h" | "utc_day";

export interface ParsedPolicy {
  raw: WalletPolicy;
  maxPerPaymentSompi: bigint;
  dailyCapSompi: bigint;
  dailyCapWindow: DailyCapWindow;
  allowlistMode: AllowlistMode;
  allowedSlugs: ReadonlySet<string>;
}

export function defaultPolicy(): WalletPolicy {
  return {
    maxPerPaymentKas: DEFAULT_MAX_PER_PAYMENT_KAS,
    dailyCapKas: DEFAULT_DAILY_CAP_KAS,
    allowlistMode: "open",
    allowedSlugs: [],
  };
}

export function parseAllowlistSlugs(input: string | readonly string[] | undefined): string[] {
  if (input === undefined) return [];
  const rawItems =
    typeof input === "string"
      ? input
          .split(",")
          .map((s) => s.trim())
          .filter((s) => s.length > 0)
      : [...input];

  const deduped = new Set<string>();
  for (const item of rawItems) {
    deduped.add(validateSlug(item.toLowerCase()));
  }
  return [...deduped];
}

export function parseAllowlistMode(value: unknown): AllowlistMode {
  if (value === undefined || value === null || value === "") {
    return "open";
  }
  if (value === "open" || value === "strict") {
    return value;
  }
  throw new PolicyError(`Invalid allowlistMode ${JSON.stringify(value)}; expected "open" or "strict"`);
}

/**
 * Validate and compile a WalletPolicy into exact BigInt sompi caps.
 * Fails closed on any non-positive, NaN, Infinity, or malformed cap value.
 */
export function compilePolicy(policy: WalletPolicy): ParsedPolicy {
  let maxPerPaymentSompi: bigint;
  let dailyCapSompi: bigint;
  try {
    maxPerPaymentSompi = kasToSompi(policy.maxPerPaymentKas, { allowZero: false });
  } catch (err) {
    throw new PolicyError(
      `Invalid maxPerPaymentKas (${JSON.stringify(policy.maxPerPaymentKas)}): ${err instanceof Error ? err.message : String(err)}`,
    );
  }
  try {
    dailyCapSompi = kasToSompi(policy.dailyCapKas, { allowZero: false });
  } catch (err) {
    throw new PolicyError(
      `Invalid dailyCapKas (${JSON.stringify(policy.dailyCapKas)}): ${err instanceof Error ? err.message : String(err)}`,
    );
  }
  const allowlistMode = parseAllowlistMode(policy.allowlistMode);
  const allowedList = parseAllowlistSlugs(policy.allowedSlugs);
  const normalized: WalletPolicy = {
    maxPerPaymentKas: sompiToKas(maxPerPaymentSompi),
    dailyCapKas: sompiToKas(dailyCapSompi),
    allowlistMode,
    allowedSlugs: allowedList,
  };
  return {
    raw: normalized,
    maxPerPaymentSompi,
    dailyCapSompi,
    dailyCapWindow: "rolling24h",
    allowlistMode,
    allowedSlugs: new Set(allowedList),
  };
}

/**
 * Merge local wallet policy with optional environment variable overrides.
 * Environment overrides allow operators to tighten or configure caps without exposing any MCP mutation tool.
 */
/**
 * Strictly parse an optional KAS cap environment variable into exact BigInt sompi.
 * Fails closed whenever the variable is defined with an empty, whitespace, NaN, negative,
 * zero, non-finite, or malformed value.
 */
export function parseStrictEnvKasCap(raw: string | undefined, envName: string): bigint | undefined {
  if (raw === undefined) {
    return undefined;
  }
  const trimmed = raw.trim();
  if (trimmed === "") {
    throw new PolicyError(`Invalid ${envName}: must be a positive KAS decimal amount (got empty string)`);
  }
  try {
    return kasToSompi(trimmed, { allowZero: false });
  } catch (err) {
    throw new PolicyError(
      `Invalid ${envName} (${JSON.stringify(raw)}): ${err instanceof Error ? err.message : String(err)}`,
    );
  }
}

export function resolveEffectivePolicy(
  basePolicy: WalletPolicy,
  env: NodeJS.ProcessEnv = process.env,
): ParsedPolicy {
  const maxPerCallEnv = parseStrictEnvKasCap(env.KASGATE_MAX_PER_CALL_KAS, "KASGATE_MAX_PER_CALL_KAS");
  const maxPerPaymentEnv =
    env.KASGATE_MAX_PER_PAYMENT_KAS !== undefined && env.KASGATE_MAX_PER_PAYMENT_KAS.trim() !== ""
      ? parseStrictEnvKasCap(env.KASGATE_MAX_PER_PAYMENT_KAS, "KASGATE_MAX_PER_PAYMENT_KAS")
      : undefined;

  let resolvedMaxPerPaymentKas = basePolicy.maxPerPaymentKas;
  if (maxPerCallEnv !== undefined && maxPerPaymentEnv !== undefined) {
    resolvedMaxPerPaymentKas = sompiToKas(maxPerCallEnv < maxPerPaymentEnv ? maxPerCallEnv : maxPerPaymentEnv);
  } else if (maxPerCallEnv !== undefined) {
    resolvedMaxPerPaymentKas = sompiToKas(maxPerCallEnv);
  } else if (maxPerPaymentEnv !== undefined) {
    resolvedMaxPerPaymentKas = sompiToKas(maxPerPaymentEnv);
  }

  const dailyLimitEnv = parseStrictEnvKasCap(env.KASGATE_DAILY_LIMIT_KAS, "KASGATE_DAILY_LIMIT_KAS");
  const dailyCapEnv =
    env.KASGATE_DAILY_CAP_KAS !== undefined && env.KASGATE_DAILY_CAP_KAS.trim() !== ""
      ? parseStrictEnvKasCap(env.KASGATE_DAILY_CAP_KAS, "KASGATE_DAILY_CAP_KAS")
      : undefined;

  let resolvedDailyCapKas = basePolicy.dailyCapKas;
  let dailyCapWindow: DailyCapWindow = "rolling24h";
  if (dailyLimitEnv !== undefined && dailyCapEnv !== undefined) {
    resolvedDailyCapKas = sompiToKas(dailyLimitEnv < dailyCapEnv ? dailyLimitEnv : dailyCapEnv);
    dailyCapWindow = "utc_day";
  } else if (dailyLimitEnv !== undefined) {
    resolvedDailyCapKas = sompiToKas(dailyLimitEnv);
    dailyCapWindow = "utc_day";
  } else if (dailyCapEnv !== undefined) {
    resolvedDailyCapKas = sompiToKas(dailyCapEnv);
  }

  const merged: WalletPolicy = {
    maxPerPaymentKas: resolvedMaxPerPaymentKas,
    dailyCapKas: resolvedDailyCapKas,
    allowlistMode:
      env.KASGATE_ALLOWLIST_MODE !== undefined && env.KASGATE_ALLOWLIST_MODE.trim() !== ""
        ? parseAllowlistMode(env.KASGATE_ALLOWLIST_MODE.trim())
        : basePolicy.allowlistMode,
    allowedSlugs:
      env.KASGATE_ALLOWED_SLUGS !== undefined
        ? parseAllowlistSlugs(env.KASGATE_ALLOWED_SLUGS)
        : [...basePolicy.allowedSlugs],
  };
  const compiled = compilePolicy(merged);
  return {
    ...compiled,
    dailyCapWindow,
  };
}

export function isSlugAllowed(slug: string, policy: ParsedPolicy): boolean {
  const cleanSlug = validateSlug(slug);
  if (policy.allowlistMode === "strict" || policy.allowedSlugs.size > 0) {
    return policy.allowedSlugs.has(cleanSlug);
  }
  return true;
}

export function evaluatePolicy(input: {
  slug: string;
  amountSompi: bigint;
  policy: ParsedPolicy;
  dailyUsedSompi: bigint;
}): PolicyEvaluation {
  const reasons: string[] = [];
  const allowedByAllowlist = isSlugAllowed(input.slug, input.policy);
  if (!allowedByAllowlist) {
    reasons.push(
      `Endpoint "${input.slug}" is not in the approved seller allowlist (mode=${input.policy.allowlistMode})`,
    );
  }

  const withinPerPaymentCap = input.amountSompi <= input.policy.maxPerPaymentSompi;
  if (!withinPerPaymentCap) {
    reasons.push(
      `max_per_call cap exceeded: quoted price ${sompiToKas(input.amountSompi)} KAS (${input.amountSompi} sompi) exceeds per-payment cap of ${input.policy.raw.maxPerPaymentKas} KAS`,
    );
  }

  const projectedDaily = input.dailyUsedSompi + input.amountSompi;
  const withinDailyCap = projectedDaily <= input.policy.dailyCapSompi;
  if (!withinDailyCap) {
    const remaining =
      input.policy.dailyCapSompi > input.dailyUsedSompi
        ? input.policy.dailyCapSompi - input.dailyUsedSompi
        : 0n;
    const windowLabel = input.policy.dailyCapWindow === "utc_day" ? "UTC daily" : "24h daily";
    reasons.push(
      `daily_limit cap exceeded: quoted price ${sompiToKas(input.amountSompi)} KAS exceeds remaining ${windowLabel} cap of ${sompiToKas(remaining)} KAS (used ${sompiToKas(input.dailyUsedSompi)} / ${input.policy.raw.dailyCapKas} KAS)`,
    );
  }

  return {
    allowed: allowedByAllowlist && withinPerPaymentCap && withinDailyCap,
    withinPerPaymentCap,
    withinDailyCap,
    allowedByAllowlist,
    reasons,
  };
}

export function computeSpendHeadroom(
  policy: ParsedPolicy,
  dailyUsedSompi: bigint,
  txCount24h: number,
): SpendHeadroom {
  const remaining = policy.dailyCapSompi > dailyUsedSompi ? policy.dailyCapSompi - dailyUsedSompi : 0n;
  return {
    dailyUsedSompi: dailyUsedSompi.toString(),
    dailyUsedKas: sompiToKas(dailyUsedSompi),
    dailyRemainingSompi: remaining.toString(),
    dailyRemainingKas: sompiToKas(remaining),
    dailyCapSompi: policy.dailyCapSompi.toString(),
    dailyCapKas: policy.raw.dailyCapKas,
    maxPerPaymentSompi: policy.maxPerPaymentSompi.toString(),
    maxPerPaymentKas: policy.raw.maxPerPaymentKas,
    txCount24h,
  };
}

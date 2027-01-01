/** KasGate HTTP 402 / MPP Agent Wallet client with real L1 & Prepaid execution and fail-closed policy enforcement. */

import { createHash, randomBytes, randomUUID } from "node:crypto";
import path from "node:path";
import {
  AgentKeyError,
  AgentKeyExpiredError,
  AgentKeyRevokedError,
  buildAgentKeyPublicSummary,
  HEADER_AGENT_ATTESTATION,
  HEADER_AGENT_SIG,
  loadRevokedAgentKeyIds,
  signAgentProvenance,
  verifyAgentAttestation,
} from "./agent-keys.js";
import {
  CovenantVaultStore,
  parseNonNegativeBigInt,
  parsePositiveBigIntSompi,
  type VaultCloseOutput,
  type VaultClosePath,
  type VaultPublicStatus,
} from "./covenant-vault.js";
import { buildAgentLedgerSummary, EarnLedger } from "./earn-ledger.js";
import { scriptPublicKeyForAddress, type KaspaAgentKey } from "./crypto.js";
import {
  feerateFromEstimate,
  minFeerateSompiPerGram,
  parseRestUtxos,
  planKaspaPaymentTx,
  signPlannedKaspaTx,
  type KaspaPaymentOutput,
} from "./kaspa-tx.js";
import {
  computeSpendHeadroom,
  evaluatePolicy,
  isSlugAllowed,
  parseAllowlistMode,
  parseStrictEnvKasCap,
  PolicyError,
  type ParsedPolicy,
} from "./policy.js";
import {
  buildMppAuthorizationHeader,
  buildPrepaidDebitMessage,
  buildX402SignatureHeader,
  parse402Challenges,
  parsePaymentReceipt,
  ProtocolError,
} from "./protocol.js";
import { kasToSompi, parseSompiString, sompiToKas } from "./sompi.js";
import { InvoicePayments } from "./invoice-payments.js";
import {
  agentBudgetKeyHash,
  agentBudgetKeyPrefix,
  learnServerLimitsFromRejection,
  loadAgentCapsConfig,
  lookupAgentCaps,
  stricterCap,
  classifyAgentBudgetSettlement,
  mergeServerLimits,
  parseServerAgentSelfLimits,
  HEADER_PREPAID_RECEIPT,
  type AgentCapsConfig,
  type CapSource,
  type ServerAgentBudgetLimits,
} from "./agent-caps.js";
import type { SpendLedger } from "./storage.js";
import type { SpendLedgerEntry } from "./types.js";
import {
  NETWORK_CONFIG,
  type DirectoryEntry,
  type FundAndPayOptions,
  type FundAndPayResult,
  type HttpMethod,
  type NetworkName,
  type PaidCallResult,
  type Parsed402Challenges,
  type PaymentRail,
  type QuoteResult,
  type AgentDelegationAttestation,
  type AgentLedgerSummaryResult,
  type WalletStatusResult,
} from "./types.js";
import {
  buildEndpointUrl,
  HEADER_AGENT_BUDGET_KEY,
  sanitizeRequestHeaders,
  validateAgentBudgetKey,
  validateGatewayUrl,
  validateHttpMethod,
  validateSlug,
  validateSubpath,
} from "./validation.js";

export type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

export class PaymentRejectedError extends Error {
  readonly status: number;
  readonly body: unknown;
  constructor(status: number, body: unknown, message?: string) {
    super(message ?? `Payment rejected by gateway with HTTP ${status}`);
    this.name = "PaymentRejectedError";
    this.status = status;
    this.body = body;
  }
}

export interface PaymentSettlementInput {
  slug: string;
  url: string;
  method: HttpMethod;
  bodyText: string | undefined;
  challenges: Parsed402Challenges;
  selectedRail: PaymentRail;
  key: KaspaAgentKey;
}

/** Ledger hooks handed to settlement so an L1 spend is persisted before the transaction is broadcast. */
export interface L1ReservationHooks {
  /** Persist the L1 spend reservation (called after the pre-sign cap check, before broadcast). */
  reserve: (amountSompi: bigint, rail: PaymentRail) => string;
  /** Release the reservation only if building or broadcasting failed before a txid was broadcast. */
  releaseOnBroadcastFailure: () => void;
}

export interface PaymentSettlementHeaders {
  rail: PaymentRail;
  headers: Record<string, string>;
  txid?: string | null;
  reference?: string | null;
  /** Ledger reservation id when the spend was already reserved before broadcast (L1 rails). */
  reservationId?: string | null;
  /** Exact total spent in sompi (including L1 miner fee if applicable). Defaults to rail's quoted amount. */
  totalSpentSompi?: bigint;
}

export type PaymentSettlementProvider = (
  input: PaymentSettlementInput,
) => Promise<PaymentSettlementHeaders>;

export interface AgentKeyRuntimeContext {
  agentKeyId: string;
  label: string;
  attestation: AgentDelegationAttestation;
  revocationListPath?: string;
  now?: () => number;
}

export interface KasGateAgentClientOptions {
  key: KaspaAgentKey;
  policy: ParsedPolicy;
  ledger: SpendLedger;
  earnLedger?: EarnLedger;
  vaultStore?: CovenantVaultStore;
  agentKey?: AgentKeyRuntimeContext | null;
  /** Optional scoped KasGate agent budget key (kgb_...) forwarded via X-KasGate-Agent-Key on /p/{slug} calls. */
  agentBudgetKey?: string;
  gatewayUrl?: string;
  kaspaApiUrl?: string;
  fetch?: FetchLike;
  /** Optional transport for external x402 invoice requests (defaults to DNS pinned public HTTPS). */
  invoiceExternalFetch?: FetchLike;
  paymentProvider?: PaymentSettlementProvider;
  /** Environment used to load operator per agent caps (defaults to process.env). */
  env?: NodeJS.ProcessEnv;
  /**
   * Hook for a future gateway endpoint that returns the limits of the active agent budget key itself.
   * Unset by default. The returned value must have the same shape as one serialized agent budget key.
   * Malformed limits block payments.
   */
  agentBudgetSelfLimitsLookup?: () => Promise<unknown>;
  /** Optional preloaded per agent caps config (overrides env loading). */
  agentCaps?: AgentCapsConfig;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function sha256Hex(bodyText: string | undefined): string {
  const bytes = bodyText === undefined ? Buffer.alloc(0) : Buffer.from(bodyText, "utf8");
  return createHash("sha256").update(bytes).digest("hex");
}

/** Select the preferred rail from parsed 402 challenges and return its exact quoted amount & network. */
export function selectPaymentRail(challenges: Parsed402Challenges): {
  rail: PaymentRail;
  amountSompi: bigint;
  network: string;
} {
  if (challenges.mppSession) {
    return {
      rail: "mpp-session",
      amountSompi: challenges.mppSession.amountSompi,
      network: challenges.mppSession.network,
    };
  }
  if (challenges.mppCharge) {
    return {
      rail: "mpp-charge",
      amountSompi: challenges.mppCharge.amountSompi,
      network: challenges.mppCharge.network,
    };
  }
  if (challenges.x402) {
    return {
      rail: "x402",
      amountSompi: challenges.x402.amountSompi,
      network: challenges.x402.network,
    };
  }
  throw new ProtocolError("No supported Kaspa payment rail was advertised in the HTTP 402 response");
}

const AGENT_BUDGET_NO_LOCAL_CAPS_REASON =
  "agent budget key payments are disabled because no explicit local spend cap is configured; set KASGATE_AGENT_CAPS, KASGATE_AGENT_CAPS_FILE, KASGATE_MAX_PER_CALL_KAS, KASGATE_MAX_PER_PAYMENT_KAS, KASGATE_DAILY_LIMIT_KAS, or KASGATE_DAILY_CAP_KAS to enable them";

export class KasGateAgentClient {
  readonly key: KaspaAgentKey;
  readonly policy: ParsedPolicy;
  readonly ledger: SpendLedger;
  readonly earnLedger: EarnLedger;
  readonly vaultStore: CovenantVaultStore;
  readonly agentKey: AgentKeyRuntimeContext | null;
  readonly network: NetworkName;
  readonly gatewayUrl: string;
  readonly kaspaApiUrl: string;
  readonly #fetch: FetchLike;
  readonly #customPaymentProvider: PaymentSettlementProvider | null;
  readonly #agentBudgetKey: string | null;
  readonly #agentCaps: AgentCapsConfig;
  readonly #explicitGlobalCaps: boolean;
  #serverLimits: ServerAgentBudgetLimits | null = null;
  #serverLimitsDay: string | null = null;
  #serverLimitsError: string | null = null;
  readonly #agentBudgetSelfLimitsLookup: (() => Promise<unknown>) | null;

  readonly #env: NodeJS.ProcessEnv;
  readonly #preloadedAgentCaps: boolean;
  readonly #invoiceExternalFetch: FetchLike | null;
  #invoicePayments: InvoicePayments | null = null;

  constructor(options: KasGateAgentClientOptions) {
    this.#env = options.env ?? process.env;
    this.#preloadedAgentCaps = options.agentCaps !== undefined;
    this.#invoiceExternalFetch = options.invoiceExternalFetch ?? null;
    this.key = options.key;
    this.policy = options.policy;
    this.ledger = options.ledger;
    this.earnLedger =
      options.earnLedger ??
      new EarnLedger(path.join(path.dirname(options.ledger.filePath), "earn-ledger.json"));
    this.vaultStore =
      options.vaultStore ??
      new CovenantVaultStore(path.join(path.dirname(options.ledger.filePath), "covenant-vaults.json"));
    this.agentKey = options.agentKey ?? null;
    this.network = options.key.network;
    const netCfg = NETWORK_CONFIG[this.network];
    this.gatewayUrl = validateGatewayUrl(options.gatewayUrl ?? netCfg.defaultGatewayUrl);
    this.kaspaApiUrl = validateGatewayUrl(options.kaspaApiUrl ?? netCfg.kaspaApiUrl);
    this.#fetch = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
    this.#customPaymentProvider = options.paymentProvider ?? null;
    this.#agentBudgetKey =
      options.agentBudgetKey !== undefined ? validateAgentBudgetKey(options.agentBudgetKey) : null;
    this.#agentBudgetSelfLimitsLookup = options.agentBudgetSelfLimitsLookup ?? null;
    const env = options.env ?? process.env;
    this.#agentCaps = options.agentCaps ?? loadAgentCapsConfig(env, options.ledger.filePath);
    // The two alias variables are ignored by resolveEffectivePolicy when blank, so blank values do not count.
    this.#explicitGlobalCaps =
      env.KASGATE_MAX_PER_CALL_KAS !== undefined ||
      env.KASGATE_DAILY_LIMIT_KAS !== undefined ||
      Boolean(env.KASGATE_MAX_PER_PAYMENT_KAS?.trim()) ||
      Boolean(env.KASGATE_DAILY_CAP_KAS?.trim());
  }

  /** Tokens that must be redacted from logs and outputs (private key + optional scoped budget key). */
  redactionTokens(): string[] {
    const tokens = [...this.key.redactionTokens()];
    if (this.#agentBudgetKey !== null) {
      tokens.push(this.#agentBudgetKey);
    }
    return tokens;
  }

  /** Fail closed if running with an agent sub-key that is revoked, expired, or has an invalid attestation. */
  private assertAgentKeyActive(): void {
    if (this.agentKey === null) return;
    if (this.key.publicKeyHex !== this.agentKey.attestation.agentPubkey) {
      throw new AgentKeyError("Loaded signing key does not match active agent sub-key attestation");
    }
    const nowMs = this.agentKey.now ? this.agentKey.now() : Date.now();
    const revokedIds = this.agentKey.revocationListPath
      ? loadRevokedAgentKeyIds(this.agentKey.revocationListPath)
      : undefined;
    const verified = verifyAgentAttestation(this.agentKey.attestation, {
      expectedNetwork: this.network,
      nowMs,
      revokedIds,
    });
    if (!verified.valid) {
      if (verified.code === "revoked") {
        throw new AgentKeyRevokedError(this.agentKey.agentKeyId);
      }
      if (verified.code === "expired") {
        throw new AgentKeyExpiredError(this.agentKey.agentKeyId, this.agentKey.attestation.expiresAt);
      }
      throw new AgentKeyError(`Agent sub-key attestation rejected: ${verified.reason}`);
    }
  }

  private usageFilter(): { agentKeyId?: string } | undefined {
    return this.agentKey ? { agentKeyId: this.agentKey.agentKeyId } : undefined;
  }

  private getDailyUsage(): { usedSompi: bigint; txCount: number } {
    if (this.policy.dailyCapWindow === "utc_day") {
      const utc = this.ledger.getUsageUtcDay(this.usageFilter());
      return { usedSompi: utc.usedSompi, txCount: utc.txCount };
    }
    return this.ledger.getUsage24h(this.usageFilter());
  }

  /** Fetch wrapper that disables HTTP redirects, rejects 3xx fail-closed, and attaches X-KasGate-Agent-Key on /p/{slug} calls. */
  private async safeFetch(
    url: string,
    init?: RequestInit,
    opts?: { attachAgentBudgetKey?: boolean },
  ): Promise<Response> {
    let nextInit = init;
    // The agent budget key is a payment credential: attach it only on the request that is meant to pay,
    // never on unpaid probes or quotes (the gateway debits the key on the first request that carries it).
    if (this.#agentBudgetKey !== null && opts?.attachAgentBudgetKey !== false) {
      const parsed = new URL(url);
      if (parsed.origin === new URL(this.gatewayUrl).origin && parsed.pathname.startsWith("/p/")) {
        const headers = new Headers(init?.headers);
        headers.set(HEADER_AGENT_BUDGET_KEY, this.#agentBudgetKey);
        nextInit = { ...init, headers };
      }
    }
    const response = await this.#fetch(url, {
      ...nextInit,
      redirect: "error",
    });
    if (response.status >= 300 && response.status < 400) {
      throw new ProtocolError(
        `Unexpected HTTP ${response.status} redirect from ${new URL(url).origin}: redirects are disabled`,
      );
    }
    return response;
  }

  async listDirectory(params?: { search?: string; category?: string }): Promise<DirectoryEntry[]> {
    const response = await this.safeFetch(`${this.gatewayUrl}/v1/directory`, {
      method: "GET",
      headers: { Accept: "application/json" },
    });
    if (!response.ok) {
      throw new Error(`Directory request failed with HTTP ${response.status}`);
    }
    const payload = (await response.json()) as unknown;
    const rawItems: unknown[] = Array.isArray(payload)
      ? payload
      : isRecord(payload) && Array.isArray(payload.items)
        ? payload.items
        : isRecord(payload) && Array.isArray(payload.endpoints)
          ? payload.endpoints
          : [];

    let entries: DirectoryEntry[] = [];
    for (const item of rawItems) {
      if (!isRecord(item) || typeof item.slug !== "string") continue;
      const slug = item.slug.trim();
      const priceSompi =
        typeof item.price_sompi === "number" || typeof item.price_sompi === "string"
          ? String(item.price_sompi)
          : null;
      const priceKas =
        typeof item.price_kas === "string"
          ? item.price_kas
          : priceSompi && /^[0-9]+$/.test(priceSompi)
            ? sompiToKas(BigInt(priceSompi))
            : null;
      const methods = Array.isArray(item.methods)
        ? item.methods.filter((m): m is string => typeof m === "string")
        : ["GET"];
      entries.push({
        slug,
        title: typeof item.name === "string" ? item.name : typeof item.title === "string" ? item.title : slug,
        description: typeof item.description === "string" ? item.description : null,
        category: typeof item.category === "string" ? item.category : null,
        priceKas,
        priceSompi,
        methods,
        network: typeof item.network === "string" ? item.network : NETWORK_CONFIG[this.network].caip,
        paidUrl: typeof item.paid_url === "string" ? item.paid_url : `${this.gatewayUrl}/p/${slug}`,
        input_schema: isRecord(item.input_schema) ? item.input_schema : null,
        example_url: typeof item.example_url === "string" ? item.example_url : null,
        pay_to_mode: typeof item.pay_to_mode === "string" ? item.pay_to_mode : null,
      });
    }

    if (params?.category && params.category.trim() !== "") {
      const wantCat = params.category.trim().toLowerCase();
      entries = entries.filter((e) => e.category?.toLowerCase() === wantCat);
    }
    if (params?.search && params.search.trim() !== "") {
      const q = params.search.trim().toLowerCase();
      entries = entries.filter(
        (e) =>
          e.slug.toLowerCase().includes(q) ||
          e.title.toLowerCase().includes(q) ||
          (e.description?.toLowerCase().includes(q) ?? false),
      );
    }
    return entries;
  }

  async quoteEndpoint(params: {
    slug: string;
    subpath?: string;
    method?: HttpMethod;
  }): Promise<QuoteResult> {
    const slug = validateSlug(params.slug);
    const subpath = validateSubpath(params.subpath);
    const method = validateHttpMethod(params.method);
    const url = buildEndpointUrl(this.gatewayUrl, slug, subpath);

    const response = await this.safeFetch(
      url,
      {
        method,
        headers: { Accept: "application/json" },
      },
      { attachAgentBudgetKey: false },
    );

    const usage = this.getDailyUsage();
    const headroom = computeSpendHeadroom(this.policy, usage.usedSompi, usage.txCount);

    if (response.status !== 402) {
      const allowedByAllowlist = isSlugAllowed(slug, this.policy);
      return {
        slug,
        subpath,
        url,
        status: response.status,
        paymentRequired: false,
        priceSompi: "0",
        priceKas: "0",
        network: NETWORK_CONFIG[this.network].caip,
        recipient: null,
        availableRails: [],
        policy: {
          allowed: allowedByAllowlist,
          withinPerPaymentCap: true,
          withinDailyCap: true,
          allowedByAllowlist,
          reasons: allowedByAllowlist
            ? []
            : [`Endpoint "${slug}" is not in the approved seller allowlist (mode=${this.policy.allowlistMode})`],
        },
        spendHeadroom: headroom,
      };
    }

    let bodyJson: unknown;
    try {
      bodyJson = await response.clone().json();
    } catch {
      bodyJson = undefined;
    }

    const challenges = parse402Challenges(response.headers, bodyJson);
    const selected = selectPaymentRail(challenges);
    const policyEval = evaluatePolicy({
      slug,
      amountSompi: selected.amountSompi,
      policy: this.policy,
      dailyUsedSompi: usage.usedSompi,
    });

    return {
      slug,
      subpath,
      url,
      status: 402,
      paymentRequired: true,
      priceSompi: selected.amountSompi.toString(),
      priceKas: sompiToKas(selected.amountSompi),
      network: selected.network,
      recipient: challenges.recipient,
      availableRails: challenges.availableRails,
      policy: policyEval,
      spendHeadroom: headroom,
    };
  }

  private buildPricePinHeaders(params: {
    expectedPriceSompi?: number | bigint;
    maxDriftBps?: number;
    maxPriceSompi?: number | bigint;
  }): Record<string, string> {
    const out: Record<string, string> = {};
    const parsePositive = (value: number | bigint, label: string): string => {
      if (typeof value === "bigint") {
        if (value <= 0n) throw new PolicyError(`${label} must be a positive integer`);
        return value.toString();
      }
      if (typeof value !== "number" || !Number.isFinite(value) || !Number.isSafeInteger(value) || value <= 0) {
        throw new PolicyError(`${label} must be a positive integer`);
      }
      return String(value);
    };
    if (params.expectedPriceSompi !== undefined) {
      out["X-KasGate-Expected-Price-Sompi"] = parsePositive(params.expectedPriceSompi, "expectedPriceSompi");
    }
    if (params.maxDriftBps !== undefined) {
      if (
        typeof params.maxDriftBps !== "number" ||
        !Number.isFinite(params.maxDriftBps) ||
        !Number.isSafeInteger(params.maxDriftBps) ||
        params.maxDriftBps < 0 ||
        params.maxDriftBps > 100_000
      ) {
        throw new PolicyError("maxDriftBps must be an integer between 0 and 100000");
      }
      if (params.expectedPriceSompi === undefined) {
        throw new PolicyError("maxDriftBps requires expectedPriceSompi");
      }
      out["X-KasGate-Max-Drift-Bps"] = String(params.maxDriftBps);
    }
    if (params.maxPriceSompi !== undefined) {
      out["X-KasGate-Max-Price-Sompi"] = parsePositive(params.maxPriceSompi, "maxPriceSompi");
    }
    return out;
  }

  async callPaidEndpoint(params: {
    slug: string;
    subpath?: string;
    method?: HttpMethod;
    body?: unknown;
    headers?: Record<string, string>;
    expectedPriceSompi?: number | bigint;
    maxDriftBps?: number;
    maxPriceSompi?: number | bigint;
    /** Optional query parameters appended to /p/{slug} before quoting, signing, or paying. */
    query?: Record<string, string | number | boolean>;
  }): Promise<PaidCallResult> {
    const slug = validateSlug(params.slug);
    const subpath = validateSubpath(params.subpath);
    const method = validateHttpMethod(params.method);
    const cleanHeaders = sanitizeRequestHeaders(params.headers);
    const pinHeaders = this.buildPricePinHeaders(params);
    // Validate and encode query parameters before any network call, quote, signature, or broadcast.
    const url = buildEndpointUrl(this.gatewayUrl, slug, subpath, params.query);

    // Fail closed on revoked/expired agent sub-key BEFORE making any network call or signing
    this.assertAgentKeyActive();

    // Fail closed on allowlist BEFORE making any network call
    if (!isSlugAllowed(slug, this.policy)) {
      throw new PolicyError(
        `Blocked by seller allowlist: endpoint "${slug}" is not permitted (mode=${this.policy.allowlistMode})`,
      );
    }

    const bodyText =
      params.body === undefined || params.body === null
        ? undefined
        : typeof params.body === "string"
          ? params.body
          : JSON.stringify(params.body);

    const requestHeaders: Record<string, string> = {
      Accept: "application/json",
      ...cleanHeaders,
      ...pinHeaders,
    };
    if (bodyText !== undefined && !Object.keys(requestHeaders).some((k) => k.toLowerCase() === "content-type")) {
      requestHeaders["Content-Type"] = "application/json";
    }

    // Serialize cap check -> reserve -> sign/pay -> commit/release across concurrent calls and processes
    return this.ledger.withLock(async () => {
      const probeResponse = await this.safeFetch(
        url,
        {
          method,
          headers: requestHeaders,
          ...(bodyText !== undefined && method !== "GET" ? { body: bodyText } : {}),
        },
        { attachAgentBudgetKey: false },
      );

      if (probeResponse.status === 409) {
        const body = await readResponseBody(probeResponse);
        if (typeof body === "object" && body !== null) {
          const obj = body as Record<string, unknown>;
          const code = obj.code ?? obj.error;
          if (code === "price_drift_exceeded") {
            throw new PolicyError(
              `price_drift_exceeded: quoted=${String(obj.quoted_price_sompi)} max_allowed=${String(obj.max_allowed_price_sompi)}`,
            );
          }
        }
        const usage = this.getDailyUsage();
        return {
          slug,
          url,
          status: probeResponse.status,
          headers: collectResponseHeaders(probeResponse.headers),
          body,
          payment: null,
          spendHeadroom: computeSpendHeadroom(this.policy, usage.usedSompi, usage.txCount),
        };
      }

      if (probeResponse.status !== 402) {
        const usage = this.getDailyUsage();
        return {
          slug,
          url,
          status: probeResponse.status,
          headers: collectResponseHeaders(probeResponse.headers),
          body: await readResponseBody(probeResponse),
          payment: null,
          spendHeadroom: computeSpendHeadroom(this.policy, usage.usedSompi, usage.txCount),
        };
      }

      let probeJson: unknown;
      try {
        probeJson = await probeResponse.clone().json();
      } catch {
        probeJson = undefined;
      }

      // Re-verify agent sub-key revocation and expiry inside lock immediately before signing
      this.assertAgentKeyActive();

      const challenges = parse402Challenges(probeResponse.headers, probeJson);

      // Agent budget key mode: the key itself pays from the owner's prepaid balance. Enforce per agent caps
      // and reserve locally BEFORE sending the key, then send exactly one request carrying the key.
      if (this.#agentBudgetKey !== null) {
        return await this.payWithAgentBudgetKey({
          slug,
          url,
          method,
          bodyText,
          requestHeaders,
          challenges,
        });
      }

      const expectedCaip = NETWORK_CONFIG[this.network].caip;
      const usageBefore = this.getDailyUsage();

      const assertPolicyAllows = (amountSompi: bigint): void => {
        const evaluation = evaluatePolicy({
          slug,
          amountSompi,
          policy: this.policy,
          dailyUsedSompi: usageBefore.usedSompi,
        });
        if (!evaluation.allowed) {
          throw new PolicyError(`Payment blocked by wallet policy: ${evaluation.reasons.join("; ")}`);
        }
        this.assertAgentCapsAllow(amountSompi);
      };

      let l1ReservationId: string | null = null;
      const settlement = await this.executeSettlement({
        slug,
        url,
        method,
        bodyText,
        challenges,
        expectedCaip,
        assertPolicyAllows,
        l1Hooks: {
          reserve: (amountSompi, rail) => {
            const entry = this.ledger.recordSpend({
              slug,
              amountSompi,
              rail,
              reference: null,
              agentKeyId: this.agentKey?.agentKeyId ?? null,
              agentLabel: this.agentKey?.label ?? null,
              state: "reserved",
            });
            l1ReservationId = entry.id;
            return entry.id;
          },
          releaseOnBroadcastFailure: () => {
            if (l1ReservationId !== null) {
              this.ledger.releaseSpend(l1ReservationId);
              l1ReservationId = null;
            }
          },
        },
      });

      // L1 rails reserve before broadcast (inside settlement). Other rails reserve here, before submitting
      // the signed credential to the gateway.
      const reservationId =
        settlement.reservationId ??
        l1ReservationId ??
        this.ledger.recordSpend({
          slug,
          amountSompi: settlement.totalSpentSompi,
          rail: settlement.rail,
          reference: settlement.reference ?? settlement.txid ?? null,
          agentKeyId: this.agentKey?.agentKeyId ?? null,
          agentLabel: this.agentKey?.label ?? null,
          state: "reserved",
        }).id;
      const reservation = { id: reservationId };
      const l1Broadcast =
        settlement.rail !== "mpp-session" &&
        ((settlement.reservationId ?? l1ReservationId) !== null || settlement.txid !== null);

      let provenanceHeaders: Record<string, string> = {};
      if (this.agentKey !== null) {
        const parsedTarget = new URL(url);
        const nowMs = this.agentKey.now ? this.agentKey.now() : Date.now();
        const signedProv = signAgentProvenance({
          agentKey: this.key,
          attestation: this.agentKey.attestation,
          method,
          path: `${parsedTarget.pathname}${parsedTarget.search}`,
          timestampSec: Math.floor(nowMs / 1000),
        });
        provenanceHeaders = {
          [HEADER_AGENT_SIG]: signedProv[HEADER_AGENT_SIG],
          [HEADER_AGENT_ATTESTATION]: signedProv[HEADER_AGENT_ATTESTATION],
        };
      }

      let paidResponse: Response;
      try {
        paidResponse = await this.safeFetch(url, {
          method,
          headers: {
            ...requestHeaders,
            ...settlement.headers,
            ...provenanceHeaders,
          },
          ...(bodyText !== undefined && method !== "GET" ? { body: bodyText } : {}),
        });
      } catch (err) {
        // Transport failure before a gateway response; release only if nothing was broadcast on L1.
        if (!l1Broadcast) {
          this.ledger.releaseSpend(reservation.id);
        }
        throw err;
      }

      const parsedReceipt = parsePaymentReceipt(paidResponse.headers);
      const responseBody = await readResponseBody(paidResponse);

      // Buyer price pins are checked before settlement, so a paid retry refused with 409 price_drift_exceeded
      // spent nothing: surface the drift error before any replay classification and roll back the reservation.
      if (paidResponse.status === 409 && typeof responseBody === "object" && responseBody !== null) {
        const driftObj = responseBody as Record<string, unknown>;
        const driftSource =
          typeof driftObj.detail === "object" && driftObj.detail !== null
            ? (driftObj.detail as Record<string, unknown>)
            : driftObj;
        if ((driftSource.code ?? driftSource.error) === "price_drift_exceeded") {
          this.ledger.releaseSpend(reservation.id);
          throw new PolicyError(
            `price_drift_exceeded: quoted=${String(driftSource.quoted_price_sompi)} max_allowed=${String(driftSource.max_allowed_price_sompi)}`,
          );
        }
      }

      // A 402 after an L1 broadcast means the funds were already spent on-chain, so the L1 spend stays
      // committed. Only prepaid mpp-session debits (and L1 attempts that never broadcast) roll back.
      if (paidResponse.status === 402) {
        if (!l1Broadcast) {
          this.ledger.releaseSpend(reservation.id);
        }
        throw new PaymentRejectedError(
          402,
          responseBody,
          l1Broadcast
            ? `Gateway rejected payment with HTTP 402 (L1 transaction was broadcast; spend stays recorded)`
            : `Gateway rejected payment with HTTP 402 (reservation rolled back)`,
        );
      }

      if (paidResponse.status >= 200 && paidResponse.status < 300) {
        this.ledger.commitSpend(reservation.id, {
          amountSompi: settlement.totalSpentSompi,
          reference: parsedReceipt.reference ?? settlement.reference ?? settlement.txid ?? null,
        });
      }

      const usageAfter = this.getDailyUsage();
      return {
        slug,
        url,
        status: paidResponse.status,
        headers: collectResponseHeaders(paidResponse.headers),
        body: responseBody,
        payment: {
          rail: settlement.rail,
          txid: parsedReceipt.txid ?? settlement.txid ?? null,
          reference: parsedReceipt.reference ?? settlement.reference ?? null,
          amountSompi: settlement.totalSpentSompi.toString(),
          amountKas: sompiToKas(settlement.totalSpentSompi),
          receipt: parsedReceipt.receipt,
          receiptPresent: parsedReceipt.receipt !== null,
        },
        spendHeadroom: computeSpendHeadroom(this.policy, usageAfter.usedSompi, usageAfter.txCount),
      };
    });
  }


  /**
   * One-step fund-and-pay vault helper (Wave 3.2):
   * Uses the gateway's advertised one-step prepaid fund-and-pay endpoint when available,
   * and falls back cleanly to the existing two-step flow when one-step is not advertised.
   * Enforces every Agent Wallet guardrail (caps, allowlist, revocation/expiry, lockfile mutex,
   * https:// and redirect: "error", and compute-mass L1 fee pricing).
   */
  async fundAndPay(params: FundAndPayOptions): Promise<FundAndPayResult> {
    const slug = validateSlug(params.slug);
    const method = validateHttpMethod(params.method);
    const subpath = validateSubpath(params.subpath);
    const cleanHeaders = sanitizeRequestHeaders(params.headers);
    const url = buildEndpointUrl(this.gatewayUrl, slug, subpath);
    const idempotencyKey = params.idempotencyKey ?? `idem-${randomUUID()}`;

    // Fail-closed preflight checks before any network I/O
    this.assertAgentKeyActive();
    if (!isSlugAllowed(slug, this.policy)) {
      throw new PolicyError(
        `Seller slug "${slug}" is not in the approved allowlist (${[...this.policy.allowedSlugs].join(", ") || "none"})`,
      );
    }

    const bodyText =
      params.body === undefined || params.body === null
        ? undefined
        : typeof params.body === "string"
          ? params.body
          : JSON.stringify(params.body);

    const requestHeaders: Record<string, string> = {
      Accept: "application/json",
      ...cleanHeaders,
    };
    if (bodyText !== undefined && !Object.keys(requestHeaders).some((k) => k.toLowerCase() === "content-type")) {
      requestHeaders["Content-Type"] = "application/json";
    }

    // Probe inside lock to decide one-step vs two-step fallback without racing
    const probeDecision = await this.ledger.withLock(async () => {
      const probeResponse = await this.safeFetch(
        url,
        {
          method,
          headers: requestHeaders,
          ...(bodyText !== undefined && method !== "GET" ? { body: bodyText } : {}),
        },
        { attachAgentBudgetKey: false },
      );

      if (probeResponse.status !== 402) {
        const usage = this.getDailyUsage();
        return {
          kind: "direct" as const,
          result: {
            mode: "two-step-fallback" as const,
            idempotencyKey,
            depositTxId: null,
            debitId: null,
            balanceSompi: null,
            slug,
            url,
            status: probeResponse.status,
            headers: collectResponseHeaders(probeResponse.headers),
            body: await readResponseBody(probeResponse),
            payment: null,
            spendHeadroom: computeSpendHeadroom(this.policy, usage.usedSompi, usage.txCount),
          },
        };
      }

      let probeJson: unknown;
      try {
        probeJson = await probeResponse.clone().json();
      } catch {
        probeJson = undefined;
      }

      this.assertAgentKeyActive();
      const challenges = parse402Challenges(probeResponse.headers, probeJson);
      if (this.#agentBudgetKey !== null) {
        // Agent budget key mode pays with the key itself; never fund a vault or sign with the local wallet.
        const paid = await this.payWithAgentBudgetKey({ slug, url, method, bodyText, requestHeaders, challenges });
        return {
          kind: "direct" as const,
          result: {
            ...paid,
            mode: "two-step-fallback" as const,
            idempotencyKey,
            depositTxId: null,
            debitId: null,
            balanceSompi: null,
          },
        };
      }
      const prepaidOffer = challenges.prepaidOffer ?? null;
      const expectedCaip = NETWORK_CONFIG[this.network].caip;

      // Fall back to existing two-step flow if one-step is not advertised
      if (prepaidOffer === null || prepaidOffer.fundAndPayUrl === null) {
        return { kind: "fallback" as const };
      }

      // Validate advertised URLs against gateway origin (SSRF + https:// enforcement)
      const fundAndPayUrl = validateGatewayUrl(prepaidOffer.fundAndPayUrl);
      const depositQuoteUrl = validateGatewayUrl(prepaidOffer.depositQuoteUrl);
      const gatewayOrigin = new URL(this.gatewayUrl).origin;
      if (new URL(fundAndPayUrl).origin !== gatewayOrigin || new URL(depositQuoteUrl).origin !== gatewayOrigin) {
        throw new ProtocolError("Advertised one-step vault URLs do not match the configured gateway origin");
      }
      if (prepaidOffer.network !== expectedCaip) {
        throw new ProtocolError(
          `Challenge network mismatch: wallet is configured for ${expectedCaip} but prepaid offer advertised ${prepaidOffer.network}`,
        );
      }

      const depositAmountSompi =
        params.depositAmountSompi ??
        (prepaidOffer.minDepositSompi > prepaidOffer.amountSompi
          ? prepaidOffer.minDepositSompi
          : prepaidOffer.amountSompi);
      if (depositAmountSompi <= 0n) {
        throw new ProtocolError("depositAmountSompi must be positive");
      }

      const usageBefore = this.getDailyUsage();
      const assertPolicyAllows = (amountSompi: bigint): void => {
        const evaluation = evaluatePolicy({
          slug,
          amountSompi,
          policy: this.policy,
          dailyUsedSompi: usageBefore.usedSompi,
        });
        if (!evaluation.allowed) {
          throw new PolicyError(`Payment blocked by wallet policy: ${evaluation.reasons.join("; ")}`);
        }
        this.assertAgentCapsAllow(amountSompi);
      };

      // Pre-quote guardrail check
      assertPolicyAllows(depositAmountSompi);

      // Step 1: Request deposit quote
      const quoteResp = await this.safeFetch(depositQuoteUrl, {
        method: "POST",
        headers: { Accept: "application/json", "Content-Type": "application/json" },
        body: JSON.stringify({
          slug,
          payer_address: this.key.address,
          amount_sompi: depositAmountSompi.toString(),
        }),
      });
      if (!quoteResp.ok) {
        throw new PaymentRejectedError(
          quoteResp.status,
          await readResponseBody(quoteResp),
          `POST ${depositQuoteUrl} failed with HTTP ${quoteResp.status}`,
        );
      }
      const quoteData = (await quoteResp.json()) as unknown;
      if (!isRecord(quoteData) || !isRecord(quoteData.required)) {
        throw new ProtocolError("Invalid deposit quote response from gateway");
      }
      const required = quoteData.required;
      const quoteNonce = typeof required.nonce === "string" ? required.nonce : "";
      const quotePayTo = typeof required.payTo === "string" ? required.payTo : "";
      const quoteTotalSompi = parseSompiString(required.amount, "deposit quote amount");
      const platformFee = isRecord(required.platformFee) ? required.platformFee : null;
      const feeTo = platformFee && typeof platformFee.feeTo === "string" ? platformFee.feeTo : null;
      const feeAmountSompi =
        platformFee && typeof platformFee.feeAmount === "string"
          ? parseSompiString(platformFee.feeAmount, "deposit quote feeAmount")
          : 0n;
      const merchantAmountSompi = quoteTotalSompi - feeAmountSompi;
      if (!quoteNonce || !quotePayTo || merchantAmountSompi <= 0n) {
        throw new ProtocolError("Deposit quote missing required payment terms");
      }

      // Re-verify agent key and policy against exact deposit quote
      this.assertAgentKeyActive();
      assertPolicyAllows(quoteTotalSompi);

      // Step 2: Build, sign, reserve, and broadcast L1 funding tx (compute-mass fee included in cap check!)
      const outputs: KaspaPaymentOutput[] = [{ address: quotePayTo, amountSompi: merchantAmountSompi }];
      if (feeAmountSompi > 0n && feeTo) {
        outputs.push({ address: feeTo, amountSompi: feeAmountSompi });
      }
      let l1ReservationId: string | null = null;
      const tx = await this.buildSignAndBroadcastL1Tx({
        outputs,
        payloadUtf8: `kasgate:v1:${quoteNonce}`,
        rail: "x402",
        slug,
        assertPolicyAllows,
        l1Hooks: {
          reserve: (amountSompi, rail) => {
            const entry = this.ledger.recordSpend({
              slug,
              amountSompi,
              rail,
              reference: null,
              agentKeyId: this.agentKey?.agentKeyId ?? null,
              agentLabel: this.agentKey?.label ?? null,
              state: "reserved",
            });
            l1ReservationId = entry.id;
            return entry.id;
          },
          releaseOnBroadcastFailure: () => {
            if (l1ReservationId !== null) {
              this.ledger.releaseSpend(l1ReservationId);
              l1ReservationId = null;
            }
          },
        },
      });

      const payerProof = this.key.signPayerProof(quoteNonce, tx.txId);
      const paymentSigHeader = Buffer.from(
        JSON.stringify({
          txId: tx.txId,
          nonce: quoteNonce,
          payerAddress: this.key.address,
          payerProof,
        }),
        "utf8",
      ).toString("base64");

      // Step 3: Sign first prepaid debit message
      const parsedTarget = new URL(url);
      const canonicalPath = `${parsedTarget.pathname}${parsedTarget.search}`;
      const bodyHash = sha256Hex(bodyText);
      const debitNonce = randomBytes(32).toString("hex");
      const nowMs = this.agentKey?.now ? this.agentKey.now() : Date.now();
      const debitExpiresAtIso = new Date(nowMs + 120_000).toISOString().replace(/\.\d{3}Z$/, "+00:00");
      const debitMessage = buildPrepaidDebitMessage({
        domain: parsedTarget.host,
        address: this.key.address,
        merchantId: prepaidOffer.merchantId,
        method,
        path: canonicalPath,
        bodyHash,
        amountSompi: prepaidOffer.amountSompi,
        nonce: debitNonce,
        expiresAtIso: debitExpiresAtIso,
      });
      const debitSignature = this.key.signMessage(debitMessage);

      let provenanceHeaders: Record<string, string> = {};
      if (this.agentKey !== null) {
        const signedProv = signAgentProvenance({
          agentKey: this.key,
          attestation: this.agentKey.attestation,
          method,
          path: canonicalPath,
          timestampSec: Math.floor(nowMs / 1000),
        });
        provenanceHeaders = {
          [HEADER_AGENT_SIG]: signedProv[HEADER_AGENT_SIG],
          [HEADER_AGENT_ATTESTATION]: signedProv[HEADER_AGENT_ATTESTATION],
        };
      }

      // Step 4: Execute atomic POST /v1/prepaid/fund-and-pay
      const oneStepResp = await this.safeFetch(fundAndPayUrl, {
        method: "POST",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
          "PAYMENT-SIGNATURE": paymentSigHeader,
          ...provenanceHeaders,
        },
        body: JSON.stringify({
          idempotency_key: idempotencyKey,
          slug,
          method,
          path: canonicalPath,
          body: bodyText ?? null,
          headers: cleanHeaders,
          debit_nonce: debitNonce,
          debit_expires_at: debitExpiresAtIso,
          debit_signature: debitSignature,
        }),
      });

      const respBody = await readResponseBody(oneStepResp);
      const parsedReceipt = parsePaymentReceipt(oneStepResp.headers);

      // L1 tx was already broadcast, so keep the spend committed even if gateway returns 402
      this.ledger.commitSpend(tx.reservationId, {
        amountSompi: tx.totalSpentSompi,
        reference: tx.txId,
      });

      if (oneStepResp.status === 402) {
        throw new PaymentRejectedError(
          402,
          respBody,
          "Gateway rejected one-step fund-and-pay with HTTP 402 (L1 transaction was broadcast; spend stays recorded)",
        );
      }

      const debitObj = isRecord(respBody) && isRecord(respBody.debit) ? respBody.debit : null;
      const upstreamObj = isRecord(respBody) && isRecord(respBody.upstream) ? respBody.upstream : null;
      const usageAfter = this.getDailyUsage();

      return {
        kind: "direct" as const,
        result: {
          mode: "one-step" as const,
          idempotencyKey,
          depositTxId: tx.txId,
          debitId: debitObj && typeof debitObj.debit_id === "string" ? debitObj.debit_id : null,
          balanceSompi: debitObj && typeof debitObj.balance_sompi === "string" ? debitObj.balance_sompi : null,
          slug,
          url,
          status: upstreamObj && typeof upstreamObj.status_code === "number" ? upstreamObj.status_code : oneStepResp.status,
          headers: collectResponseHeaders(oneStepResp.headers),
          body: upstreamObj && "body" in upstreamObj ? upstreamObj.body : respBody,
          payment: {
            rail: "x402" as const,
            txid: tx.txId,
            reference: tx.txId,
            amountSompi: tx.totalSpentSompi.toString(),
            amountKas: sompiToKas(tx.totalSpentSompi),
            receipt: parsedReceipt.receipt,
            receiptPresent: parsedReceipt.receipt !== null,
          },
          spendHeadroom: computeSpendHeadroom(this.policy, usageAfter.usedSompi, usageAfter.txCount),
        },
      };
    });

    if (probeDecision.kind === "direct") {
      return probeDecision.result;
    }

    // Fallback: gateway did not advertise one-step; run the existing two-step callPaidEndpoint flow
    const fallback = await this.callPaidEndpoint({
      slug,
      ...(params.subpath !== undefined ? { subpath: params.subpath } : {}),
      method,
      ...(params.body !== undefined ? { body: params.body } : {}),
      ...(params.headers !== undefined ? { headers: params.headers } : {}),
    });
    return {
      ...fallback,
      mode: "two-step-fallback",
      idempotencyKey,
      depositTxId: fallback.payment?.txid ?? null,
      debitId: null,
      balanceSompi: null,
    };
  }

  private async executeSettlement(input: {
    slug: string;
    url: string;
    method: HttpMethod;
    bodyText: string | undefined;
    challenges: Parsed402Challenges;
    expectedCaip: string;
    assertPolicyAllows: (amountSompi: bigint) => void;
    l1Hooks: L1ReservationHooks;
  }): Promise<{
    rail: PaymentRail;
    headers: Record<string, string>;
    txid: string | null;
    reference: string | null;
    totalSpentSompi: bigint;
    reservationId?: string | null;
  }> {
    const { slug, url, method, bodyText, challenges, expectedCaip, assertPolicyAllows, l1Hooks } = input;

    // 1. Custom injected provider (used in tests or custom wallet signers)
    if (this.#customPaymentProvider !== null) {
      const selected = selectPaymentRail(challenges);
      if (selected.network !== expectedCaip) {
        throw new ProtocolError(
          `Challenge network mismatch: wallet is configured for ${expectedCaip} but chosen rail ${selected.rail} advertised ${selected.network}`,
        );
      }
      assertPolicyAllows(selected.amountSompi);

      const res = await this.#customPaymentProvider({
        slug,
        url,
        method,
        bodyText,
        challenges,
        selectedRail: selected.rail,
        key: this.key,
      });

      const finalTotal = res.totalSpentSompi ?? selected.amountSompi;
      if (finalTotal > selected.amountSompi) {
        assertPolicyAllows(finalTotal);
      }
      return {
        rail: res.rail,
        headers: res.headers,
        txid: res.txid ?? null,
        reference: res.reference ?? null,
        totalSpentSompi: finalTotal,
      };
    }

    // 2. Built-in real settlement: try MPP prepaid session via POST /v1/prepaid/challenge first when advertised
    if (challenges.mppSession) {
      if (challenges.mppSession.network !== expectedCaip) {
        throw new ProtocolError(
          `Challenge network mismatch: wallet is configured for ${expectedCaip} but mpp-session advertised ${challenges.mppSession.network}`,
        );
      }
      assertPolicyAllows(challenges.mppSession.amountSompi);

      const prepaidResult = await this.tryPrepaidSessionSettlement({
        slug,
        url,
        method,
        bodyText,
        mppSession: challenges.mppSession,
        assertPolicyAllows,
        canFallbackToL1: Boolean(challenges.mppCharge || challenges.x402),
      });
      if (prepaidResult !== null) {
        return prepaidResult;
      }
    }

    // 3. Built-in real L1 settlement for MPP intent="charge" (exact outputs + kasgate:v1:<memo> payload)
    if (challenges.mppCharge && challenges.mppCharge.chargeDetails) {
      const charge = challenges.mppCharge;
      const details = charge.chargeDetails!;
      if (charge.network !== expectedCaip) {
        throw new ProtocolError(
          `Challenge network mismatch: wallet is configured for ${expectedCaip} but mpp-charge advertised ${charge.network}`,
        );
      }
      assertPolicyAllows(charge.amountSompi);

      const outputs: KaspaPaymentOutput[] = [
        {
          address: details.merchantAddress,
          amountSompi: parseSompiString(details.merchantAmountSompi, "merchantAmountSompi"),
        },
      ];
      const feeSompi = parseSompiString(details.feeAmountSompi, "feeAmountSompi");
      if (feeSompi > 0n && details.feeAddress) {
        outputs.push({ address: details.feeAddress, amountSompi: feeSompi });
      }
      const memo = details.memo || details.paymentId || "";
      const payloadUtf8 = memo ? `kasgate:v1:${memo}` : "";

      const tx = await this.buildSignAndBroadcastL1Tx({
        outputs,
        payloadUtf8,
        rail: "mpp-charge",
        slug,
        assertPolicyAllows,
        l1Hooks: l1Hooks,
      });

      const authHeader = buildMppAuthorizationHeader(charge, {
        type: "txid",
        txid: tx.txId,
      });
      return {
        rail: "mpp-charge",
        headers: { Authorization: authHeader },
        txid: tx.txId,
        reference: tx.txId,
        totalSpentSompi: tx.totalSpentSompi,
        reservationId: tx.reservationId,
      };
    }

    // 4. Built-in real L1 settlement for x402 (PAYMENT-SIGNATURE)
    if (challenges.x402) {
      const x402 = challenges.x402;
      if (x402.network !== expectedCaip) {
        throw new ProtocolError(
          `Challenge network mismatch: wallet is configured for ${expectedCaip} but x402 advertised ${x402.network}`,
        );
      }
      assertPolicyAllows(x402.amountSompi);

      const outputs: KaspaPaymentOutput[] = [
        { address: x402.payTo, amountSompi: x402.merchantAmountSompi },
      ];
      if (x402.feeAmountSompi > 0n && x402.feeTo) {
        outputs.push({ address: x402.feeTo, amountSompi: x402.feeAmountSompi });
      }
      const payloadUtf8 = x402.nonce ? `kasgate:v1:${x402.nonce}` : "";

      const tx = await this.buildSignAndBroadcastL1Tx({
        outputs,
        payloadUtf8,
        rail: "x402",
        slug,
        assertPolicyAllows,
        l1Hooks,
      });

      const payerSignature = this.key.signPayerProof(x402.nonce, tx.txId);
      const sigHeader = buildX402SignatureHeader({
        challenge: x402,
        txId: tx.txId,
        payerAddress: this.key.address,
        payerSignature,
      });
      return {
        rail: "x402",
        headers: { "PAYMENT-SIGNATURE": sigHeader },
        txid: tx.txId,
        reference: tx.txId,
        totalSpentSompi: tx.totalSpentSompi,
        reservationId: tx.reservationId,
      };
    }

    throw new ProtocolError("No supported Kaspa payment rail was advertised in the HTTP 402 response");
  }

  private async tryPrepaidSessionSettlement(input: {
    slug: string;
    url: string;
    method: HttpMethod;
    bodyText: string | undefined;
    mppSession: NonNullable<Parsed402Challenges["mppSession"]>;
    assertPolicyAllows: (amountSompi: bigint) => void;
    canFallbackToL1: boolean;
  }): Promise<{
    rail: PaymentRail;
    headers: Record<string, string>;
    txid: null;
    reference: string;
    totalSpentSompi: bigint;
  } | null> {
    const parsedUrl = new URL(input.url);
    const reqPath = parsedUrl.pathname + parsedUrl.search;
    const bodyHash = sha256Hex(input.bodyText);

    const challengeResp = await this.safeFetch(`${this.gatewayUrl}/v1/prepaid/challenge`, {
      method: "POST",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        slug: input.slug,
        payer_address: this.key.address,
        method: input.method,
        path: reqPath,
        body_hash: bodyHash,
      }),
    });

    if (challengeResp.status === 402 && input.canFallbackToL1) {
      return null;
    }
    if (!challengeResp.ok) {
      const errBody = await readResponseBody(challengeResp);
      throw new PaymentRejectedError(
        challengeResp.status,
        errBody,
        `POST /v1/prepaid/challenge failed with HTTP ${challengeResp.status}`,
      );
    }

    const ch = (await challengeResp.json()) as unknown;
    if (
      !isRecord(ch) ||
      typeof ch.nonce !== "string" ||
      typeof ch.message !== "string" ||
      typeof ch.amount_sompi !== "string"
    ) {
      throw new ProtocolError("Invalid response from POST /v1/prepaid/challenge");
    }
    if (
      (typeof ch.slug === "string" && ch.slug !== input.slug) ||
      (typeof ch.method === "string" && ch.method !== input.method) ||
      (typeof ch.path === "string" && ch.path !== reqPath) ||
      (typeof ch.body_hash === "string" && ch.body_hash !== bodyHash) ||
      (typeof ch.payer_address === "string" && ch.payer_address !== this.key.address)
    ) {
      throw new ProtocolError("Prepaid challenge response did not match the requested call parameters");
    }

    const exactAmount = parseSompiString(ch.amount_sompi, "prepaid challenge amount_sompi");
    input.assertPolicyAllows(exactAmount);

    const signature = this.key.signMessage(ch.message);
    const authHeader = buildMppAuthorizationHeader(input.mppSession, {
      type: "prepaid",
      nonce: ch.nonce,
      signature,
      payerAddress: this.key.address,
    });

    return {
      rail: "mpp-session",
      headers: { Authorization: authHeader },
      txid: null,
      reference: ch.nonce,
      totalSpentSompi: exactAmount,
    };
  }

  private async fetchFeerateSompiPerGram(): Promise<bigint> {
    try {
      const resp = await this.safeFetch(`${this.kaspaApiUrl}/info/fee-estimate`, {
        method: "GET",
        headers: { Accept: "application/json" },
      });
      if (!resp.ok) return minFeerateSompiPerGram(this.network);
      return feerateFromEstimate((await resp.json()) as unknown, this.network);
    } catch {
      return minFeerateSompiPerGram(this.network);
    }
  }

  private async buildSignAndBroadcastL1Tx(input: {
    outputs: readonly KaspaPaymentOutput[];
    payloadUtf8: string;
    rail: PaymentRail;
    slug: string;
    assertPolicyAllows: (amountSompi: bigint) => void;
    l1Hooks: L1ReservationHooks;
  }): Promise<{ txId: string; totalSpentSompi: bigint; minerFeeSompi: bigint; reservationId: string }> {
    const utxoResp = await this.safeFetch(
      `${this.kaspaApiUrl}/addresses/${encodeURIComponent(this.key.address)}/utxos`,
      {
        method: "GET",
        headers: { Accept: "application/json" },
      },
    );
    if (!utxoResp.ok) {
      throw new Error(`Kaspa REST UTXO fetch failed with HTTP ${utxoResp.status}`);
    }

    const utxoRaw = (await utxoResp.json()) as unknown;
    const payerSpk = scriptPublicKeyForAddress(this.key.address);
    const utxos = parseRestUtxos(utxoRaw, payerSpk.scriptHex);
    const feerateSompiPerGram = await this.fetchFeerateSompiPerGram();

    const plan = planKaspaPaymentTx({
      payerAddress: this.key.address,
      utxos,
      outputs: input.outputs,
      payloadUtf8: input.payloadUtf8,
      feerateSompiPerGram,
    });

    // Enforce per-payment and 24h daily cap on the EXACT total including the compute-mass L1 miner fee BEFORE signing.
    input.assertPolicyAllows(plan.totalSpentSompi);

    const signed = signPlannedKaspaTx(plan, this.key);

    // Persist the L1 spend BEFORE broadcasting so a crash or a later 402 cannot lose the on-chain spend.
    const reservationId = input.l1Hooks.reserve(signed.totalSpentSompi, input.rail);

    let broadcastResp: Response;
    try {
      broadcastResp = await this.safeFetch(`${this.kaspaApiUrl}/transactions`, {
        method: "POST",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
        },
        body: JSON.stringify(signed.submitBody),
      });
    } catch (err) {
      // Network failure while broadcasting: the transaction may or may not have reached the node, so keep the
      // reservation committed (fail closed on the daily cap).
      throw err;
    }

    if (!broadcastResp.ok) {
      // The node rejected the transaction, so nothing was broadcast: release the reservation.
      input.l1Hooks.releaseOnBroadcastFailure();
      const errText = await broadcastResp.text();
      throw new Error(`Kaspa REST transaction broadcast failed with HTTP ${broadcastResp.status}: ${errText}`);
    }

    const broadcastJson = (await broadcastResp.json()) as unknown;
    const returnedTxId =
      isRecord(broadcastJson) && typeof broadcastJson.transactionId === "string"
        ? broadcastJson.transactionId.trim().toLowerCase()
        : signed.txId;

    this.ledger.commitSpend(reservationId, { amountSompi: signed.totalSpentSompi, reference: returnedTxId });

    return {
      txId: returnedTxId,
      totalSpentSompi: signed.totalSpentSompi,
      minerFeeSompi: signed.minerFeeSompi,
      reservationId,
    };
  }

  private getActiveAgentKeySummary() {
    if (this.agentKey === null) return null;
    const nowMs = this.agentKey.now ? this.agentKey.now() : Date.now();
    let revoked = false;
    if (this.agentKey.revocationListPath) {
      revoked = loadRevokedAgentKeyIds(this.agentKey.revocationListPath).has(this.agentKey.agentKeyId);
    }
    return buildAgentKeyPublicSummary(this.agentKey.attestation, { revoked, nowMs });
  }

  // ---------------------------------------------------------------------------------------------
  // Per agent spend caps (0.1.6)
  // ---------------------------------------------------------------------------------------------

  /** Identity of the active agent for per agent caps and ledger scoping. Never contains a secret. */
  private activeAgentIdentity(): {
    kind: "agent-budget-key" | "agent-sub-key" | "treasury-wallet";
    id: string;
    label: string | null;
    lookupIds: string[];
  } {
    if (this.#agentBudgetKey !== null) {
      const hash = agentBudgetKeyHash(this.#agentBudgetKey);
      const prefix = agentBudgetKeyPrefix(this.#agentBudgetKey);
      return { kind: "agent-budget-key", id: hash, label: null, lookupIds: [hash, "sha256:" + hash, prefix] };
    }
    if (this.agentKey !== null) {
      const ids = [this.agentKey.agentKeyId];
      if (this.agentKey.label) ids.push(this.agentKey.label);
      return { kind: "agent-sub-key", id: this.agentKey.agentKeyId, label: this.agentKey.label ?? null, lookupIds: ids };
    }
    return { kind: "treasury-wallet", id: "treasury", label: null, lookupIds: ["treasury"] };
  }

  private agentScopeMatcher(): (entry: SpendLedgerEntry) => boolean {
    const ident = this.activeAgentIdentity();
    if (ident.kind === "agent-budget-key") {
      return (entry) => entry.budgetKeyId === ident.id;
    }
    if (ident.kind === "agent-sub-key") {
      return (entry) => entry.agentKeyId === ident.id && !entry.budgetKeyId;
    }
    return (entry) => !entry.agentKeyId && !entry.budgetKeyId;
  }

  private localAgentCaps(): { perCall?: bigint; daily?: bigint; explicit: boolean } {
    const ident = this.activeAgentIdentity();
    const entry = lookupAgentCaps(this.#agentCaps, ident.lookupIds);
    const out: { perCall?: bigint; daily?: bigint; explicit: boolean } = { explicit: entry !== null };
    if (entry?.maxPerCallSompi !== undefined) out.perCall = entry.maxPerCallSompi;
    if (entry?.dailyLimitSompi !== undefined) out.daily = entry.dailyLimitSompi;
    return out;
  }

  /**
   * Server limits for the active agent budget key.
   * GET /api/agent-budgets/keys is available only to the authenticated merchant, so it is never called and the
   * agent budget key is sent only on the paying request. Until a gateway endpoint lets a kgb_ key read its own
   * limits, server limits come only from limits learned from gateway refusals, unless agentBudgetSelfLimitsLookup
   * is supplied as the future self limits hook.
   */
  private async lookupServerAgentBudgetLimits(): Promise<ServerAgentBudgetLimits | null> {
    if (this.#agentBudgetKey === null) return null;
    if (this.#serverLimitsError !== null) {
      throw new PolicyError(this.#serverLimitsError);
    }
    const prefix = agentBudgetKeyPrefix(this.#agentBudgetKey);
    let previous = this.#serverLimits;
    const today = new Date().toISOString().slice(0, 10);
    if (previous !== null && this.#serverLimitsDay !== null && this.#serverLimitsDay !== today) {
      previous = { ...previous, spentTodaySompi: 0n };
      this.#serverLimits = previous;
      this.#serverLimitsDay = today;
    }
    if (this.#agentBudgetSelfLimitsLookup !== null) {
      let found: ServerAgentBudgetLimits;
      try {
        found = parseServerAgentSelfLimits(await this.#agentBudgetSelfLimitsLookup(), prefix);
      } catch {
        this.#serverLimitsError =
          "server agent budget limits are malformed or could not be read; refusing to pay";
        throw new PolicyError(this.#serverLimitsError);
      }
      this.#serverLimits = mergeServerLimits(previous, found);
      this.#serverLimitsDay = today;
    }
    return this.#serverLimits;
  }

  private async resolveAgentBudget(): Promise<{
    perCall: { sompi: bigint | null; source: CapSource };
    daily: { sompi: bigint | null; source: CapSource };
    server: ServerAgentBudgetLimits | null;
    localExplicit: boolean;
  }> {
    const local = this.localAgentCaps();
    const server = this.#agentBudgetKey !== null ? await this.lookupServerAgentBudgetLimits() : null;
    const srvPerCall = server !== null && server.maxPerCallSompi >= 0n ? server.maxPerCallSompi : undefined;
    const srvDaily = server !== null && server.dailyLimitSompi >= 0n ? server.dailyLimitSompi : undefined;
    // A per agent entry narrows the wallet policy caps (which already include env caps and attested sub key caps).
    const localPerCall =
      local.perCall !== undefined && local.perCall < this.policy.maxPerPaymentSompi
        ? local.perCall
        : this.policy.maxPerPaymentSompi;
    const localDaily =
      local.daily !== undefined && local.daily < this.policy.dailyCapSompi ? local.daily : this.policy.dailyCapSompi;
    return {
      perCall: stricterCap(localPerCall, srvPerCall),
      daily: stricterCap(localDaily, srvDaily),
      server,
      localExplicit: local.explicit || this.#explicitGlobalCaps,
    };
  }

  /** Per agent check for signing rails. Only per agent entries add limits beyond the wallet policy. */
  private assertAgentCapsAllow(amountSompi: bigint): void {
    const local = this.localAgentCaps();
    if (!local.explicit) return;
    const usage = this.ledger.getScopedUsageUtcDay(this.agentScopeMatcher());
    const used = usage.committedSompi + usage.reservedSompi;
    if (local.perCall !== undefined && amountSompi > local.perCall) {
      throw new PolicyError(
        "agent per call cap exceeded: price " + sompiToKas(amountSompi) + " KAS exceeds the per agent per call cap of " + sompiToKas(local.perCall) + " KAS",
      );
    }
    if (local.daily !== undefined && used + amountSompi > local.daily) {
      const remaining = local.daily > used ? local.daily - used : 0n;
      throw new PolicyError(
        "agent daily cap exceeded: price " + sompiToKas(amountSompi) + " KAS exceeds the remaining per agent UTC daily cap of " + sompiToKas(remaining) + " KAS (used " + sompiToKas(used) + " of " + sompiToKas(local.daily) + " KAS)",
      );
    }
  }

  private async payWithAgentBudgetKey(input: {
    slug: string;
    url: string;
    method: HttpMethod;
    bodyText: string | undefined;
    requestHeaders: Record<string, string>;
    challenges: Parsed402Challenges;
  }): Promise<PaidCallResult> {
    const { slug, url } = input;
    const selected = selectPaymentRail(input.challenges);
    const priceSompi = selected.amountSompi;
    const ident = this.activeAgentIdentity();

    const budget = await this.resolveAgentBudget();
    if (budget.server !== null && budget.server.status !== "active" && budget.server.status !== "unknown") {
      throw new PolicyError("agent budget key is " + budget.server.status + " on the gateway; refusing to pay");
    }
    if (budget.server === null && !budget.localExplicit) {
      throw new PolicyError("refusing to pay: " + AGENT_BUDGET_NO_LOCAL_CAPS_REASON);
    }
    const walletEval = evaluatePolicy({ slug, amountSompi: priceSompi, policy: this.policy, dailyUsedSompi: 0n });
    if (!walletEval.allowed) {
      throw new PolicyError("Payment blocked by wallet policy: " + walletEval.reasons.join("; "));
    }
    if (budget.perCall.sompi !== null && priceSompi > budget.perCall.sompi) {
      throw new PolicyError(
        "agent per call cap exceeded (" + budget.perCall.source + "): price " + sompiToKas(priceSompi) + " KAS exceeds the per call cap of " + sompiToKas(budget.perCall.sompi) + " KAS",
      );
    }
    const usage = this.ledger.getScopedUsageUtcDay(this.agentScopeMatcher());
    let used = usage.committedSompi + usage.reservedSompi;
    if (budget.server !== null && budget.server.spentTodaySompi > used) used = budget.server.spentTodaySompi;
    if (budget.daily.sompi !== null && used + priceSompi > budget.daily.sompi) {
      const remaining = budget.daily.sompi > used ? budget.daily.sompi - used : 0n;
      throw new PolicyError(
        "agent daily cap exceeded (" + budget.daily.source + "): price " + sompiToKas(priceSompi) + " KAS exceeds the remaining UTC daily cap of " + sompiToKas(remaining) + " KAS (used " + sompiToKas(used) + " of " + sompiToKas(budget.daily.sompi) + " KAS)",
      );
    }
    if (
      budget.server !== null &&
      budget.server.totalLimitSompi !== null &&
      budget.server.spentTotalSompi !== null &&
      budget.server.spentTotalSompi + priceSompi > budget.server.totalLimitSompi
    ) {
      throw new PolicyError("agent total limit exceeded (server): price " + sompiToKas(priceSompi) + " KAS would exceed the server total limit");
    }

    // Reserve inside the ledger lock (held by the caller) before the key is sent.
    const reservation = this.ledger.recordSpend({
      slug,
      amountSompi: priceSompi,
      rail: selected.rail,
      reference: null,
      agentKeyId: this.agentKey?.agentKeyId ?? null,
      agentLabel: this.agentKey?.label ?? null,
      budgetKeyId: ident.id,
      state: "reserved",
    });

    let response: Response;
    try {
      response = await this.safeFetch(
        url,
        {
          method: input.method,
          headers: input.requestHeaders,
          ...(input.bodyText !== undefined && input.method !== "GET" ? { body: input.bodyText } : {}),
        },
        { attachAgentBudgetKey: true },
      );
    } catch (err) {
      // The request may have reached the gateway and been debited: keep the reservation.
      throw err;
    }
    const headers = collectResponseHeaders(response.headers);
    let body: unknown;
    try {
      body = await readResponseBody(response);
    } catch (err) {
      // The response arrived but its body could not be read: keep the spend recorded.
      this.ledger.commitSpend(reservation.id, { amountSompi: priceSompi });
      throw err;
    }
    if (response.status >= 400 && response.status < 500) {
      // The gateway debits before calling upstream, so an upstream 4xx is still a debit.
      // Release only for a valid refunded receipt or a known gateway refusal made before the debit.
      const receiptHeader = response.headers.get(HEADER_PREPAID_RECEIPT);
      const outcome = classifyAgentBudgetSettlement(response.status, receiptHeader, body);
      const released = outcome === "gateway_refused" || outcome === "refunded";
      if (released) {
        this.ledger.releaseSpend(reservation.id);
      } else {
        this.ledger.commitSpend(reservation.id, { amountSompi: priceSompi });
      }
      // Learn only from genuine gateway refusals, never from an upstream body.
      const outerCode =
        typeof body === "object" && body !== null && !Array.isArray(body)
          ? ((body as Record<string, unknown>).code ?? (body as Record<string, unknown>).error)
          : undefined;
      const looksLikeLimitRefusal =
        receiptHeader === null &&
        (outerCode === "per_call_limit_exceeded" ||
          outerCode === "daily_limit_exceeded" ||
          outerCode === "total_limit_exceeded");
      if (outcome === "gateway_refused" || looksLikeLimitRefusal) {
        try {
          const learned = learnServerLimitsFromRejection(
            body,
            agentBudgetKeyPrefix(this.#agentBudgetKey ?? ""),
            this.#serverLimits,
          );
          if (learned !== null) {
            this.#serverLimits = learned;
            this.#serverLimitsDay = new Date().toISOString().slice(0, 10);
          }
        } catch {
          this.#serverLimitsError =
            "gateway returned malformed server agent budget limits; refusing this and further payments with this agent budget key";
          throw new PolicyError(
            this.#serverLimitsError + (released ? " (reservation released)" : " (spend recorded)"),
          );
        }
      }
      throw new PolicyError(
        (released
          ? "Gateway refused the agent budget key call with HTTP " + response.status + " (reservation released): "
          : "Agent budget key call returned HTTP " + response.status + " (spend recorded): ") +
          JSON.stringify(body).slice(0, 300),
      );
    }
    if (response.status >= 200 && response.status < 300) {
      this.ledger.commitSpend(reservation.id, { amountSompi: priceSompi });
    }
    // 5xx: the debit may stand or be refunded later; keep it recorded (conservative).
    const after = this.getDailyUsage();
    const ok = response.status >= 200 && response.status < 300;
    return {
      slug,
      url,
      status: response.status,
      headers,
      body,
      payment: ok
        ? {
            rail: selected.rail,
            txid: null,
            reference: null,
            amountSompi: priceSompi.toString(),
            amountKas: sompiToKas(priceSompi),
            receipt: null,
            receiptPresent: false,
          }
        : null,
      spendHeadroom: computeSpendHeadroom(this.policy, after.usedSompi, after.txCount),
    };
  }

  /** Quote, execute, or track an external invoice payment under the same wallet and per agent caps. */
  async payInvoiceWithKas(args: Record<string, unknown>): Promise<Record<string, unknown>> {
    this.#invoicePayments ??= new InvoicePayments({
      key: this.key,
      policy: this.policy,
      ledger: this.ledger,
      network: this.network,
      gatewayUrl: this.gatewayUrl,
      kaspaApiUrl: this.kaspaApiUrl,
      env: this.#env,
      scope: JSON.stringify([this.network, this.gatewayUrl, this.key.address, this.activeAgentIdentity().kind, this.activeAgentIdentity().id]),
      budgetKeyMode: this.#agentBudgetKey !== null,
      agentKeyId: this.agentKey?.agentKeyId ?? null,
      agentLabel: this.agentKey?.label ?? null,
      fetch: (url, init) => this.safeFetch(url, init, { attachAgentBudgetKey: false }),
      ...(this.#invoiceExternalFetch ? { externalFetch: this.#invoiceExternalFetch } : {}),
      assertActive: () => this.assertAgentKeyActive(),
      checkBudget: (amount) => this.assertInvoiceBudget(amount),
      feeRate: () => this.fetchFeerateSompiPerGram(),
      redactionTokens: () => this.redactionTokens(),
    });
    return await this.#invoicePayments.run(args);
  }

  private assertInvoiceBudget(amount: bigint): void {
    const invalid = (): never => {
      throw new PolicyError("Invalid or unreadable spending limits; refusing to pay the invoice.");
    };
    const valid = (v: unknown): v is bigint => typeof v === "bigint" && v >= 0n;
    const env = this.#env;
    let perCall = this.policy.maxPerPaymentSompi;
    let daily = this.policy.dailyCapSompi;
    if (!valid(perCall) || !valid(daily)) return invalid();

    const utcUsed = (): bigint => this.ledger.getUsageUtcDay(this.usageFilter()).usedSompi;
    const dailyUsed = this.getDailyUsage().usedSompi;
    if (!valid(dailyUsed)) return invalid();

    const checkDaily = (cap: bigint, used: bigint, label: string): void => {
      if (!valid(cap) || !valid(used)) return invalid();
      if (amount > 0n && used + amount > cap) {
        throw new PolicyError("Payment blocked by wallet policy: " + label + " daily cap exceeded.");
      }
    };
    const checkCall = (cap: bigint, label: string): void => {
      if (!valid(cap)) return invalid();
      if (amount > cap) {
        throw new PolicyError("Payment blocked by wallet policy: " + label + " per payment cap exceeded.");
      }
    };

    try {
      // Original policy values must remain valid even if a compiled policy was supplied directly.
      kasToSompi(this.policy.raw.maxPerPaymentKas);
      kasToSompi(this.policy.raw.dailyCapKas);
      parseAllowlistMode(this.policy.allowlistMode);
      if (this.policy.allowlistMode !== "open" && this.policy.allowlistMode !== "strict") return invalid();
      if (this.policy.dailyCapWindow !== "rolling24h" && this.policy.dailyCapWindow !== "utc_day") return invalid();

      for (const name of ["KASGATE_MAX_PER_CALL_KAS", "KASGATE_MAX_PER_PAYMENT_KAS", "KASGATE_DAILY_LIMIT_KAS", "KASGATE_DAILY_CAP_KAS"]) {
        const raw = env[name];
        if (raw === undefined) continue;
        if ((name === "KASGATE_MAX_PER_PAYMENT_KAS" || name === "KASGATE_DAILY_CAP_KAS") && raw.trim() === "") continue;
        const cap = parseStrictEnvKasCap(raw, name);
        if (cap === undefined) return invalid();
        if (name === "KASGATE_MAX_PER_CALL_KAS" || name === "KASGATE_MAX_PER_PAYMENT_KAS") {
          if (cap < perCall) perCall = cap;
        } else if (name === "KASGATE_DAILY_LIMIT_KAS") {
          checkDaily(cap, utcUsed(), "UTC");
        } else if (cap < daily) {
          daily = cap;
        }
      }
      checkCall(perCall, "wallet");
      checkDaily(daily, dailyUsed, "wallet");

      if (this.agentKey !== null) {
        const a = this.agentKey.attestation;
        const subMax = parseSompiString(a.maxPerPaymentSompi, "agent maxPerPaymentSompi");
        const subDaily = parseSompiString(a.dailyCapSompi, "agent dailyCapSompi");
        if (!Array.isArray(a.allowedSlugs) || a.allowedSlugs.some((s) => typeof s !== "string")) return invalid();
        if (a.allowedSlugs.length > 0 && !a.allowedSlugs.includes("pay-any-invoice")) {
          throw new PolicyError("The agent subkey is not authorized to pay external invoices.");
        }
        checkCall(subMax, "agent subkey");
        checkDaily(subDaily, this.ledger.getUsage24h({ agentKeyId: this.agentKey.agentKeyId }).usedSompi, "agent subkey");
      }

      // Reload current operator caps so a file that became malformed fails closed.
      const configs = [this.#agentCaps];
      if (!this.#preloadedAgentCaps) configs.push(loadAgentCapsConfig(env, this.ledger.filePath));
      const ids = this.activeAgentIdentity().lookupIds;
      for (const config of configs) {
        if (!(config.agents instanceof Map)) return invalid();
        const entries = [...config.agents.values()];
        if (config.defaultCaps !== null) entries.push(config.defaultCaps);
        for (const entry of entries) {
          if (typeof entry !== "object" || entry === null) return invalid();
          if (entry.maxPerCallSompi === undefined && entry.dailyLimitSompi === undefined) return invalid();
          if (entry.maxPerCallSompi !== undefined && !valid(entry.maxPerCallSompi)) return invalid();
          if (entry.dailyLimitSompi !== undefined && !valid(entry.dailyLimitSompi)) return invalid();
        }
        const entry = lookupAgentCaps(config, ids);
        if (entry !== null) {
          const usage = this.ledger.getScopedUsageUtcDay(this.agentScopeMatcher());
          if (entry.maxPerCallSompi !== undefined) checkCall(entry.maxPerCallSompi, "per agent");
          if (entry.dailyLimitSompi !== undefined) {
            checkDaily(entry.dailyLimitSompi, usage.committedSompi + usage.reservedSompi, "per agent UTC");
          }
        }
      }
      if (this.#serverLimitsError !== null) throw new PolicyError(this.#serverLimitsError);
      if (amount > 0n) this.assertAgentCapsAllow(amount);
    } catch (err) {
      if (err instanceof PolicyError) throw err;
      return invalid();
    }
  }

  /** Read only budget status for the active agent key. Never returns secrets. */
  async getBudgetStatus(): Promise<Record<string, unknown>> {
    const ident = this.activeAgentIdentity();
    return this.ledger.withLock(async () => {
      const budget = await this.resolveAgentBudget();
      const usage = this.ledger.getScopedUsageUtcDay(this.agentScopeMatcher());
      const localUsed = usage.committedSompi + usage.reservedSompi;
      let used = localUsed;
      if (budget.server !== null && budget.server.spentTodaySompi > used) used = budget.server.spentTodaySompi;
      const daily = budget.daily.sompi;
      const remaining = daily === null ? null : daily > used ? daily - used : 0n;
      const local = this.localAgentCaps();
      let paymentBlockedReason: string | null = null;
      if (this.#agentBudgetKey !== null && budget.server === null && !budget.localExplicit) {
        paymentBlockedReason = AGENT_BUDGET_NO_LOCAL_CAPS_REASON;
      }
      return {
        agent: { kind: ident.kind, id: ident.id, label: ident.label },
        dateUtc: usage.dateUtc,
        perCallCap: {
          sompi: budget.perCall.sompi !== null ? budget.perCall.sompi.toString() : null,
          kas: budget.perCall.sompi !== null ? sompiToKas(budget.perCall.sompi) : null,
          source: budget.perCall.source,
        },
        dailyCap: {
          sompi: daily !== null ? daily.toString() : null,
          kas: daily !== null ? sompiToKas(daily) : null,
          source: budget.daily.source,
          window: "utc_day",
        },
        localCaps: {
          perAgentPerCallKas: local.perCall !== undefined ? sompiToKas(local.perCall) : null,
          perAgentDailyLimitKas: local.daily !== undefined ? sompiToKas(local.daily) : null,
          perAgentEntry: local.explicit,
          walletPolicyMaxPerPaymentKas: this.policy.raw.maxPerPaymentKas,
          walletPolicyDailyCapKas: this.policy.raw.dailyCapKas,
        },
        serverLimits:
          budget.server === null
            ? null
            : {
                status: budget.server.status,
                maxPerCallSompi: budget.server.maxPerCallSompi >= 0n ? budget.server.maxPerCallSompi.toString() : null,
                dailyLimitSompi: budget.server.dailyLimitSompi >= 0n ? budget.server.dailyLimitSompi.toString() : null,
                spentTodaySompi: budget.server.spentTodaySompi.toString(),
              },
        serverLookup: this.#agentBudgetKey === null ? "not_applicable" : budget.server === null ? "unavailable" : "available",
        spentTodaySompi: usage.committedSompi.toString(),
        spentTodayKas: sompiToKas(usage.committedSompi),
        reservedSompi: usage.reservedSompi.toString(),
        reservedKas: sompiToKas(usage.reservedSompi),
        remainingSompi: remaining !== null ? remaining.toString() : null,
        remainingKas: remaining !== null ? sompiToKas(remaining) : null,
        paymentBlockedReason,
      };
    });
  }

  async getWalletStatus(): Promise<WalletStatusResult> {
    const usage = this.getDailyUsage();
    const headroom = computeSpendHeadroom(this.policy, usage.usedSompi, usage.txCount);
    const balanceSompi = await this.fetchOnChainBalanceSompi();
    const agentKeySummary = this.getActiveAgentKeySummary();

    return {
      address: this.key.address,
      network: this.network,
      caipNetwork: NETWORK_CONFIG[this.network].caip,
      gatewayUrl: this.gatewayUrl,
      balanceSompi: balanceSompi !== null ? balanceSompi.toString() : null,
      balanceKas: balanceSompi !== null ? sompiToKas(balanceSompi) : null,
      policy: {
        maxPerPaymentKas: this.policy.raw.maxPerPaymentKas,
        dailyCapKas: this.policy.raw.dailyCapKas,
        allowlistMode: this.policy.raw.allowlistMode,
        allowedSlugs: [...this.policy.raw.allowedSlugs],
      },
      spend24h: {
        usedSompi: headroom.dailyUsedSompi,
        usedKas: headroom.dailyUsedKas,
        remainingSompi: headroom.dailyRemainingSompi,
        remainingKas: headroom.dailyRemainingKas,
        txCount: headroom.txCount24h,
      },
      mode: this.agentKey ? "agent-sub-key" : "treasury-wallet",
      agentKey: agentKeySummary,
    };
  }

  getLedgerSummary(filter?: { agentKeyId?: string }): AgentLedgerSummaryResult {
    return buildAgentLedgerSummary({
      spendLedger: this.ledger,
      earnLedger: this.earnLedger,
      policy: this.policy,
      mode: this.agentKey ? "agent-sub-key" : "treasury-wallet",
      activeAgentKey: this.getActiveAgentKeySummary(),
      filterAgentKeyId: filter?.agentKeyId,
    });
  }

  private async fetchOnChainBalanceSompi(): Promise<bigint | null> {
    try {
      const response = await this.safeFetch(
        `${this.kaspaApiUrl}/addresses/${encodeURIComponent(this.key.address)}/balance`,
        {
          method: "GET",
          headers: { Accept: "application/json" },
        },
      );
      if (!response.ok) return null;
      const data = (await response.json()) as unknown;
      if (isRecord(data) && (typeof data.balance === "number" || typeof data.balance === "string")) {
        const str = String(data.balance);
        if (/^[0-9]+$/.test(str)) {
          return BigInt(str);
        }
      }
      return null;
    } catch {
      return null;
    }
  }

  private activeVaultScope(): string {
    return this.agentKey !== null ? `agent:${this.agentKey.agentKeyId}` : "treasury";
  }

  /** Open/register a non-custodial Streaming Micro-Call Vault UTXO under Agent Wallet guardrails. */
  async vaultOpen(params: {
    vaultId: string;
    covenantId: string;
    utxoTxid: string;
    utxoVout: number;
    sellerPubkey: string;
    capacitySompi: string | number | bigint;
    expiryDaa: string | number | bigint;
    closeBufferDaa?: string | number | bigint;
    sessionCapSompi?: string | number | bigint | null;
  }): Promise<VaultPublicStatus> {
    this.assertAgentKeyActive();
    const capacitySompi = parsePositiveBigIntSompi(params.capacitySompi, "capacitySompi");
    const expiryDaa = parsePositiveBigIntSompi(params.expiryDaa, "expiryDaa");
    const closeBufferDaa =
      params.closeBufferDaa !== undefined
        ? parseNonNegativeBigInt(params.closeBufferDaa, "closeBufferDaa")
        : undefined;
    const sessionCapSompi =
      params.sessionCapSompi !== undefined && params.sessionCapSompi !== null
        ? parsePositiveBigIntSompi(params.sessionCapSompi, "sessionCapSompi")
        : null;
    return this.vaultStore.openVault({
      vaultId: params.vaultId,
      ownerScope: this.activeVaultScope(),
      covenantId: params.covenantId,
      network: this.network,
      utxoTxid: params.utxoTxid,
      utxoVout: params.utxoVout,
      buyerPubkey: this.key.publicKeyHex,
      sellerPubkey: params.sellerPubkey,
      capacitySompi,
      expiryDaa,
      ...(closeBufferDaa !== undefined ? { closeBufferDaa } : {}),
      sessionCapSompi,
      maxDailyCapSompi: this.policy.dailyCapSompi,
      // Read inside the vault store lock so concurrent opens cannot both pass on a stale spend figure.
      existingDailySpendSompi: () =>
        this.agentKey !== null
          ? this.ledger.getUsage24h({ agentKeyId: this.agentKey.agentKeyId }).usedSompi
          : this.ledger.getUsage24h().usedSompi,
    });
  }

  /** Check status of a registered non-custodial covenant vault (enforcing sub-key/owner isolation). */
  async vaultCheck(vaultId: string): Promise<VaultPublicStatus> {
    this.assertAgentKeyActive();
    return this.vaultStore.checkVault(vaultId, this.activeVaultScope());
  }

  /** Sign the next cumulative streaming voucher locally (zero L1 tx per call). */
  async vaultSignVoucher(params: {
    vaultId: string;
    priceSompi: string | number | bigint;
    responseSha256: string;
    currentDaa: string | number | bigint;
  }): Promise<{
    vaultId: string;
    covenantId: string;
    sequence: number;
    cumulativeSettledSompi: string;
    responseSha256: string;
    buyerSig: string;
    batchVoucherSig: string;
  }> {
    this.assertAgentKeyActive();
    return this.vaultStore.signNextStreamingVoucher({
      vaultId: params.vaultId,
      ownerScope: this.activeVaultScope(),
      signDigest: (digest32) => this.key.signDigest(digest32),
      priceSompi: parsePositiveBigIntSompi(params.priceSompi, "priceSompi"),
      responseSha256: params.responseSha256,
      currentDaa: parseNonNegativeBigInt(params.currentDaa, "currentDaa"),
      maxPerPaymentSompi: this.policy.maxPerPaymentSompi,
    });
  }

  /** Close a covenant vault via coop_close, batch_close, or timeout refund (signed locally, non-custodial). */
  async vaultClose(params: {
    vaultId: string;
    closePath: VaultClosePath;
    settledSompi?: string | number | bigint;
    currentDaa?: string | number | bigint;
  }): Promise<VaultCloseOutput> {
    this.assertAgentKeyActive();
    const settledSompi =
      params.settledSompi !== undefined ? parsePositiveBigIntSompi(params.settledSompi, "settledSompi") : undefined;
    const currentDaa =
      params.currentDaa !== undefined ? parseNonNegativeBigInt(params.currentDaa, "currentDaa") : undefined;
    return this.vaultStore.closeVault({
      vaultId: params.vaultId,
      ownerScope: this.activeVaultScope(),
      signDigest: (digest32) => this.key.signDigest(digest32),
      closePath: params.closePath,
      ...(settledSompi !== undefined ? { settledSompi } : {}),
      ...(currentDaa !== undefined ? { currentDaa } : {}),
    });
  }
}

function collectResponseHeaders(headers: Headers): Record<string, string> {
  const out: Record<string, string> = {};
  headers.forEach((value, key) => {
    out[key] = value;
  });
  return out;
}

async function readResponseBody(response: Response): Promise<unknown> {
  const text = await response.text();
  if (text.length === 0) return null;
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

export { buildX402SignatureHeader };

/** Convenience standalone helper wrapping KasGateAgentClient.fundAndPay(). */
export async function fundAndPay(
  client: KasGateAgentClient,
  params: FundAndPayOptions,
): Promise<FundAndPayResult> {
  return client.fundAndPay(params);
}

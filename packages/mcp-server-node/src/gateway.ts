/** KasGate HTTP 402 / MPP Agent Wallet client with fail-closed policy enforcement. */

import { createHash } from "node:crypto";
import type { KaspaAgentKey } from "./crypto.js";
import {
  computeSpendHeadroom,
  evaluatePolicy,
  isSlugAllowed,
  PolicyError,
  type ParsedPolicy,
} from "./policy.js";
import {
  buildMppAuthorizationHeader,
  buildX402SignatureHeader,
  parse402Challenges,
  parsePaymentReceipt,
  ProtocolError,
} from "./protocol.js";
import { sompiToKas } from "./sompi.js";
import type { SpendLedger } from "./storage.js";
import {
  NETWORK_CONFIG,
  type DirectoryEntry,
  type HttpMethod,
  type NetworkName,
  type PaidCallResult,
  type Parsed402Challenges,
  type PaymentRail,
  type QuoteResult,
  type WalletStatusResult,
} from "./types.js";
import {
  buildEndpointUrl,
  sanitizeRequestHeaders,
  validateGatewayUrl,
  validateHttpMethod,
  validateSlug,
  validateSubpath,
} from "./validation.js";

export type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

export interface PaymentSettlementInput {
  slug: string;
  url: string;
  method: HttpMethod;
  bodyText: string | undefined;
  challenges: Parsed402Challenges;
  key: KaspaAgentKey;
}

export interface PaymentSettlementHeaders {
  rail: PaymentRail;
  headers: Record<string, string>;
  txid?: string | null;
  reference?: string | null;
}

export type PaymentSettlementProvider = (
  input: PaymentSettlementInput,
) => Promise<PaymentSettlementHeaders>;

export interface KasGateAgentClientOptions {
  key: KaspaAgentKey;
  policy: ParsedPolicy;
  ledger: SpendLedger;
  gatewayUrl?: string;
  kaspaApiUrl?: string;
  fetch?: FetchLike;
  paymentProvider?: PaymentSettlementProvider;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function sha256Hex(bodyText: string | undefined): string {
  const bytes = bodyText === undefined ? Buffer.alloc(0) : Buffer.from(bodyText, "utf8");
  return createHash("sha256").update(bytes).digest("hex");
}

function buildPrepaidPaymentMessage(input: {
  domain: string;
  address: string;
  slug: string;
  method: string;
  path: string;
  bodyHash: string;
  nonce: string;
}): string {
  return [
    "KasGate",
    `Domain: ${input.domain}`,
    "Purpose: prepaid-payment",
    `Address: ${input.address}`,
    `Slug: ${input.slug}`,
    `Method: ${input.method}`,
    `Path: ${input.path}`,
    `Body-SHA256: ${input.bodyHash}`,
    `Nonce: ${input.nonce}`,
  ].join("\n");
}

/**
 * Default settlement provider: signs MPP intent="session" (prepaid) challenges natively using the
 * local Kaspa Schnorr key, or instructs the caller if an L1 charge transaction broadcaster is needed.
 */
export const defaultPaymentProvider: PaymentSettlementProvider = async (input) => {
  const { challenges, key, slug, method, url, bodyText } = input;

  if (challenges.mppSession && challenges.mppSession.sessionDetails) {
    const parsedUrl = new URL(url);
    const nonce = challenges.mppSession.sessionDetails.nonce;
    const message = buildPrepaidPaymentMessage({
      domain: challenges.mppSession.realm || parsedUrl.host,
      address: key.address,
      slug,
      method,
      path: parsedUrl.pathname,
      bodyHash: sha256Hex(bodyText),
      nonce,
    });
    const signature = key.signMessage(message);
    const authHeader = buildMppAuthorizationHeader(challenges.mppSession, {
      type: "prepaid",
      nonce,
      signature,
      payerAddress: key.address,
    });
    return {
      rail: "mpp-session",
      headers: { Authorization: authHeader },
      reference: nonce,
    };
  }

  if (challenges.mppCharge && challenges.mppCharge.chargeDetails) {
    throw new ProtocolError(
      `Endpoint "${slug}" requires an on-chain Kaspa L1 charge (${sompiToKas(challenges.mppCharge.amountSompi)} KAS to ${challenges.mppCharge.recipient}). Fund your prepaid session or configure a Kaspa L1 transaction signer.`,
    );
  }

  if (challenges.x402) {
    throw new ProtocolError(
      `Endpoint "${slug}" requires an on-chain x402 Kaspa transaction (${sompiToKas(challenges.x402.amountSompi)} KAS to ${challenges.x402.payTo}). Configure a Kaspa L1 transaction signer.`,
    );
  }

  throw new ProtocolError("No supported Kaspa payment rail was advertised in the HTTP 402 response");
};

export class KasGateAgentClient {
  readonly key: KaspaAgentKey;
  readonly policy: ParsedPolicy;
  readonly ledger: SpendLedger;
  readonly network: NetworkName;
  readonly gatewayUrl: string;
  readonly kaspaApiUrl: string;
  readonly #fetch: FetchLike;
  readonly #paymentProvider: PaymentSettlementProvider;

  constructor(options: KasGateAgentClientOptions) {
    this.key = options.key;
    this.policy = options.policy;
    this.ledger = options.ledger;
    this.network = options.key.network;
    const netCfg = NETWORK_CONFIG[this.network];
    this.gatewayUrl = validateGatewayUrl(options.gatewayUrl ?? netCfg.defaultGatewayUrl);
    this.kaspaApiUrl = validateGatewayUrl(options.kaspaApiUrl ?? netCfg.kaspaApiUrl);
    this.#fetch = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
    this.#paymentProvider = options.paymentProvider ?? defaultPaymentProvider;
  }

  async listDirectory(params?: { search?: string; category?: string }): Promise<DirectoryEntry[]> {
    const response = await this.#fetch(`${this.gatewayUrl}/v1/directory`, {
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

    const response = await this.#fetch(url, {
      method,
      headers: { Accept: "application/json" },
    });

    const usage = this.ledger.getUsage24h();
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
    const policyEval = evaluatePolicy({
      slug,
      amountSompi: challenges.quotedAmountSompi,
      policy: this.policy,
      dailyUsedSompi: usage.usedSompi,
    });

    return {
      slug,
      subpath,
      url,
      status: 402,
      paymentRequired: true,
      priceSompi: challenges.quotedAmountSompi.toString(),
      priceKas: sompiToKas(challenges.quotedAmountSompi),
      network: challenges.network,
      recipient: challenges.recipient,
      availableRails: challenges.availableRails,
      policy: policyEval,
      spendHeadroom: headroom,
    };
  }

  async callPaidEndpoint(params: {
    slug: string;
    subpath?: string;
    method?: HttpMethod;
    body?: unknown;
    headers?: Record<string, string>;
  }): Promise<PaidCallResult> {
    const slug = validateSlug(params.slug);
    const subpath = validateSubpath(params.subpath);
    const method = validateHttpMethod(params.method);
    const cleanHeaders = sanitizeRequestHeaders(params.headers);
    const url = buildEndpointUrl(this.gatewayUrl, slug, subpath);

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
    };
    if (bodyText !== undefined && !Object.keys(requestHeaders).some((k) => k.toLowerCase() === "content-type")) {
      requestHeaders["Content-Type"] = "application/json";
    }

    const probeResponse = await this.#fetch(url, {
      method,
      headers: requestHeaders,
      ...(bodyText !== undefined && method !== "GET" ? { body: bodyText } : {}),
    });

    if (probeResponse.status !== 402) {
      const usage = this.ledger.getUsage24h();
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

    const challenges = parse402Challenges(probeResponse.headers, probeJson);
    const expectedCaip = NETWORK_CONFIG[this.network].caip;
    if (challenges.network !== expectedCaip) {
      throw new ProtocolError(
        `Challenge network mismatch: wallet is configured for ${expectedCaip} but endpoint advertised ${challenges.network}`,
      );
    }

    // Fail closed on per-payment cap and rolling 24h daily cap BEFORE signing or spending
    const usageBefore = this.ledger.getUsage24h();
    const evaluation = evaluatePolicy({
      slug,
      amountSompi: challenges.quotedAmountSompi,
      policy: this.policy,
      dailyUsedSompi: usageBefore.usedSompi,
    });
    if (!evaluation.allowed) {
      throw new PolicyError(`Payment blocked by wallet policy: ${evaluation.reasons.join("; ")}`);
    }

    // Build signed payment credential via provider (MPP preferred, x402 supported)
    const settlement = await this.#paymentProvider({
      slug,
      url,
      method,
      bodyText,
      challenges,
      key: this.key,
    });

    // Atomically commit spend to 0600 ledger BEFORE submitting payment so restarts cannot reset the daily cap
    this.ledger.recordSpend({
      slug,
      amountSompi: challenges.quotedAmountSompi,
      rail: settlement.rail,
      reference: settlement.reference ?? settlement.txid ?? null,
    });

    const paidResponse = await this.#fetch(url, {
      method,
      headers: {
        ...requestHeaders,
        ...settlement.headers,
      },
      ...(bodyText !== undefined && method !== "GET" ? { body: bodyText } : {}),
    });

    const parsedReceipt = parsePaymentReceipt(paidResponse.headers);
    const usageAfter = this.ledger.getUsage24h();

    return {
      slug,
      url,
      status: paidResponse.status,
      headers: collectResponseHeaders(paidResponse.headers),
      body: await readResponseBody(paidResponse),
      payment: {
        rail: settlement.rail,
        txid: parsedReceipt.txid ?? settlement.txid ?? null,
        reference: parsedReceipt.reference ?? settlement.reference ?? null,
        amountSompi: challenges.quotedAmountSompi.toString(),
        amountKas: sompiToKas(challenges.quotedAmountSompi),
        receipt: parsedReceipt.receipt,
        receiptPresent: parsedReceipt.receipt !== null,
      },
      spendHeadroom: computeSpendHeadroom(this.policy, usageAfter.usedSompi, usageAfter.txCount),
    };
  }

  async getWalletStatus(): Promise<WalletStatusResult> {
    const usage = this.ledger.getUsage24h();
    const headroom = computeSpendHeadroom(this.policy, usage.usedSompi, usage.txCount);
    const balanceSompi = await this.fetchOnChainBalanceSompi();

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
    };
  }

  private async fetchOnChainBalanceSompi(): Promise<bigint | null> {
    try {
      const response = await this.#fetch(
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

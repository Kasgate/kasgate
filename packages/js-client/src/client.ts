/** Drop-in fetch client that pays KasGate HTTP 402 challenges on kaspa:testnet-10. */

import { discover, type DiscoverOptions, type DiscoverResult } from "./catalog.js";
import { SpendBudget, type BudgetSnapshot } from "./budget.js";
import { decodeChallenge, validateChallenge } from "./challenge.js";
import {
  BALANCE_PATH,
  CREDIT_CHALLENGE_PATH,
  CREDIT_STATUS_PATH,
  DEFAULT_CREDIT_PAGE_BUDGET,
  DEFAULT_MAX_NETWORK_FEE_SOMPI,
  DEFAULT_MAX_PRICE_SOMPI,
  DEFAULT_MAX_REDELIVERIES,
  DEFAULT_MAX_SIGNATURE_HEADER_BYTES,
  DEFAULT_MIN_OUTPUT_SOMPI,
  DEFAULT_PAID_READ_TIMEOUT_MS,
  DIRECTORY_PATH,
  GATEWAY_MAX_HEADER_BYTES,
  HEADER_BALANCE_SIGNATURE,
  HEADER_BALANCE_TIMESTAMP,
  HEADER_CREDIT,
  HEADER_PAYMENT_RESPONSE,
  HEADER_PAYMENT_SIGNATURE,
  HEADER_RECEIPT,
  HEADER_RESPONSE_HASH,
  RECEIPTS_PATH,
  HEADER_TRIAL_OFFER,
  HEADER_TRIAL_RECEIPT,
  IDEMPOTENT_METHODS,
  MANIFEST_TIMEOUT_MS,
  MAX_CREDIT_PAGE_BUDGET,
  MAX_RETRY_AFTER_SECONDS,
  MAX_STATUS_CREDITS,
  NETWORK_TESTNET,
  PREPAID_BALANCE_READ_PURPOSE,
  PREPAID_REFUNDS_READ_PURPOSE,
  REFUND_STATUS_PATH,
  TRIAL_CHALLENGE_PATH,
  TRIAL_STATUS_PATH,
} from "./constants.js";
import {
  ConfigurationError,
  InvalidBalanceSignatureError,
  InvalidChallengeError,
  NetworkMismatchError,
  PaymentExpiredError,
  PaymentReceiptError,
  PaymentRejectedError,
  PaymentStatusUnknownError,
  PaymentReplayedError,
  ReceiptInvalid,
  ReceiptMissing,
  ResponseHashMismatchError,
  TransactionBuildError,
  errorDetails,
  errorDetailsFromText,
} from "./errors.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex } from "@noble/hashes/utils.js";
import { BuyerKey } from "./keys.js";
import {
  isChannelReceipt,
  parseDeliveryReceipt,
  pickHeaderOrTrailerReceipt,
  verifyReceipt,
  type ReceiptSigningPubkey,
  type SignedReceipt,
  type VerifyReceiptBind,
} from "./receipt.js";
import {
  creditStatusRequestBody,
  judgeCredit,
  observeCredit,
  parseBuyerCreditStatus,
  parseCreditStatusChallenge,
  validateCreditChallenge,
  validateCreditStatusRequest,
  type BuyerCreditStatus,
  type CreditConfirmation,
  type CreditObservation,
  type FailedDeliveryCreditHint,
} from "./credit.js";
import {
  type BuiltPayment,
  type PaymentBuilder,
  type UtxoEntry,
  createPaymentBuilder,
} from "./payment.js";
import { type KaspaWasm, createRpcUtxoProvider } from "./kaspa.js";
import {
  parsePrepaidBalance,
  parsePrepaidRefund,
  prepaidBodyHash,
  slugOf,
  type PrepaidBalance,
  type PrepaidRefund,
} from "./prepaid.js";
import {
  decodeHeaderBytes,
  kasToSompi,
  payerProofMessage,
  paymentResponseFromHeader,
  paymentSignatureToHeader,
  totalSompi,
  type PaymentRequired,
} from "./protocol.js";
import {
  parseTrialChallenge,
  parseTrialStatus,
  trialCallToHeader,
  trialReceiptFromHeader,
  validateTrialChallenge,
  type TrialReceipt,
  type TrialStatus,
} from "./trials.js";

export interface PaymentReceipt {
  txId: string;
  network: string;
  payerAddress: string;
  payTo: string;
  feeTo: string;
  amountSompi: bigint;
  merchantSompi: bigint;
  feeSompi: bigint;
  networkFeeSompi: bigint;
  usdValueAtSettlement: string;
  responseSha256: string;
  responseHashHeader: string | null;
  responseHashMatch: boolean | null;
}

export interface KasGateResponse {
  raw: Response;
  status: number;
  ok: boolean;
  url: string;
  headers: Headers;
  bodyBytes: Uint8Array;
  headerReceipt?: string | null;
  trailerReceipt?: string | null;
  receipt?: PaymentReceipt;
  trialReceipt?: TrialReceipt;
  credit?: CreditObservation;
  json(): Promise<unknown>;
  text(): Promise<string>;
}

export type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;
export type UtxoProvider = (address: string) => Promise<UtxoEntry[]>;

export interface RequestOptions {
  headers?: Headers | Record<string, string>;
  body?: string | Uint8Array;
  maxSpendKas?: string | number;
  maxPriceKas?: string | number;
  expectedPayTo?: string;
  signal?: AbortSignal;
}


export interface KasGateClientOptions {
  network?: string;
  maxPriceSompi?: bigint | number;
  maxSpendSompi?: bigint | number;
  sessionBudgetSompi?: bigint | number;
  maxNetworkFeeSompi?: bigint | number;
  minOutputSompi?: bigint | number | null;
  maxRedeliveries?: number;
  pinnedFeeTo?: string;
  useFreeTrials?: boolean;
  autoConfirmCredit?: boolean;
  creditPageBudget?: number;
  maxSignatureHeaderBytes?: number;
  unavailableRetryDelayMs?: number;
  utxoProvider?: UtxoProvider;
  paymentBuilder?: PaymentBuilder;
  /** A loaded Kaspa WASM SDK (default: the official SDK folder named by KASPA_WASM_PATH, imported on first payment). */
  kaspa?: KaspaWasm;
  /** wRPC URL for UTXO lookups (default: the public Resolver for testnet-10). */
  rpcUrl?: string;
  fetch?: FetchLike;
  verifyResponseHash?: boolean;
  verifyReceipt?: boolean;
  receiptSigningPubkey?: string;
  receiptSigningPubkeys?: ReceiptSigningPubkey[];
  /** Read timeout for the request that carries PAYMENT-SIGNATURE (settle + upstream + margin). */
  paidReadTimeoutMs?: number;
}

function isAbortError(err: unknown): boolean {
  if (!(err instanceof Error)) return false;
  // AbortSignal.timeout() rejects with a DOMException named TimeoutError; user aborts use AbortError.
  return err.name === "AbortError" || err.name === "TimeoutError";
}

function isAmbiguousSignedRequestError(err: unknown): boolean {
  return isAbortError(err) || err instanceof TypeError;
}

export type CombinedAbort = { signal: AbortSignal; cleanup: () => void };

function timeoutAbortReason(): DOMException {
  return new DOMException("The operation was aborted due to timeout", "TimeoutError");
}

/**
 * Combine a user abort signal with a paid-request timeout budget without AbortSignal.any.
 * Removes the user-signal listener and clears the timer on abort or when cleanup() is called
 * (request completion), so a reused user signal does not accumulate listeners.
 */
export function combineAbortSignals(userSignal: AbortSignal, timeoutMs: number): CombinedAbort {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let cleaned = false;
  const cleanup = () => {
    if (cleaned) return;
    cleaned = true;
    if (timer !== undefined) {
      clearTimeout(timer);
      timer = undefined;
    }
    userSignal.removeEventListener("abort", onUserAbort);
  };
  const onUserAbort = () => {
    const reason = userSignal.reason;
    cleanup();
    if (!controller.signal.aborted) controller.abort(reason);
  };
  if (userSignal.aborted) {
    return { signal: userSignal, cleanup: () => {} };
  }
  userSignal.addEventListener("abort", onUserAbort);
  if (userSignal.aborted) {
    onUserAbort();
    return { signal: controller.signal, cleanup };
  }
  timer = setTimeout(() => {
    cleanup();
    if (!controller.signal.aborted) controller.abort(timeoutAbortReason());
  }, timeoutMs);
  return { signal: controller.signal, cleanup };
}

function isKasGateResponse(value: Response | KasGateResponse): value is KasGateResponse {
  return "bodyBytes" in value && "raw" in value && value.raw instanceof Response;
}

async function wrap(response: Response, extra: Partial<KasGateResponse> = {}): Promise<KasGateResponse> {
  const bodyBytes = new Uint8Array(await response.arrayBuffer());
  const text = new TextDecoder().decode(bodyBytes);
  let trailerReceipt: string | null = null;
  const trailers = (response as Response & { trailers?: Promise<Headers> }).trailers;
  if (trailers !== undefined) {
    try {
      trailerReceipt = (await trailers).get(HEADER_RECEIPT);
    } catch {
      trailerReceipt = null;
    }
  }
  const headerReceipt = response.headers.get(HEADER_RECEIPT);
  return {
    raw: response,
    status: response.status,
    ok: response.ok,
    url: response.url || extra.url || "",
    headers: response.headers,
    bodyBytes,
    headerReceipt,
    trailerReceipt,
    json: async () => JSON.parse(text) as unknown,
    text: async () => text,
    ...extra,
  };
}

function parseEncodedReceipt(raw: string | null | undefined): SignedReceipt | undefined {
  if (!raw) return undefined;
  try {
    return parseDeliveryReceipt(new TextDecoder().decode(decodeHeaderBytes(raw)));
  } catch (err) {
    if (err instanceof ReceiptInvalid) throw err;
    throw new ReceiptInvalid(
      `X-KasGate-Receipt cannot be decoded: ${err instanceof Error ? err.message : String(err)}`,
    );
  }
}

const RESPONSE_HASH_RE = /^[0-9a-f]{64}$/;

function settlementHash(
  body: Uint8Array,
  header: string | null,
  verify: boolean,
): { responseSha256: string; responseHashHeader: string | null; responseHashMatch: boolean | null } {
  const digest = bytesToHex(sha256(body));
  if (header === null) {
    return { responseSha256: digest, responseHashHeader: null, responseHashMatch: null };
  }
  const match = header === digest;
  if (verify && (!RESPONSE_HASH_RE.test(header) || !match)) {
    throw new ResponseHashMismatchError(digest, header);
  }
  return { responseSha256: digest, responseHashHeader: header, responseHashMatch: match };
}

function headerMap(init?: Headers | Record<string, string>): Headers {
  return new Headers(init);
}

function asBigint(value: bigint | number | undefined, fallback: bigint, label: string): bigint {
  if (value === undefined) return fallback;
  if (typeof value === "bigint") {
    if (value <= 0n) throw new ConfigurationError(`${label} must be a positive integer`);
    return value;
  }
  if (!Number.isInteger(value) || value <= 0) {
    throw new ConfigurationError(`${label} must be a positive integer`);
  }
  return BigInt(value);
}

function originOf(url: string): string {
  const parsed = new URL(url);
  return `${parsed.protocol}//${parsed.host}`;
}

function domainOf(url: string): string {
  return new URL(url).host.toLowerCase();
}

function pathOf(url: string): string {
  const parsed = new URL(url);
  return `${parsed.pathname}${parsed.search}`;
}

function absoluteUrl(url: string): string {
  return new URL(url).toString();
}

export function receiptOf(response: KasGateResponse): PaymentReceipt | undefined {
  return response.receipt;
}

export function trialReceiptOf(response: KasGateResponse): TrialReceipt | undefined {
  return response.trialReceipt;
}

export function creditOf(response: KasGateResponse): CreditObservation | undefined {
  return response.credit;
}

export class KasGateClient {
  readonly address: string;
  readonly network: string;
  readonly maxPriceSompi: bigint;
  readonly maxNetworkFeeSompi: bigint;
  readonly minOutputSompi: bigint | null;
  readonly maxRedeliveries: number;
  readonly useFreeTrials: boolean;
  readonly autoConfirmCredit: boolean;
  readonly verifyResponseHash: boolean;
  readonly verifyReceiptFlag: boolean;
  readonly receiptSigningPubkey: string | null;
  readonly receiptSigningPubkeys: ReceiptSigningPubkey[] | null;
  readonly creditPageBudget: number;
  readonly maxSignatureHeaderBytes: number;
  readonly pinnedFeeTo: string | null;
  readonly budget: SpendBudget | null;
  readonly paidReadTimeoutMs: number;

  readonly #key: BuyerKey;
  readonly #fetch: FetchLike;
  readonly #utxoProvider: UtxoProvider;
  readonly #paymentBuilder: PaymentBuilder;
  readonly #unavailableRetryDelayMs: number | undefined;
  readonly #manifestFloors = new Map<string, bigint>();
  #lastRefundsReadTimestamp = 0;
  #payChain: Promise<void> = Promise.resolve();

  constructor(privateKeyHex: string, options: KasGateClientOptions = {}) {
    const network = options.network ?? NETWORK_TESTNET;
    if (network !== NETWORK_TESTNET) {
      throw new NetworkMismatchError(
        `this client pays only on ${NETWORK_TESTNET}; refused network ${network}`,
      );
    }
    const maxPrice = asBigint(
      options.maxSpendSompi ?? options.maxPriceSompi,
      DEFAULT_MAX_PRICE_SOMPI,
      "max_price_sompi",
    );
    const maxNetworkFeeSompi =
      options.maxNetworkFeeSompi === undefined
        ? DEFAULT_MAX_NETWORK_FEE_SOMPI
        : typeof options.maxNetworkFeeSompi === "bigint"
          ? options.maxNetworkFeeSompi
          : BigInt(options.maxNetworkFeeSompi);
    if (maxNetworkFeeSompi < 0n) {
      throw new ConfigurationError("max_network_fee_sompi must be >= 0 and min_output_sompi >= 1");
    }
    if (options.minOutputSompi !== undefined && options.minOutputSompi !== null) {
      const floor = typeof options.minOutputSompi === "bigint" ? options.minOutputSompi : BigInt(options.minOutputSompi);
      if (floor < 1n) throw new ConfigurationError("max_network_fee_sompi must be >= 0 and min_output_sompi >= 1");
    }
    const maxRedeliveries = options.maxRedeliveries ?? DEFAULT_MAX_REDELIVERIES;
    if (maxRedeliveries < 0) throw new ConfigurationError("max_redeliveries must be >= 0");
    const creditPageBudget = options.creditPageBudget ?? DEFAULT_CREDIT_PAGE_BUDGET;
    if (!Number.isInteger(creditPageBudget) || creditPageBudget < 1 || creditPageBudget > MAX_CREDIT_PAGE_BUDGET) {
      throw new ConfigurationError(`credit_page_budget must be an integer within 1..${MAX_CREDIT_PAGE_BUDGET}`);
    }
    const maxSignatureHeaderBytes = options.maxSignatureHeaderBytes ?? DEFAULT_MAX_SIGNATURE_HEADER_BYTES;
    if (maxSignatureHeaderBytes < 1_000 || maxSignatureHeaderBytes > GATEWAY_MAX_HEADER_BYTES) {
      throw new ConfigurationError(
        `max_signature_header_bytes must be within 1000..${GATEWAY_MAX_HEADER_BYTES}`,
      );
    }

    this.#key = BuyerKey.fromHex(privateKeyHex);
    this.address = this.#key.address;
    this.network = network;
    this.maxPriceSompi = maxPrice;
    this.maxNetworkFeeSompi = maxNetworkFeeSompi;
    this.minOutputSompi =
      options.minOutputSompi === undefined || options.minOutputSompi === null
        ? null
        : typeof options.minOutputSompi === "bigint"
          ? options.minOutputSompi
          : BigInt(options.minOutputSompi);
    this.maxRedeliveries = maxRedeliveries;
    this.useFreeTrials = options.useFreeTrials ?? true;
    this.autoConfirmCredit = options.autoConfirmCredit ?? false;
    this.verifyResponseHash = options.verifyResponseHash ?? false;
    this.verifyReceiptFlag = options.verifyReceipt ?? false;
    this.receiptSigningPubkey = options.receiptSigningPubkey ?? null;
    this.receiptSigningPubkeys = options.receiptSigningPubkeys ?? null;
    if (this.verifyReceiptFlag && this.receiptSigningPubkey === null && this.receiptSigningPubkeys === null) {
      throw new ConfigurationError("verifyReceipt requires receiptSigningPubkey or receiptSigningPubkeys");
    }
    this.creditPageBudget = creditPageBudget;
    this.maxSignatureHeaderBytes = maxSignatureHeaderBytes;
    const paidReadTimeoutMs = options.paidReadTimeoutMs ?? DEFAULT_PAID_READ_TIMEOUT_MS;
    if (!Number.isFinite(paidReadTimeoutMs) || paidReadTimeoutMs <= 0) {
      throw new ConfigurationError("paidReadTimeoutMs must be a positive number");
    }
    this.paidReadTimeoutMs = paidReadTimeoutMs;
    this.pinnedFeeTo = options.pinnedFeeTo !== undefined ? options.pinnedFeeTo.trim().toLowerCase() : null;
    this.#fetch = options.fetch ?? globalThis.fetch.bind(globalThis);
    this.#utxoProvider =
      options.utxoProvider ??
      createRpcUtxoProvider({
        ...(options.rpcUrl !== undefined ? { rpcUrl: options.rpcUrl } : {}),
        ...(options.kaspa !== undefined ? { kaspa: options.kaspa } : {}),
      });
    this.#paymentBuilder =
      options.paymentBuilder ??
      createPaymentBuilder(this.#key, options.kaspa !== undefined ? { kaspa: options.kaspa } : {});
    this.#unavailableRetryDelayMs = options.unavailableRetryDelayMs;
    if (options.sessionBudgetSompi !== undefined) {
      const cap = asBigint(options.sessionBudgetSompi, maxPrice, "session_budget_sompi");
      this.budget = new SpendBudget(maxPrice, cap);
    } else {
      this.budget = null;
    }
  }

  toString(): string {
    return `KasGateClient(address=${JSON.stringify(this.address)}, network=${JSON.stringify(this.network)}, maxPriceSompi=${this.maxPriceSompi})`;
  }

  toJSON(): string {
    return this.toString();
  }

  budgetSnapshot(): BudgetSnapshot | null {
    return this.budget?.snapshot() ?? null;
  }

  async get(url: string, options: RequestOptions = {}): Promise<KasGateResponse> {
    return this.request("GET", url, options);
  }

  async post(url: string, options: RequestOptions = {}): Promise<KasGateResponse> {
    return this.request("POST", url, options);
  }

  async put(url: string, options: RequestOptions = {}): Promise<KasGateResponse> {
    return this.request("PUT", url, options);
  }

  async patch(url: string, options: RequestOptions = {}): Promise<KasGateResponse> {
    return this.request("PATCH", url, options);
  }

  async delete(url: string, options: RequestOptions = {}): Promise<KasGateResponse> {
    return this.request("DELETE", url, options);
  }


  async discover(gatewayUrl: string, options: Omit<DiscoverOptions, "fetch" | "maxPriceSompi"> = {}): Promise<DiscoverResult> {
    return discover(gatewayUrl, {
      ...options,
      fetch: this.#fetch,
      maxPriceSompi: this.maxPriceSompi,
    });
  }

  async request(method: string, url: string, options: RequestOptions = {}): Promise<KasGateResponse> {
    const response = await this.#paidRequest(method, url, options);
    return this.#observeCredit(response, url);
  }

  async #paidRequest(method: string, url: string, options: RequestOptions): Promise<KasGateResponse> {
    const cap = this.#effectiveCap(options);
    this.#requireReplayable(options);
    const target = absoluteUrl(url);
    let response = await wrap(await this.#send(method, target, options), { url: target });

    if (response.status === 402 && this.useFreeTrials && response.headers.has(HEADER_TRIAL_OFFER)) {
      const tried = await this.#trialCall(method, target, options, false);
      if (tried !== undefined) {
        if (tried.trialReceipt !== undefined || tried.status < 400) return tried;
        if (tried.status === 402) response = tried;
        else response = await wrap(await this.#send(method, target, options), { url: target });
      }
    }

    for (let attempt = 0; attempt < 2; attempt += 1) {
      if (response.status !== 402) return response;
      const challenge = await this.#challengeOf(response);
      if (challenge === undefined) return response;
      const floor = await this.#resolveMinOutput(target);
      const [merchant, fee] = validateChallenge(challenge, {
        network: this.network,
        capSompi: cap,
        minOutputSompi: floor,
        pinnedFeeTo: this.pinnedFeeTo ?? undefined,
        expectedPayTo: options.expectedPayTo,
      });
      try {
        return await this.#serialized(() => this.#payAndRetry(method, target, options, challenge, merchant, fee, floor));
      } catch (err) {
        if (err instanceof PaymentExpiredError && attempt === 0) {
          response = await wrap(await this.#send(method, target, options), { url: target });
          continue;
        }
        throw err;
      }
    }
    throw new PaymentExpiredError(402, "payment_expired", "persistent payment_expired after one rechallenge");
  }

  async #challengeOf(response: KasGateResponse): Promise<PaymentRequired | undefined> {
    let body: unknown;
    if (response.status === 402 && !response.headers.has("PAYMENT-REQUIRED")) {
      try {
        body = await response.json();
      } catch {
        body = undefined;
      }
    }
    return decodeChallenge({ status: response.status, headers: response.headers, body });
  }

  async #payAndRetry(
    method: string,
    url: string,
    options: RequestOptions,
    challenge: PaymentRequired,
    merchant: bigint,
    fee: bigint,
    floor: bigint,
  ): Promise<KasGateResponse> {
    const amount = totalSompi(challenge);
    if (this.budget !== null) await this.budget.reserve(amount);
    let built: BuiltPayment | undefined;
    let retryCleanup: (() => void) | undefined;
    try {
      const utxos = await this.#utxoProvider(this.address);
      const payment = await this.#paymentBuilder({
        payTo: challenge.payTo,
        feeTo: challenge.platformFee.feeTo,
        merchantSompi: merchant,
        feeSompi: fee,
        nonce: challenge.nonce,
        utxos,
        minOutputSompi: floor,
        maxNetworkFeeSompi: this.maxNetworkFeeSompi,
      });
      built = payment;
      const header = this.#signatureHeader(payment, challenge.nonce);
      const headers = headerMap(options.headers);
      headers.set(HEADER_PAYMENT_SIGNATURE, header);
      const retryBudget = this.#paidRetrySignal(options.signal);
      retryCleanup = retryBudget.cleanup;
      const retry: RequestOptions = { ...options, headers, signal: retryBudget.signal };
      let response = await wrap(await this.#send(method, url, retry), { url });
      if (await this.#isNodeUnavailable(response)) {
        await this.#sleep(this.#retryDelay(response));
        response = await wrap(await this.#send(method, url, retry), { url });
      }
      const redeliveries = IDEMPOTENT_METHODS.has(method.toUpperCase()) ? this.maxRedeliveries : 0;
      for (let i = 0; i < redeliveries; i += 1) {
        if (!this.#isUpstreamFailure(response)) break;
        await this.#sleep(this.#retryDelay(response));
        const again = await wrap(await this.#send(method, url, retry), { url });
        if (again.status === 402 || again.status === 409) break;
        response = again;
      }
      const finished = await this.#finish(response, payment, challenge);
      if (this.budget !== null) {
        if (finished.receipt !== undefined) await this.budget.commit(amount);
        else await this.budget.release(amount);
      }
      return finished;
    } catch (err) {
      if (this.budget !== null) await this.budget.release(amount);
      if (built !== undefined && isAmbiguousSignedRequestError(err)) {
        throw PaymentStatusUnknownError.afterSignedRequest(built.txId);
      }
      throw err;
    } finally {
      retryCleanup?.();
    }
  }

  #signatureHeader(built: BuiltPayment, nonce: string): string {
    const proof = this.#key.signMessage(payerProofMessage(nonce, built.txId));
    const header = paymentSignatureToHeader({
      txId: built.txId,
      rawTx: built.rawTx,
      payerAddress: built.payerAddress,
      nonce,
      payerProof: proof,
    });
    if (header.length > this.maxSignatureHeaderBytes) {
      throw new TransactionBuildError(
        `PAYMENT-SIGNATURE is ${header.length} bytes (limit ${this.maxSignatureHeaderBytes}); consolidate the wallet's UTXOs`,
      );
    }
    return header;
  }

  async #finish(
    response: KasGateResponse,
    built: BuiltPayment,
    challenge: PaymentRequired,
  ): Promise<KasGateResponse> {
    const rawReceipt = response.headers.get(HEADER_PAYMENT_RESPONSE);
    const status = response.status;
    if (status === 409) {
      const [code, message] = errorDetailsFromText(await response.text());
      throw new PaymentReplayedError(status, code, message, response.raw);
    }
    if (status === 503 && rawReceipt === null) {
      const [code, message] = errorDetailsFromText(await response.text());
      throw new PaymentRejectedError(status, code, message, response.raw);
    }
    if (status === 402) {
      const [code, message] = errorDetailsFromText(await response.text());
      if (code === "payment_expired") throw new PaymentExpiredError(status, code, message, response.raw);
      throw new PaymentRejectedError(status, code, message, response.raw);
    }
    if (rawReceipt === null) {
      if (status >= 200 && status < 300) {
        throw new PaymentReceiptError(
          "paid request succeeded but the response carries no PAYMENT-RESPONSE header",
          response.raw,
          built.txId,
        );
      }
      return response;
    }
    let parsed;
    try {
      parsed = paymentResponseFromHeader(rawReceipt);
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      throw new PaymentReceiptError(`PAYMENT-RESPONSE cannot be decoded: ${detail}`, response.raw, built.txId);
    }
    if (parsed.txId !== built.txId || parsed.network !== this.network) {
      throw new PaymentReceiptError(
        `PAYMENT-RESPONSE settles txId ${parsed.txId} on ${parsed.network}; expected ${built.txId} on ${this.network}`,
        response.raw,
        built.txId,
      );
    }
    const hash = settlementHash(
      response.bodyBytes,
      response.headers.get(HEADER_RESPONSE_HASH),
      this.verifyResponseHash,
    );
    response.receipt = {
      txId: built.txId,
      network: parsed.network,
      payerAddress: built.payerAddress,
      payTo: challenge.payTo,
      feeTo: challenge.platformFee.feeTo,
      amountSompi: totalSompi(challenge),
      merchantSompi: built.merchantSompi,
      feeSompi: built.feeSompi,
      networkFeeSompi: built.networkFeeSompi,
      usdValueAtSettlement: parsed.usdValueAtSettlement,
      responseSha256: hash.responseSha256,
      responseHashHeader: hash.responseHashHeader,
      responseHashMatch: hash.responseHashMatch,
    };
    await this.#enforceDeliveryReceipt(response, built.txId, parsed.extensions?.kasgate?.receipt);
    return response;
  }


  #deliveryPubkey(): string | ReceiptSigningPubkey[] {
    if (this.receiptSigningPubkeys !== null) return this.receiptSigningPubkeys;
    if (this.receiptSigningPubkey !== null) return this.receiptSigningPubkey;
    throw new ConfigurationError("verifyReceipt requires receiptSigningPubkey or receiptSigningPubkeys");
  }

  async #lookupDeliveryReceipt(response: KasGateResponse, receiptId: string): Promise<SignedReceipt | null> {
    if (!response.url) {
      throw new ReceiptInvalid("receipt lookup failed: response URL is missing");
    }
    const url = new URL(response.url);
    const path = `${RECEIPTS_PATH}/${encodeURIComponent(receiptId)}`;
    const looked = await this.#fetch(`${url.origin}${path}`, { method: "GET" });
    if (looked.status === 404) return null;
    if (looked.status !== 200) {
      throw new ReceiptInvalid(`receipt lookup failed with HTTP ${looked.status}`);
    }
    try {
      return parseDeliveryReceipt(await looked.text());
    } catch (err) {
      if (err instanceof ReceiptInvalid) throw err;
      throw new ReceiptInvalid(`receipt lookup body cannot be decoded: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  #receiptFromHeaderOrTrailer(response: KasGateResponse): SignedReceipt | undefined {
    const headerRaw = response.headerReceipt ?? response.headers.get(HEADER_RECEIPT);
    return pickHeaderOrTrailerReceipt(parseEncodedReceipt(headerRaw), parseEncodedReceipt(response.trailerReceipt));
  }

  async #enforceDeliveryReceipt(response: KasGateResponse, txid: string, nested: unknown): Promise<void> {
    if (!this.verifyReceiptFlag) return;
    let receipt: SignedReceipt | undefined;
    if (nested !== undefined && nested !== null) {
      receipt = parseDeliveryReceipt(nested);
    } else {
      receipt = this.#receiptFromHeaderOrTrailer(response);
    }
    if (receipt === undefined) {
      const looked = await this.#lookupDeliveryReceipt(response, txid);
      if (looked !== null) receipt = looked;
    }
    if (receipt === undefined) {
      throw new ReceiptMissing(
        `kasgate-receipt-v1 is missing from the header, trailer, and GET ${RECEIPTS_PATH}/{txid}`,
      );
    }
    if (isChannelReceipt(receipt)) {
      throw new ReceiptInvalid("channel-paid receipt is not valid for an on-chain or prepaid call");
    }
    verifyReceipt(receipt, response.bodyBytes, this.#deliveryPubkey());
  }

  /**
   * Verify a channel-paid /p/{slug} response when `verifyReceipt` is set.
   * Reads `X-KasGate-Receipt` from the header or trailer, or GET
   * `/v1/receipts/channel:<channelId>:<sequence>`. A 402, a missing receipt, or
   * an invalid receipt is a failure. Open/voucher/close are out of scope.
   *
   * `bind.requestMethod`, `bind.requestTarget` and `bind.requestBody` must be
   * the original paid request (method, path + query, body). Never pass the
   * receipt lookup URL: the signed `request_sha256` is the fingerprint of the
   * paid call, not of `GET /v1/receipts/channel:<channelId>:<sequence>`.
   */
  async enforceChannelReceipt(
    response: Response | KasGateResponse,
    bind: {
      channelId: string;
      sequence: number | bigint;
      settledSompi: number | bigint;
      requestMethod: string;
      requestTarget: string;
      requestBody: Uint8Array | ArrayBuffer | string;
    },
  ): Promise<void> {
    if (!this.verifyReceiptFlag) return;
    const wrapped = isKasGateResponse(response)
      ? response
      : await wrap(response, { url: response.url || undefined });
    if (wrapped.status === 402) {
      const [code, message] = errorDetailsFromText(await wrapped.text());
      throw new PaymentRejectedError(402, code, message, wrapped.raw);
    }
    let receipt = this.#receiptFromHeaderOrTrailer(wrapped);
    if (receipt === undefined) {
      const receiptId = `channel:${bind.channelId}:${bind.sequence}`;
      const looked = await this.#lookupDeliveryReceipt(wrapped, receiptId);
      if (looked !== null) receipt = looked;
    }
    if (receipt === undefined) {
      throw new ReceiptMissing(
        `kasgate-receipt-v1 is missing from the header, trailer, and GET ${RECEIPTS_PATH}/channel:<channel_id>:<sequence>`,
      );
    }
    const expected: VerifyReceiptBind = {
      channelId: bind.channelId,
      sequence: bind.sequence,
      settledSompi: bind.settledSompi,
      requestMethod: bind.requestMethod,
      requestTarget: bind.requestTarget,
      requestBody: bind.requestBody,
    };
    verifyReceipt(receipt, wrapped.bodyBytes, this.#deliveryPubkey(), expected);
  }

  async #isNodeUnavailable(response: KasGateResponse): Promise<boolean> {
    if (response.status !== 503 || response.headers.get(HEADER_PAYMENT_RESPONSE) !== null) return false;
    const [code] = errorDetailsFromText(await response.text());
    return code === "rpc_unavailable" || (code === "tx_rejected" && response.headers.has("retry-after"));
  }

  #isUpstreamFailure(response: KasGateResponse): boolean {
    const status = response.status;
    return status === 500 || status === 502 || status === 504 ||
      (status === 503 && response.headers.get(HEADER_PAYMENT_RESPONSE) !== null);
  }

  #retryDelay(response: KasGateResponse): number {
    if (this.#unavailableRetryDelayMs !== undefined) return this.#unavailableRetryDelayMs;
    const raw = response.headers.get("retry-after") ?? "1";
    const seconds = Number(raw);
    if (!Number.isFinite(seconds)) return 1000;
    return Math.max(0, Math.min(seconds, MAX_RETRY_AFTER_SECONDS)) * 1000;
  }

  #sleep(ms: number): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  async #serialized<T>(fn: () => Promise<T>): Promise<T> {
    const run = this.#payChain.then(fn, fn);
    this.#payChain = run.then(
      () => undefined,
      () => undefined,
    );
    return run;
  }

  #effectiveCap(options: RequestOptions): bigint {
    const perCall = options.maxSpendKas ?? options.maxPriceKas;
    if (perCall === undefined) {
      const remaining = this.budget?.remainingSompi;
      return remaining !== undefined && remaining < this.maxPriceSompi ? remaining : this.maxPriceSompi;
    }
    let sompi: bigint;
    try {
      sompi = kasToSompi(perCall);
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      throw new ConfigurationError(`invalid max_price_kas: ${detail}`);
    }
    let cap = sompi < this.maxPriceSompi ? sompi : this.maxPriceSompi;
    const remaining = this.budget?.remainingSompi;
    if (remaining !== undefined && remaining < cap) cap = remaining;
    return cap;
  }

  #requireReplayable(options: RequestOptions): void {
    if (options.body !== undefined && typeof options.body !== "string" && !(options.body instanceof Uint8Array)) {
      throw new ConfigurationError("request content must be bytes or str so it can be replayed after payment");
    }
  }

  async #resolveMinOutput(url: string): Promise<bigint> {
    if (this.minOutputSompi !== null) return this.minOutputSompi;
    const origin = originOf(url);
    const cached = this.#manifestFloors.get(origin);
    if (cached !== undefined) return cached;
    try {
      const response = await this.#fetch(`${origin}${DIRECTORY_PATH}`, {
        method: "GET",
        signal: AbortSignal.timeout(MANIFEST_TIMEOUT_MS),
      });
      if (response.status !== 200) return DEFAULT_MIN_OUTPUT_SOMPI;
      const body: unknown = await response.json();
      if (
        isRecord(body) &&
        typeof body.min_output_sompi === "number" &&
        Number.isInteger(body.min_output_sompi) &&
        body.min_output_sompi >= 1 &&
        BigInt(body.min_output_sompi) <= this.maxPriceSompi &&
        body.network === this.network
      ) {
        const floor = BigInt(body.min_output_sompi);
        this.#manifestFloors.set(origin, floor);
        return floor;
      }
    } catch {
      /* fall back */
    }
    return DEFAULT_MIN_OUTPUT_SOMPI;
  }

  #paidRetrySignal(userSignal?: AbortSignal): CombinedAbort {
    if (userSignal !== undefined) {
      return combineAbortSignals(userSignal, this.paidReadTimeoutMs);
    }
    const controller = new AbortController();
    const timer = setTimeout(() => {
      if (!controller.signal.aborted) controller.abort(timeoutAbortReason());
    }, this.paidReadTimeoutMs);
    return { signal: controller.signal, cleanup: () => clearTimeout(timer) };
  }

  async #send(method: string, url: string, options: RequestOptions): Promise<Response> {

    const headers = headerMap(options.headers);
    const init: RequestInit = { method, headers, signal: options.signal };
    if (options.body !== undefined) {
      init.body = options.body;
    }
    return this.#fetch(url, init);
  }

  #signedReadHeaders(url: string, slug: string, purpose: string, timestamp?: number): Headers {
    const ts = timestamp ?? Math.floor(Date.now() / 1000);
    const message = [
      "KasGate",
      `Domain: ${domainOf(url)}`,
      `Purpose: ${purpose}`,
      `Address: ${this.address}`,
      `Slug: ${slug}`,
      `Timestamp: ${ts}`,
    ].join("\n");
    const headers = new Headers();
    headers.set(HEADER_BALANCE_TIMESTAMP, String(ts));
    headers.set(HEADER_BALANCE_SIGNATURE, this.#key.signMessage(message));
    return headers;
  }

  async #raiseSignedReadError(response: Response): Promise<never> {
    const [code, message] = await errorDetails(response);
    if (response.status === 401 && code === "invalid_balance_signature") {
      throw new InvalidBalanceSignatureError(401, code, message, response);
    }
    throw new PaymentRejectedError(response.status, code, message, response);
  }

  async prepaidBalance(gatewayUrl: string, slug: string, options: { signed?: boolean } = {}): Promise<PrepaidBalance> {
    const signed = options.signed ?? true;
    const origin = originOf(absoluteUrl(gatewayUrl));
    const target = `${origin}${BALANCE_PATH}?slug=${encodeURIComponent(slug)}&payer_address=${encodeURIComponent(this.address)}`;
    const headers = signed ? this.#signedReadHeaders(origin + "/", slug, PREPAID_BALANCE_READ_PURPOSE) : undefined;
    const response = await this.#fetch(target, { method: "GET", headers });
    if (response.status !== 200) await this.#raiseSignedReadError(response);
    let balance: PrepaidBalance;
    try {
      balance = parsePrepaidBalance(await response.json());
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      throw new PaymentReceiptError(`prepaid balance cannot be decoded: ${detail}`, response);
    }
    if (balance.payer_address !== null && balance.payer_address !== this.address) {
      throw new PaymentReceiptError("prepaid balance is for another payer address", response);
    }
    return balance;
  }

  async prepaidRefunds(gatewayUrl: string, slug: string): Promise<PrepaidRefund[]> {
    const origin = originOf(absoluteUrl(gatewayUrl));
    const timestamp = Math.max(Math.floor(Date.now() / 1000), this.#lastRefundsReadTimestamp + 1);
    this.#lastRefundsReadTimestamp = timestamp;
    const target = `${origin}${REFUND_STATUS_PATH}?slug=${encodeURIComponent(slug)}&payer_address=${encodeURIComponent(this.address)}`;
    const response = await this.#fetch(target, {
      method: "GET",
      headers: this.#signedReadHeaders(origin + "/", slug, PREPAID_REFUNDS_READ_PURPOSE, timestamp),
    });
    if (response.status !== 200) await this.#raiseSignedReadError(response);
    const body: unknown = await response.json();
    if (!Array.isArray(body)) throw new InvalidChallengeError("refund list cannot be decoded: expected an array");
    try {
      return body.map(parsePrepaidRefund);
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      throw new InvalidChallengeError(`refund list cannot be decoded: ${detail}`);
    }
  }

  async creditStatus(
    gatewayUrl: string,
    slug: string,
    options: { before?: string; limit?: number } = {},
  ): Promise<BuyerCreditStatus> {
    try {
      validateCreditStatusRequest(options.before, options.limit);
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      throw new ConfigurationError(
        `before must be a cursor string of at most 512 characters and limit an integer within 1..${MAX_STATUS_CREDITS}: ${detail}`,
      );
    }
    const origin = originOf(absoluteUrl(gatewayUrl));
    const challenged = await this.#fetch(`${origin}${CREDIT_CHALLENGE_PATH}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ slug, payer_address: this.address }),
    });
    if (challenged.status !== 201) {
      const [code, message] = await errorDetails(challenged);
      throw new PaymentRejectedError(challenged.status, code, message, challenged);
    }
    let challenge;
    try {
      challenge = parseCreditStatusChallenge(await challenged.json());
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      throw new InvalidChallengeError(`credits challenge cannot be decoded: ${detail}`);
    }
    validateCreditChallenge(challenge, { domain: domainOf(origin + "/"), address: this.address, slug });
    const signed = creditStatusRequestBody({
      nonce: challenge.nonce,
      signature: this.#key.signMessage(challenge.message),
      before: options.before,
      limit: options.limit,
    });
    const response = await this.#fetch(`${origin}${CREDIT_STATUS_PATH}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(signed),
    });
    if (response.status !== 200) {
      const [code, message] = await errorDetails(response);
      if (response.status === 409 && code === "challenge_replayed") {
        throw new PaymentReplayedError(409, code, message, response);
      }
      if (response.status === 410) throw new PaymentExpiredError(410, code, message, response);
      throw new PaymentRejectedError(response.status, code, message, response);
    }
    let status: BuyerCreditStatus;
    try {
      status = parseBuyerCreditStatus(await response.json(), options.limit ?? MAX_STATUS_CREDITS);
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      throw new PaymentReceiptError(`credit status cannot be decoded: ${detail}`, response);
    }
    if (status.merchant_id !== challenge.merchant_id) {
      throw new PaymentReceiptError("credit status is for another merchant than the signed challenge", response);
    }
    if (options.limit !== undefined && status.credits.length > options.limit) {
      throw new PaymentReceiptError("credit status lists more credits than the requested limit", response);
    }
    return status;
  }

  async confirmCredit(
    hint: FailedDeliveryCreditHint,
    gatewayUrl: string,
    slug: string,
    options: { baselineCreditedSompi?: bigint } = {},
  ): Promise<CreditConfirmation> {
    const items = [];
    let newest: BuyerCreditStatus | undefined;
    let pages = 0;
    let cursor: string | undefined;
    while (pages < this.creditPageBudget) {
      const page = await this.creditStatus(gatewayUrl, slug, { before: cursor, limit: MAX_STATUS_CREDITS });
      pages += 1;
      if (newest === undefined) newest = page;
      items.push(...page.credits);
      if (page.next_cursor === null) break;
      cursor = page.next_cursor;
    }
    if (newest === undefined) {
      return {
        confirmed: false,
        basis: "none",
        creditedSompi: null,
        baselineCreditedSompi: options.baselineCreditedSompi ?? null,
        httpStatus: null,
        errorCode: null,
        pagesRead: pages,
        detail: "the credit page budget ran out before a status page was read",
      };
    }
    const complete = newest.credit_count <= items.length && (pages < this.creditPageBudget || newest.next_cursor === null);
    return judgeCredit(hint, newest, {
      slug,
      baselineCreditedSompi: options.baselineCreditedSompi,
      credits: items,
      complete,
      pagesRead: pages,
    });
  }

  async trialStatus(gatewayUrl: string, slug: string): Promise<TrialStatus> {
    const origin = originOf(absoluteUrl(gatewayUrl));
    const response = await this.#fetch(
      `${origin}${TRIAL_STATUS_PATH}?slug=${encodeURIComponent(slug)}&payer_address=${encodeURIComponent(this.address)}`,
      { method: "GET" },
    );
    if (response.status !== 200) {
      const [code, message] = await errorDetails(response);
      throw new PaymentRejectedError(response.status, code, message, response);
    }
    return parseTrialStatus(await response.json());
  }

  async trialRequest(method: string, url: string, options: RequestOptions = {}): Promise<KasGateResponse> {
    this.#requireReplayable(options);
    const response = await this.#trialCall(method, absoluteUrl(url), options, true);
    if (response === undefined) {
      throw new PaymentRejectedError(402, "trial_exhausted", "no trial call is left");
    }
    return response;
  }

  async #trialCall(
    method: string,
    url: string,
    options: RequestOptions,
    strict: boolean,
  ): Promise<KasGateResponse | undefined> {
    const path = pathOf(url);
    let slug: string;
    try {
      slug = slugOf(path);
    } catch (err) {
      if (strict) throw err;
      return undefined;
    }
    const origin = originOf(url);
    const verb = method.toUpperCase();
    const bodyHash = prepaidBodyHash(options.body);
    const challenged = await this.#fetch(`${origin}${TRIAL_CHALLENGE_PATH}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        slug,
        payer_address: this.address,
        method: verb,
        path,
        body_hash: bodyHash,
      }),
    });
    if (challenged.status !== 201) {
      if (!strict) return undefined;
      const [code, message] = await errorDetails(challenged);
      throw new PaymentRejectedError(challenged.status, code, message, challenged);
    }
    let challenge;
    try {
      challenge = parseTrialChallenge(await challenged.json());
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      throw new InvalidChallengeError(`trial challenge cannot be decoded: ${detail}`);
    }
    validateTrialChallenge(challenge, {
      domain: domainOf(url),
      address: this.address,
      slug,
      method: verb,
      path,
      bodyHash,
    });
    const headers = headerMap(options.headers);
    headers.set(
      "X-KasGate-Trial",
      trialCallToHeader({ nonce: challenge.nonce, signature: this.#key.signMessage(challenge.message) }),
    );
    const response = await wrap(await this.#send(verb, url, { ...options, headers }), { url });
    const rawReceipt = response.headers.get(HEADER_TRIAL_RECEIPT);
    if (rawReceipt === null) {
      if (strict) {
        const [code, message] = errorDetailsFromText(await response.text());
        if (response.status === 409) throw new PaymentReplayedError(409, code, message, response.raw);
        if (response.status === 402 && code === "payment_expired") {
          throw new PaymentExpiredError(402, code, message, response.raw);
        }
        if (response.status === 402 || response.status === 429 || response.status === 503) {
          throw new PaymentRejectedError(response.status, code, message, response.raw);
        }
        if (response.status >= 200 && response.status < 300) {
          throw new PaymentReceiptError("trial call succeeded without a trial receipt", response.raw);
        }
      }
      return response;
    }
    let receipt: TrialReceipt;
    try {
      receipt = trialReceiptFromHeader(rawReceipt);
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      throw new PaymentReceiptError(`trial receipt cannot be decoded: ${detail}`, response.raw);
    }
    if (receipt.nonce !== challenge.nonce) {
      throw new PaymentReceiptError("trial receipt does not match the signed trial call", response.raw);
    }
    response.trialReceipt = receipt;
    return response;
  }

  async #observeCredit(response: KasGateResponse, url: string): Promise<KasGateResponse> {
    const raw = response.headers.get(HEADER_CREDIT);
    const observation = observeCredit(raw, {
      statusCode: response.status,
      txId: response.receipt?.txId,
      merchantSompi: response.receipt?.merchantSompi,
    });
    if (observation === null) return response;
    response.credit = observation;
    if (this.autoConfirmCredit && observation.status === "hint" && observation.hint !== null) {
      try {
        const slug = slugOf(pathOf(absoluteUrl(url)));
        const confirmation = await this.confirmCredit(observation.hint, url, slug);
        response.credit = {
          status: confirmation.confirmed ? "confirmed" : "unconfirmed",
          hint: observation.hint,
          error: confirmation.confirmed ? null : confirmation.detail,
          confirmation,
        };
      } catch {
        /* leave the unsigned hint in place */
      }
    }
    return response;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

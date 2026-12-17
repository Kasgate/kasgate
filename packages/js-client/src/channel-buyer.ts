/** Buyer side of kasgate-channels-v1 (testnet-10 only): fetch + verify params, fund the covenant, register, recover.
 *
 * Port of the open path of `packages/buyer-sdk/kasgate_client/channel_buyer.py` (`fetch_params`, `open`, `register`).
 * Safety properties:
 *
 * - nothing is signed or broadcast before every `ChannelParams` pin holds and the caller's capacity cap, the gateway
 *   minimum and the one-call fit are satisfied;
 * - the signed funding transaction is stored BEFORE it is broadcast, a funded-but-unregistered record blocks a second
 *   `open`, and `recover` rebroadcasts the stored (identical) transaction or finds the covenant UTXO on chain, so a
 *   crash between broadcast and register can never fund two channels;
 * - registering an already registered channel (`409 channel_exists`) is idempotent success;
 * - no private key lives here: signing goes through the injected `ChannelSigner`.
 */

import { type BuyerKey } from "./keys.js";
import { schnorr } from "@noble/curves/secp256k1.js";
import { bytesToHex, hexToBytes } from "@noble/hashes/utils.js";
import { closeFeeBpsForSource, fitsCapacity } from "./channel.js";
import { type ChannelChain } from "./channel-chain.js";
import {
  type ChannelSigner,
  type ChannelUtxo,
  type KaspaChannelWasm,
  type ScriptPublicKeyLike,
  buildFundingTx,
  spkHexOf,
} from "./channel-funding.js";
import {
  type ChannelOpenIn,
  type VerifiedChannelParams,
  type VerifyChannelParamsOptions,
  channelOpenIn,
  parseChannelOpenAnswer,
  parseChannelParams,
  parseRecordedChannelEcho,
  channelNetworkByte,
  resolveChannelNetwork,
  serializeChannelOpenIn,
  signChannelOpenIn,
  verifyChannelParams,
} from "./channel-params.js";
import { type ChannelOpenRecord, type ChannelStore, withStoreLock } from "./channel-store.js";
import { p2shAddress, p2shScriptPublicKeyHex, renderChannelRedeem } from "./channel-script.js";
import {
  CHANNELS_PARAMS_PATH,
  CHANNELS_PATH,
  CHANNEL_ADDRESS_PREFIXES,
  type ChannelNetwork,
  CHANNEL_OPEN_RETRIES,
  CHANNEL_OPEN_RETRY_MS,
  DEFAULT_MAX_NETWORK_FEE_SOMPI,
  DEFAULT_MAX_PRICE_SOMPI,
  CHANNEL_SLUG_RE,
  MAX_SCRIPT_INT,
} from "./constants.js";
import {
  ChannelCapacityError,
  ChannelGatewayError,
  ChannelProtocolError,
  ChannelStateError,
  ChannelTransactionError,
  ConfigurationError,
} from "./errors.js";
import { loadKaspa } from "./kaspa.js";
import { decodeP2pkAddress } from "./keys.js";

export type ChannelFetch = (input: string, init?: RequestInit) => Promise<Response>;

export interface ChannelBuyerOptions {
  /** Gateway origin, e.g. `https://gateway.example`. */
  gatewayUrl: string;
  /** Signs the funding transaction; holds the key (the library does not). */
  signer: ChannelSigner;
  chain: ChannelChain;
  /** Durable write-ahead store (see `ChannelStore`). */
  store: ChannelStore;
  /**
   * Circuit breaker: the largest `capacitySompi` this buyer will ever commit to one channel. Required (no default),
   * so a caller always decides how much it can lose.
   */
  maxCapacitySompi: bigint;
  /** Refuse a channel whose per-call price exceeds this (default 20 KAS). */
  maxSpendPerCallSompi?: bigint;
  maxNetworkFeeSompi?: bigint;
  /** Pin the gateway treasury address; params naming any other treasury are refused. */
  expectedTreasuryAddress?: string;
  /** `testnet-10` (default) or `mainnet` (only with `allowMainnet: true`). */
  network?: string;
  /**
   * Opt in to mainnet channels (Python `allow_mainnet=True`). Default false: `network: "mainnet"` fails closed with
   * `ChannelNetworkError`. Only the network the buyer was constructed for is ever accepted from params or the store.
   */
  allowMainnet?: boolean;
  /** Loaded Kaspa WASM SDK (v2.1.0+); default: `KASPA_WASM_PATH`. */
  kaspa?: KaspaChannelWasm;
  fetch?: ChannelFetch;
  /** Injected for tests; default `setTimeout`. */
  sleep?: (ms: number) => Promise<void>;
  /** How long to wait for the funded output to be accepted in a block (default 120 s) and the poll period (1 s). */
  confirmTimeoutMs?: number;
  confirmPollMs?: number;
}

export interface ChannelAddress {
  redeem: Uint8Array;
  scriptPublicKey: ScriptPublicKeyLike;
  address: string;
}

const defaultSleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Render the redeem script of verified params for one buyer and derive its P2SH script public key and address on the
 * params' network (network byte 0x02 / `kaspatest:`, or 0x01 / `kaspa:` which needs `allowMainnet`).
 */
export function deriveChannelAddress(
  verified: VerifiedChannelParams,
  buyerPubkey: Uint8Array,
  options: { allowMainnet?: boolean } = {},
): ChannelAddress {
  const network = resolveChannelNetwork(String(verified.params.network), options);
  const redeem = renderChannelRedeem(
    {
      buyer: buyerPubkey,
      seller: verified.merchantPubkey,
      treasurySpk: verified.treasurySpk,
      network: channelNetworkByte(network),
      timeoutDaa: verified.params.timeout_daa,
      maxMinerFee: verified.params.max_miner_fee_sompi,
    },
    { allowMainnet: options.allowMainnet === true, sourceSha256: verified.params.source_sha256 },
  );
  return {
    redeem,
    scriptPublicKey: { version: 0, script: p2shScriptPublicKeyHex(redeem).slice(4) },
    address: p2shAddress(redeem, `${CHANNEL_ADDRESS_PREFIXES[network]}:`),
  };
}

/** A `ChannelSigner` over a local `BuyerKey` (Node scripts and tests; a browser wallet implements `ChannelSigner` itself). */
export function createKeySigner(kaspa: KaspaChannelWasm, key: BuyerKey): ChannelSigner {
  const publicKey = decodeP2pkAddress(key.address).publicKey;
  return {
    publicKey,
    address: key.address,
    signTransaction(tx) {
      const privateKey = new kaspa.PrivateKey(key.exportSecretHex());
      try {
        return kaspa.signTransaction(tx, [privateKey], true);
      } finally {
        (privateKey as { free?: () => void }).free?.(); // release the secret held in WASM memory
      }
    },
    signChannelOpenDigest(digest) {
      const secret = hexToBytes(key.exportSecretHex());
      try {
        return schnorr.sign(digest, secret); // BIP-340 with fresh auxiliary randomness
      } finally {
        secret.fill(0);
      }
    },
  };
}

/** `submit` answers meaning "the node already has this exact transaction" (mempool or accepted): the broadcast succeeded earlier. */
const ALREADY_KNOWN_SUBMIT_RE = /already\s+(?:in\s+(?:the\s+)?(?:mempool|mem\s*pool|pool)|accepted|known|submitted|exists?)\b|duplicate\s+transaction/i;

export function isAlreadyKnownSubmitError(error: unknown): boolean {
  const text = error instanceof Error ? error.message : String(error);
  return ALREADY_KNOWN_SUBMIT_RE.test(text);
}

function outpointKey(transactionId: string, index: number): string {
  return `${transactionId.toLowerCase()}:${index}`;
}

/**
 * The UTXOs at the channel address that are the funded covenant output of `record`.
 *
 * - An entry that carries a covenant id matches ONLY when it equals the record's covenant id (strict, as always).
 * - The public testnet-10 wRPC Resolver nodes can return `covenantId: null` for a genuine covenant output. Such an entry is
 *   accepted ONLY at the exact outpoint of the stored funding transaction (`funding_txid` + `output_index`); its script and
 *   amount are then checked against the local compile by `#finish` before anything is registered, so a null-covenant entry
 *   at any other outpoint, or with another script or amount, can never be taken for the channel.
 */
function fundedCovenantOutputs(entries: readonly ChannelUtxo[], record: ChannelOpenRecord): ChannelUtxo[] {
  const funding = outpointKey(record.funding_txid, record.output_index);
  return entries.filter((e) =>
    e.covenantId !== null ? e.covenantId === record.covenant_id : outpointKey(e.outpoint.transactionId, e.outpoint.index) === funding,
  );
}

function gatewayError(response: Response, text: string, what: string): ChannelGatewayError {
  let code = "unknown";
  let detail = text.slice(0, 200);
  try {
    let body: unknown = JSON.parse(text);
    if (typeof body === "object" && body !== null && !Array.isArray(body)) {
      const d = (body as Record<string, unknown>).detail;
      if (typeof d === "object" && d !== null && !Array.isArray(d)) body = d;
      const rec = body as Record<string, unknown>;
      code = typeof rec.error === "string" ? rec.error : "unknown";
      detail = typeof rec.message === "string" ? rec.message.slice(0, 500) : "";
    }
  } catch {
    // keep the raw text
  }
  return new ChannelGatewayError(response.status, code, detail, `${what} failed (${response.status} ${code}): ${detail}`);
}

/** Load (or validate) the Kaspa WASM SDK for channels: v2.1.0 or newer, with covenant genesis support. */
export async function loadChannelWasm(provided?: KaspaChannelWasm): Promise<KaspaChannelWasm> {
  const kaspa = provided ?? ((await loadKaspa()) as unknown as KaspaChannelWasm);
  const proto = (kaspa.Transaction as { prototype?: { populateGenesisCovenants?: unknown; finalize?: unknown } } | undefined)?.prototype;
  if (typeof proto?.populateGenesisCovenants !== "function" || typeof proto.finalize !== "function") {
    throw new ConfigurationError("channels need the Kaspa WASM SDK v2.1.0 or newer (covenant genesis support)");
  }
  return kaspa;
}

export class ChannelBuyer {
  readonly #o: ChannelBuyerOptions;
  readonly #gateway: string;
  readonly #fetch: ChannelFetch;
  readonly #sleep: (ms: number) => Promise<void>;
  readonly #buyerPubkeyHex: string;
  readonly #network: ChannelNetwork;
  readonly #allowMainnet: boolean;
  #kaspa: KaspaChannelWasm | undefined;
  #busy = false;

  constructor(options: ChannelBuyerOptions) {
    const allowMainnet = options.allowMainnet === true;
    const network = resolveChannelNetwork(options.network ?? "testnet-10", { allowMainnet });
    if (typeof options.maxCapacitySompi !== "bigint" || options.maxCapacitySompi < 1n || options.maxCapacitySompi > MAX_SCRIPT_INT) {
      throw new ConfigurationError("maxCapacitySompi is required and must be a bigint 1..2**63-1");
    }
    const prefix = `${CHANNEL_ADDRESS_PREFIXES[network]}:`;
    if (!options.signer.address.startsWith(prefix)) {
      throw new ConfigurationError(`the funding signer must be a ${prefix} address on ${network}`);
    }
    if (typeof options.signer.signChannelOpenDigest !== "function") {
      throw new ConfigurationError("the funding signer must implement signChannelOpenDigest (the buyer_sig of POST /v1/channels is required)");
    }
    if (options.signer.publicKey.length !== 32) {
      throw new ConfigurationError("the funding signer publicKey must be a 32-byte x-only key");
    }
    if (decodeP2pkAddress(options.signer.address).publicKey.some((b, i) => b !== options.signer.publicKey[i])) {
      throw new ConfigurationError("the funding signer address does not match its publicKey");
    }
    this.#o = options;
    this.#gateway = options.gatewayUrl.replace(/\/+$/, "");
    this.#fetch = options.fetch ?? globalThis.fetch.bind(globalThis);
    this.#sleep = options.sleep ?? defaultSleep;
    this.#buyerPubkeyHex = bytesToHex(options.signer.publicKey);
    this.#network = network;
    this.#allowMainnet = allowMainnet;
  }

  /** The channel network this buyer was constructed for (`testnet-10` or `mainnet`). */
  get network(): ChannelNetwork {
    return this.#network;
  }

  get buyerPubkey(): string {
    return this.#buyerPubkeyHex;
  }

  async #wasm(): Promise<KaspaChannelWasm> {
    this.#kaspa ??= await loadChannelWasm(this.#o.kaspa);
    return this.#kaspa;
  }

  /** `GET /v1/channels/params?slug=`: parsed and verified against every pin. Commits nothing. */
  async fetchParams(slug: string): Promise<VerifiedChannelParams> {
    const response = await this.#fetch(`${this.#gateway}${CHANNELS_PARAMS_PATH}?slug=${encodeURIComponent(slug)}`, { method: "GET" });
    const text = await response.text();
    if (response.status !== 200) throw gatewayError(response, text, `GET ${CHANNELS_PARAMS_PATH}`);
    return verifyChannelParams(parseChannelParams(text), this.#treasuryPin());
  }

  /**
   * Fetch + verify params, render the redeem locally, fund the covenant from the buyer wallet and register it.
   * Spends `capacitySompi` plus the network fee. If the process dies after this returns control to the broadcast,
   * call `recover(covenantId)`; a second `open` is refused until the first is registered.
   */
  async open(slug: string, capacitySompi: bigint): Promise<ChannelOpenRecord> {
    return this.#exclusive(() => this.#open(slug, capacitySompi));
  }

  /** One operation at a time per buyer (else refused) and per store instance (else queued behind the other buyer). */
  async #exclusive<T>(fn: () => Promise<T>): Promise<T> {
    if (this.#busy) throw new ChannelStateError("another open/recover/abandon is in progress on this ChannelBuyer");
    this.#busy = true;
    try {
      return await withStoreLock(this.#o.store, fn);
    } finally {
      this.#busy = false;
    }
  }

  /** Broadcast the stored signed transaction; "already in the mempool / already accepted" means it is out there: success. */
  async #broadcast(record: ChannelOpenRecord): Promise<string> {
    try {
      return await this.#o.chain.submit(record.signed_tx);
    } catch (error) {
      if (isAlreadyKnownSubmitError(error)) return record.funding_txid;
      throw error;
    }
  }

  async #open(slug: string, capacitySompi: bigint): Promise<ChannelOpenRecord> {
    if (typeof slug !== "string" || !CHANNEL_SLUG_RE.test(slug)) {
      // checked before anything is funded: the registration signature covers the slug
      throw new ConfigurationError("slug must match ^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$");
    }
    if (typeof capacitySompi !== "bigint" || capacitySompi < 1n || capacitySompi > MAX_SCRIPT_INT) {
      throw new ConfigurationError("capacitySompi must be a positive bigint");
    }
    if (capacitySompi > this.#o.maxCapacitySompi) {
      throw new ChannelCapacityError(
        `capacity ${capacitySompi} sompi exceeds maxCapacitySompi ${this.#o.maxCapacitySompi}; not opening a channel`,
      );
    }
    const pending = (await this.#o.store.list()).filter((r) => r.status === "funded" && r.buyer_pubkey === this.#buyerPubkeyHex);
    if (pending.length > 0) {
      throw new ChannelStateError(
        `channel ${pending[0]?.covenant_id ?? ""} is funded but not registered; call recover(covenantId) first (a second open would fund twice)`,
      );
    }
    const verified = await this.fetchParams(slug);
    const params = verified.params;
    if (typeof params.merchant_pubkey !== "string" || !/^[0-9a-f]{64}$/.test(params.merchant_pubkey)) {
      // sent in the registration and signed as its last line: refuse a malformed key before anything is funded
      throw new ChannelProtocolError("gateway merchant_pubkey must be 64 lowercase hex characters; nothing was funded");
    }
    const maxSpend = this.#o.maxSpendPerCallSompi ?? DEFAULT_MAX_PRICE_SOMPI;
    if (params.price_sompi > maxSpend) {
      throw new ChannelCapacityError(`price ${params.price_sompi} sompi exceeds maxSpendPerCallSompi ${maxSpend}; not opening a channel`);
    }
    if (capacitySompi < params.min_capacity_sompi) {
      throw new ConfigurationError(`capacitySompi must be at least ${params.min_capacity_sompi}`);
    }
    if (!fitsCapacity(params.price_sompi, capacitySompi, closeFeeBpsForSource(params.source_sha256))) {
      throw new ConfigurationError("capacity is too small for even one call at this price");
    }
    const kaspa = await this.#wasm();
    const channel = deriveChannelAddress(verified, this.#o.signer.publicKey, { allowMainnet: this.#allowMainnet });
    const entries = await this.#o.chain.utxos(this.#o.signer.address);
    const plan = await buildFundingTx(
      kaspa,
      entries,
      this.#o.signer,
      channel.scriptPublicKey,
      capacitySompi,
      await this.#o.chain.feerate(),
      { maxNetworkFeeSompi: this.#o.maxNetworkFeeSompi ?? DEFAULT_MAX_NETWORK_FEE_SOMPI },
    );
    let record: ChannelOpenRecord = {
      version: 1,
      status: "funded",
      slug,
      covenant_id: plan.covenantId,
      buyer_pubkey: this.#buyerPubkeyHex,
      funding_txid: plan.txId,
      output_index: plan.outputIndex,
      capacity_sompi: capacitySompi,
      price_sompi: params.price_sompi,
      open_daa: 0n,
      params,
      signed_tx: plan.serialized,
    };
    await this.#o.store.save(record); // write-ahead: recoverable even if we crash before the broadcast
    const txid = await this.#broadcast(record);
    if (txid !== plan.txId) {
      record = { ...record, funding_txid: txid };
      await this.#o.store.save(record);
      throw new ChannelTransactionError(
        `node returned transaction id ${txid} but the SDK signed ${plan.txId}; the node's id is recorded and the funded ` +
          `channel ${plan.covenantId} is NOT registered with the gateway; call recover("${plan.covenantId}")`,
      );
    }
    return this.#finish(record, channel);
  }

  /**
   * Finish a funded-but-unregistered channel: if its covenant UTXO is not on chain yet the STORED signed transaction is
   * rebroadcast (same inputs, same txid, so it can never fund a second channel), then the output is verified and the
   * channel registered. A record that is already `open` is returned unchanged.
   */
  async recover(covenantId: string): Promise<ChannelOpenRecord> {
    return this.#exclusive(async () => {
      const record = await this.#o.store.load(covenantId);
      if (record === undefined) throw new ChannelStateError(`no local record of channel ${covenantId}`);
      if (record.status === "open") return record;
      if (record.status === "abandoned") throw new ChannelStateError(`channel ${covenantId} was abandoned: its funding transaction can never confirm`);
      if (record.buyer_pubkey !== this.#buyerPubkeyHex) throw new ChannelStateError("the record belongs to a different buyer key");
      const verified = verifyChannelParams(record.params, this.#treasuryPin());
      const channel = deriveChannelAddress(verified, this.#o.signer.publicKey, { allowMainnet: this.#allowMainnet });
      const found = fundedCovenantOutputs(await this.#o.chain.utxos(channel.address), record);
      if (found.length === 0) {
        // The node's id may differ from the stored one (a record written with a stale id): the covenant id is the
        // identity, so wait for its UTXO and register the REAL outpoint (#finish) instead of failing.
        await this.#broadcast(record);
      }
      return await this.#finish(record, channel);
    });
  }

  /**
   * Give up on a funded-but-unregistered channel whose funding transaction can never confirm, so `open` is unblocked.
   * The record is kept with status `abandoned`. This needs POSITIVE evidence from ONE consistent chain view
   * (`ChannelChain.abandonEvidence`, optional): the covenant output is absent, the funding transaction is NOT in the
   * mempool, and at least one input of the stored funding transaction was spent by a DIFFERENT confirmed transaction.
   * A funding input merely missing from the wallet UTXO list is never read as spent. Refused (`ChannelStateError`,
   * nothing changed) when the chain adapter has no `abandonEvidence`, when the view changed between its reads, or when
   * any condition is not proven. The Kaspa wRPC API offers no spent-outpoint lookup, so the default RPC chain cannot
   * supply this evidence.
   */
  async abandon(covenantId: string): Promise<ChannelOpenRecord> {
    return this.#exclusive(async () => {
      const record = await this.#o.store.load(covenantId);
      if (record === undefined) throw new ChannelStateError(`no local record of channel ${covenantId}`);
      if (record.status === "abandoned") return record;
      if (record.status === "open") throw new ChannelStateError(`channel ${covenantId} is registered with the gateway; it cannot be abandoned`);
      if (record.buyer_pubkey !== this.#buyerPubkeyHex) throw new ChannelStateError("the record belongs to a different buyer key");
      const evidenceOf = this.#o.chain.abandonEvidence?.bind(this.#o.chain);
      if (evidenceOf === undefined) {
        throw new ChannelStateError(
          `cannot abandon channel ${covenantId}: this chain adapter cannot prove that a funding input was spent by another confirmed transaction ` +
            `(it has no abandonEvidence; the Kaspa wRPC API has no spent-outpoint lookup). The record stays funded; use recover("${covenantId}")`,
        );
      }
      const verified = verifyChannelParams(record.params, this.#treasuryPin());
      const channel = deriveChannelAddress(verified, this.#o.signer.publicKey, { allowMainnet: this.#allowMainnet });
      const kaspa = await this.#wasm();
      const stored = kaspa.Transaction.deserializeFromSafeJSON(record.signed_tx);
      const ownTxid = stored.finalize().toString().toLowerCase();
      const view = await evidenceOf({ fundingTxid: ownTxid, covenantAddress: channel.address, walletAddress: this.#o.signer.address });
      if (typeof view.viewBefore !== "string" || view.viewBefore === "" || view.viewBefore !== view.viewAfter) {
        throw new ChannelStateError(`cannot abandon channel ${covenantId}: the chain view changed between the checks; try again later`);
      }
      const own = new Set([ownTxid, record.funding_txid.toLowerCase()]);
      const covenantPresent = view.covenantUtxos.some(
        (e) => e.covenantId === covenantId || own.has(e.outpoint.transactionId.toLowerCase()),
      );
      const fundingOutputInWallet = view.walletUtxos.some((e) => own.has(e.outpoint.transactionId.toLowerCase()));
      if (covenantPresent || fundingOutputInWallet) {
        throw new ChannelStateError(`an output of funding transaction ${record.funding_txid} exists on chain: call recover("${covenantId}"), not abandon`);
      }
      if (view.fundingInMempool) {
        throw new ChannelStateError(`funding transaction ${record.funding_txid} of channel ${covenantId} is pending in the mempool and can still confirm; not abandoning`);
      }
      const inputs = new Set(stored.serializeToObject().inputs.map((i) => outpointKey(i.transactionId, i.index)));
      const spentByOther = view.inputSpends.some((sp) => {
        const spender = String(sp.spendingTxid).toLowerCase();
        return inputs.has(outpointKey(sp.outpoint.transactionId, sp.outpoint.index)) && /^[0-9a-f]{64}$/.test(spender) && !own.has(spender);
      });
      if (!spentByOther) {
        throw new ChannelStateError(
          `no positive evidence that an input of the stored funding transaction of channel ${covenantId} was spent by a different confirmed transaction; not abandoning (use recover("${covenantId}"))`,
        );
      }
      const abandoned: ChannelOpenRecord = { ...record, status: "abandoned" };
      await this.#o.store.save(abandoned);
      return abandoned;
    });
  }

  /** Options for every params check: the buyer's own network (and the mainnet opt-in), plus the treasury pin. */
  #treasuryPin(): VerifyChannelParamsOptions {
    const base: VerifyChannelParamsOptions = { network: this.#network, allowMainnet: this.#allowMainnet };
    return this.#o.expectedTreasuryAddress === undefined ? base : { ...base, expectedTreasuryAddress: this.#o.expectedTreasuryAddress };
  }

  async #finish(record: ChannelOpenRecord, channel: ChannelAddress): Promise<ChannelOpenRecord> {
    const entry = await this.#waitForCovenantOutput(channel.address, record);
    if (spkHexOf(entry.scriptPublicKey) !== spkHexOf(channel.scriptPublicKey)) {
      throw new ChannelProtocolError("funded output script_public_key differs from the locally compiled channel");
    }
    if (entry.amount !== record.capacity_sompi) {
      throw new ChannelProtocolError("funded output amount differs from the funding transaction");
    }
    const located = {
      ...record,
      funding_txid: entry.outpoint.transactionId,
      output_index: entry.outpoint.index,
      open_daa: entry.blockDaaScore,
    };
    await this.#o.store.save(located);
    const channelId = await this.#register(located);
    if (channelId !== located.covenant_id) {
      throw new ChannelProtocolError("gateway channel_id differs from the covenant id of the funded output");
    }
    const opened: ChannelOpenRecord = { ...located, status: "open" };
    await this.#o.store.save(opened);
    return opened;
  }

  async #waitForCovenantOutput(address: string, record: ChannelOpenRecord): Promise<ChannelUtxo> {
    const covenantId = record.covenant_id;
    const timeout = this.#o.confirmTimeoutMs ?? 120_000;
    const poll = this.#o.confirmPollMs ?? 1_000;
    let waited = 0;
    for (;;) {
      const matches = fundedCovenantOutputs(await this.#o.chain.utxos(address), record);
      if (matches.length > 1) {
        throw new ChannelStateError(`expected exactly one UTXO of covenant ${covenantId} at ${address}, found ${matches.length}`);
      }
      const [entry] = matches;
      if (entry !== undefined) return entry;
      if (waited >= timeout) {
        throw new ChannelTransactionError(`covenant ${covenantId} not seen at ${address} within ${Math.round(timeout / 1000)}s; call recover("${covenantId}")`);
      }
      await this.#sleep(poll);
      waited += poll;
    }
  }

  /**
   * `POST /v1/channels` with a buyer-signed body and the not_found_retry 409 retry (4 tries, 3 s apart).
   *
   * The body carries `buyer_sig` (BIP-340 over the `channel_open_digest` of exactly the fields sent),
   * `expected_price_sompi` (the price seen in the params snapshot, `record.price_sompi`) and `merchant_pubkey`: the key of
   * the params snapshot stored with the record (`record.params`), i.e. the key the channel was compiled and funded with, so
   * `recover` sends the same key. `GET /v1/channels/params` returns it on every endpoint (a per-channel key on a Private 402
   * endpoint, the static key otherwise), so it is always sent and signed as the last line. A malformed value throws before
   * anything is signed or sent. The answer must echo what was asked: a 201 `{channel_id, slug, price_sompi}` and a
   * `409 channel_exists` (`slug` and `price_sompi` of the recorded channel) are accepted only when slug and price equal the
   * requested slug and the params price. Anything else throws `ChannelProtocolError` before any voucher can be signed, and
   * the funded channel stays recorded locally (status `funded`) so it can be refunded after the timeout.
   */
  async #register(record: ChannelOpenRecord): Promise<string> {
    const body: ChannelOpenIn = await signChannelOpenIn(this.#o.signer, {
      slug: record.slug,
      fundingTxid: record.funding_txid,
      outputIndex: record.output_index,
      buyerPubkey: record.buyer_pubkey,
      capacitySompi: record.capacity_sompi,
      merchantPubkey: record.params.merchant_pubkey,
      expectedPriceSompi: record.price_sompi,
      network: resolveChannelNetwork(record.params.network, { allowMainnet: this.#allowMainnet }),
    });
    const json = serializeChannelOpenIn(body);
    for (let attempt = 0; attempt < CHANNEL_OPEN_RETRIES; attempt += 1) {
      let response: Response;
      let text: string;
      try {
        response = await this.#fetch(`${this.#gateway}${CHANNELS_PATH}`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: json,
        });
        text = await response.text();
      } catch (cause) {
        throw new ChannelProtocolError(
          `POST ${CHANNELS_PATH} did not complete (${cause instanceof Error ? cause.message : String(cause)}); the funded channel ${record.covenant_id} is recorded locally: retry with recover("${record.covenant_id}") or refund it after the timeout`,
          { cause },
        );
      }
      if (response.status === 201) {
        const answer = parseChannelOpenAnswer(text);
        this.#checkRegistrationEcho(record, answer.slug, answer.priceSompi);
        return answer.channelId;
      }
      const error = gatewayError(response, text, `POST ${CHANNELS_PATH}`);
      if (response.status === 409 && error.code === "channel_exists") {
        // Idempotent success only for the SAME slug and price: the recorded channel must be the one this buyer asked for.
        const recorded = parseRecordedChannelEcho(text);
        this.#checkRegistrationEcho(record, recorded.slug, recorded.priceSompi);
        return record.covenant_id;
      }
      if (response.status === 409 && error.code === "not_found_retry" && attempt + 1 < CHANNEL_OPEN_RETRIES) {
        await this.#sleep(CHANNEL_OPEN_RETRY_MS);
        continue;
      }
      throw new ChannelGatewayError(
        error.status,
        error.code,
        error.detail,
        `${error.message}; the funded channel ${record.covenant_id} is recorded locally: retry with recover("${record.covenant_id}") or refund it after the timeout`,
      );
    }
    throw new ChannelProtocolError("POST /v1/channels did not complete");
  }

  /** The gateway's recorded slug and price must equal the requested slug and the params price (strict: a string and a safe integer). */
  #checkRegistrationEcho(record: ChannelOpenRecord, slug: unknown, priceSompi: unknown): void {
    const kept = `the funded channel ${record.covenant_id} is recorded locally (status funded) and can be refunded after the timeout`;
    if (slug === undefined || slug === null || priceSompi === undefined || priceSompi === null) {
      throw new ChannelProtocolError(`the gateway did not report the registered channel's slug and price_sompi; refusing to send vouchers; ${kept}`);
    }
    if (typeof slug !== "string" || slug !== record.slug) {
      throw new ChannelProtocolError(
        `the gateway registered channel ${record.covenant_id} under slug ${JSON.stringify(slug)}, not the requested ${JSON.stringify(record.slug)}; refusing to send vouchers; ${kept}`,
      );
    }
    if (typeof priceSompi !== "number" || !Number.isSafeInteger(priceSompi) || BigInt(priceSompi) !== record.price_sompi) {
      throw new ChannelProtocolError(
        `the gateway registered channel ${record.covenant_id} at price_sompi ${JSON.stringify(priceSompi)}, but the channel params said ${record.price_sompi}; refusing to send vouchers; ${kept}`,
      );
    }
  }
}

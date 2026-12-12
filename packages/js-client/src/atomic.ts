/**
 * Atomic 2-output Kaspa L1 payment for KasGate Pay stablecoin settlements (Wave 4C, mirrors Python
 * `kasgate_client.atomic`).
 *
 * A stablecoin settlement (`POST /v1/pay/stablecoin/settlements`) asks the buyer for ONE Kaspa L1 transaction with
 * - outputs[0]: exactly `swapInputSompi` to the swap provider's `depositAddress` (the non-custodial swap input);
 * - outputs[1]: exactly `protocolFeeSompi` to the KasGate `treasuryAddress` (the protocol fee);
 * - outputs[2] (optional): change back to the buyer, never below `minChangeSompi`, never donated to the miner.
 *
 * Validation is pure and runs before any UTXO is fetched, anything is signed or broadcast: amounts must be positive
 * safe integers or positive bigints within u64 (no floats, NaN, Infinity, booleans or strings), addresses must be
 * lowercase, checksum-valid and on the active network (`kaspatest:` for kaspa:testnet-10, `kaspa:` for kaspa:mainnet),
 * and the deposit, the treasury and the buyer's own address must all differ. After signing, the transaction is
 * re-read: both outputs must carry the exact sompi to the exact scripts and the inputs must balance the outputs plus
 * the network fee to the sompi.
 */

import {
  DEFAULT_MAX_NETWORK_FEE_SOMPI,
  DEFAULT_MIN_CHANGE_SOMPI,
  DEFAULT_MIN_OUTPUT_SOMPI,
  DEFAULT_UTXO_QUARANTINE_MS,
  type KasGateNetwork,
  MAX_INPUT_ADDRESSES,
  NETWORK_ADDRESS_PREFIX,
  NETWORK_ID,
  NETWORK_TESTNET,
  NETWORK_TYPE,
  isKasGateNetwork,
} from "./constants.js";
import {
  ConfigurationError,
  DustChangeError,
  InsufficientFundsError,
  KasGateError,
  NetworkFeeTooHighError,
  RpcError,
  TransactionBuildError,
} from "./errors.js";
import { type KaspaWasm, type WasmPendingTransaction, createRpcUtxoProvider, loadKaspa, scrubRpcError } from "./kaspa.js";
import { BuyerKey, decodeKaspaAddress, scriptForKaspaAddress } from "./keys.js";
import type { Outpoint, UtxoEntry } from "./payment.js";
import { bytesToHex } from "./protocol.js";

/** Largest value a Kaspa output (u64) can carry. */
export const MAX_U64_SOMPI = (1n << 64n) - 1n;

/** An amount in sompi as the SDK accepts it: a positive bigint, or a positive safe-integer number. */
export type SompiInput = bigint | number;

/** Broadcasts a signed transaction (its `serializeToSafeJSON()` text) and returns the txid the node reports. */
export type TransactionSubmitter = (serializedTx: string) => Promise<string>;

/** The two settlement outputs and the knobs shared by every atomic helper. */
export interface AtomicTwoOutputParams {
  /** Output 1 recipient: the swap provider's deposit address. */
  depositAddress: string;
  /** Output 1 amount, exact. */
  swapInputSompi: SompiInput;
  /** Output 2 recipient: the KasGate treasury. */
  treasuryAddress: string;
  /** Output 2 amount, exact. */
  protocolFeeSompi: SompiInput;
  /** Upper bound on the miner fee (default 0.05 KAS). */
  maxNetworkFeeSompi?: SompiInput;
  /** KIP-9 floor each of the two outputs must reach (default 0.2 KAS). */
  minOutputSompi?: SompiInput;
  /** Smallest change output allowed (default 0.3 KAS); smaller change adds inputs or fails. */
  minChangeSompi?: SompiInput;
  /** Optional cap on Output 1 + Output 2 (a circuit breaker on the quoted total). */
  maxTotalSompi?: SompiInput;
  /** Optional transaction payload bytes (none by default). */
  payload?: Uint8Array;
}

/** Validated, normalised settlement outputs. */
export interface AtomicTwoOutputPlan {
  network: KasGateNetwork;
  depositAddress: string;
  swapInputSompi: bigint;
  treasuryAddress: string;
  protocolFeeSompi: bigint;
}

export interface BuiltAtomicTwoOutput {
  txId: string;
  /** `serializeToSafeJSON()` of the signed transaction: what the submitter broadcasts. */
  serializedTx: string;
  payerAddress: string;
  depositAddress: string;
  swapInputSompi: bigint;
  treasuryAddress: string;
  protocolFeeSompi: bigint;
  /** Output 1 + Output 2 (the network fee comes on top). */
  totalBuyerSompi: bigint;
  networkFeeSompi: bigint;
  changeSompi: bigint;
  spentOutpoints: Outpoint[];
}

interface SafeTx {
  id: string;
  version: number;
  inputs: Array<{ transactionId: string; index: number }>;
  outputs: Array<{ value: string; scriptPublicKey: string; covenant?: unknown }>;
  gas: string;
  payload: string;
}

/** What the ledger needs from a signed payment (a 402 BuiltPayment or an atomic BuiltAtomicTwoOutput). */
export interface LedgerPayment {
  txId: string;
  spentOutpoints: Outpoint[];
  changeSompi: bigint;
}

const MAX_PLANNED_TRANSACTIONS = 8;
const outpointKey = (o: Outpoint): string => `${o.transactionId}:${o.index}`;
const withVersion = (script: string): string => `0000${script}`;
const byAmountDescending = (a: UtxoEntry, b: UtxoEntry): number =>
  a.amount < b.amount ? 1 : a.amount > b.amount ? -1 : 0;

/** A strict positive sompi amount: a bigint in [1, u64], or a safe-integer number in [1, 2^53 - 1]. */
export function strictSompi(value: unknown, label: string): bigint {
  let amount: bigint;
  if (typeof value === "bigint") {
    amount = value;
  } else if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) {
      throw new ConfigurationError(`${label} must be a safe integer number of sompi or a bigint (got ${String(value)})`);
    }
    amount = BigInt(value);
  } else {
    throw new ConfigurationError(`${label} must be a bigint or a safe integer number of sompi (got ${typeof value})`);
  }
  if (amount <= 0n) throw new ConfigurationError(`${label} must be > 0 sompi`);
  if (amount > MAX_U64_SOMPI) throw new ConfigurationError(`${label} exceeds the u64 range of a Kaspa output`);
  return amount;
}

/** A Kaspa address on `network`: lowercase, no whitespace, right prefix, valid checksum (P2PK or P2SH). */
export function strictAddress(value: unknown, label: string, network: KasGateNetwork): string {
  const prefix = NETWORK_ADDRESS_PREFIX[network];
  if (typeof value !== "string" || value.length === 0) {
    throw new ConfigurationError(`${label} must be a non-empty Kaspa address string`);
  }
  if (/\s/.test(value)) throw new ConfigurationError(`${label} must not contain whitespace`);
  if (value !== value.toLowerCase()) throw new ConfigurationError(`${label} must be a lowercase Kaspa address`);
  if (!value.startsWith(`${prefix}:`)) {
    throw new ConfigurationError(`${label} ${value} is not a '${prefix}:' address on ${network}`);
  }
  try {
    decodeKaspaAddress(value);
  } catch (cause) {
    throw new ConfigurationError(`${label} is not a valid Kaspa address: ${String((cause as Error).message ?? cause)}`, {
      cause,
    });
  }
  return value;
}

function optionalSompi(value: unknown, fallback: bigint, label: string, allowZero = false): bigint {
  if (value === undefined) return fallback;
  if (allowZero && (value === 0 || value === 0n)) return 0n;
  return strictSompi(value, label);
}

function resolveNetwork(network: unknown): KasGateNetwork {
  if (!isKasGateNetwork(network)) {
    throw new ConfigurationError(`unsupported network ${String(network)} (use kaspa:testnet-10 or kaspa:mainnet)`);
  }
  return network;
}

/**
 * Fail-closed validation of the two settlement outputs; pure (nothing fetched, signed or broadcast).
 * Throws ConfigurationError for a bad network, address or amount, and TransactionBuildError for an amount below the
 * output floor or a total above `maxTotalSompi`.
 */
export function validateAtomicTwoOutput(
  params: AtomicTwoOutputParams,
  options: { network?: string; payerAddress?: string } = {},
): AtomicTwoOutputPlan {
  if (params === null || typeof params !== "object") throw new ConfigurationError("params must be an object");
  const network = resolveNetwork(options.network ?? NETWORK_TESTNET);
  const swap = strictSompi(params.swapInputSompi, "swapInputSompi");
  const fee = strictSompi(params.protocolFeeSompi, "protocolFeeSompi");
  if (swap + fee > MAX_U64_SOMPI) {
    throw new ConfigurationError("swapInputSompi + protocolFeeSompi exceeds the u64 range");
  }
  const deposit = strictAddress(params.depositAddress, "depositAddress", network);
  const treasury = strictAddress(params.treasuryAddress, "treasuryAddress", network);
  if (deposit === treasury) {
    throw new ConfigurationError("depositAddress must differ from treasuryAddress (Output 1 != Output 2)");
  }
  if (options.payerAddress !== undefined) {
    const payer = options.payerAddress.trim().toLowerCase();
    if (deposit === payer) throw new ConfigurationError("depositAddress must not be the buyer's own address");
    if (treasury === payer) throw new ConfigurationError("treasuryAddress must not be the buyer's own address");
  }
  const floor = optionalSompi(params.minOutputSompi, DEFAULT_MIN_OUTPUT_SOMPI, "minOutputSompi");
  if (swap < floor || fee < floor) {
    throw new TransactionBuildError(
      `refusing to build outputs ${swap}/${fee}: both must be >= ${floor} sompi (KIP-9 output floor)`,
    );
  }
  if (params.maxTotalSompi !== undefined) {
    const cap = strictSompi(params.maxTotalSompi, "maxTotalSompi");
    if (swap + fee > cap) {
      throw new TransactionBuildError(`the settlement total ${swap + fee} sompi exceeds maxTotalSompi ${cap}; nothing was signed`);
    }
  }
  if (params.payload !== undefined && !(params.payload instanceof Uint8Array)) {
    throw new ConfigurationError("payload must be a Uint8Array");
  }
  return { network, depositAddress: deposit, swapInputSompi: swap, treasuryAddress: treasury, protocolFeeSompi: fee };
}

function wasmEntry(entry: UtxoEntry, key: BuyerKey): Record<string, unknown> {
  return {
    address: entry.address ?? key.address,
    outpoint: { transactionId: entry.outpoint.transactionId, index: entry.outpoint.index },
    amount: entry.amount,
    scriptPublicKey: entry.scriptPublicKey ?? { version: 0, script: key.script },
    blockDaaScore: entry.blockDaaScore ?? 0n,
    isCoinbase: entry.isCoinbase ?? false,
  };
}

async function planAtomic(
  kaspa: KaspaWasm,
  key: BuyerKey,
  entries: readonly UtxoEntry[],
  plan: AtomicTwoOutputPlan,
  payload: Uint8Array | undefined,
): Promise<WasmPendingTransaction[]> {
  const privateKey = new kaspa.PrivateKey(key.exportSecretHex());
  const settings: Record<string, unknown> = {
    entries: entries.map((entry) => wasmEntry(entry, key)),
    changeAddress: privateKey.toAddress(NETWORK_TYPE[plan.network]),
    networkId: NETWORK_ID[plan.network],
    outputs: [
      { address: plan.depositAddress, amount: plan.swapInputSompi },
      { address: plan.treasuryAddress, amount: plan.protocolFeeSompi },
    ],
    priorityFee: 0n,
  };
  if (payload !== undefined && payload.length > 0) settings.payload = payload;
  const generator = new kaspa.Generator(settings);
  const pending: WasmPendingTransaction[] = [];
  for (let item = await generator.next(); item; item = await generator.next()) {
    pending.push(item);
    if (pending.length > MAX_PLANNED_TRANSACTIONS) break;
  }
  return pending;
}

function safeOf(item: WasmPendingTransaction): SafeTx {
  return JSON.parse(item.transaction.serializeToSafeJSON()) as SafeTx;
}

function changeOf(item: WasmPendingTransaction): bigint {
  const safe = safeOf(item);
  return safe.outputs.length > 2 ? BigInt(safe.outputs[2]?.value ?? "0") : 0n;
}

/**
 * Re-read a signed transaction (its safe JSON): outputs[0] / outputs[1] must carry EXACTLY `swapInputSompi` /
 * `protocolFeeSompi` to the deposit / treasury scripts, an optional outputs[2] must be change (>= `minChangeSompi`)
 * to `payerAddress`, and the payload must match. Throws TransactionBuildError on any difference (tampered, swapped,
 * merged or rounded outputs).
 */
export function verifyAtomicLayout(
  tx: { outputs: Array<{ value: string; scriptPublicKey: string; covenant?: unknown }>; payload: string; version?: number; gas?: string },
  expected: {
    depositAddress: string;
    swapInputSompi: bigint;
    treasuryAddress: string;
    protocolFeeSompi: bigint;
    payerAddress: string;
    minChangeSompi?: bigint;
    payload?: Uint8Array;
  },
): void {
  if (tx.outputs.length !== 2 && tx.outputs.length !== 3) {
    throw new TransactionBuildError(`unexpected output count ${tx.outputs.length}`);
  }
  const wanted: Array<[bigint, string, string]> = [
    [expected.swapInputSompi, expected.depositAddress, "Output 1 (swap deposit)"],
    [expected.protocolFeeSompi, expected.treasuryAddress, "Output 2 (protocol fee)"],
  ];
  wanted.forEach(([value, address, role], index) => {
    const output = tx.outputs[index];
    if (
      output === undefined ||
      BigInt(output.value) !== value ||
      output.scriptPublicKey.toLowerCase() !== withVersion(scriptForKaspaAddress(address))
    ) {
      throw new TransactionBuildError(`${role} does not carry exactly ${value} sompi to ${address}`);
    }
  });
  if (tx.outputs.some((output) => output.covenant !== undefined && output.covenant !== null)) {
    throw new TransactionBuildError("an output carries a covenant binding; only plain outputs are built");
  }
  const change = tx.outputs[2];
  if (change !== undefined) {
    if (change.scriptPublicKey.toLowerCase() !== withVersion(scriptForKaspaAddress(expected.payerAddress))) {
      throw new TransactionBuildError("change output does not return to the payer address");
    }
    if (BigInt(change.value) < (expected.minChangeSompi ?? DEFAULT_MIN_CHANGE_SOMPI)) {
      throw new TransactionBuildError("change output is below the minimum change floor");
    }
  }
  if ((tx.payload ?? "").toLowerCase() !== bytesToHex(expected.payload ?? new Uint8Array())) {
    throw new TransactionBuildError("signed transaction does not carry the expected payload");
  }
  if ((tx.version !== undefined && tx.version !== 0) || (tx.gas !== undefined && tx.gas !== "0")) {
    throw new TransactionBuildError("only native version-0 transactions are built");
  }
}

/** Builds and signs ONE atomic 2-output transaction from the given UTXOs. Nothing is broadcast. */
export async function buildAtomicTwoOutputTransaction(
  kaspa: KaspaWasm,
  key: BuyerKey,
  params: AtomicTwoOutputParams & { utxos: UtxoEntry[]; network?: string },
): Promise<BuiltAtomicTwoOutput> {
  const network = resolveNetwork(params.network ?? NETWORK_TESTNET);
  if (!key.address.startsWith(`${NETWORK_ADDRESS_PREFIX[network]}:`)) {
    throw new ConfigurationError(`the buyer key ${key.address} is not on ${network}`);
  }
  const plan = validateAtomicTwoOutput(params, { network, payerAddress: key.address });
  const maxNetworkFeeSompi = optionalSompi(params.maxNetworkFeeSompi, DEFAULT_MAX_NETWORK_FEE_SOMPI, "maxNetworkFeeSompi", true);
  const minChangeSompi = optionalSompi(params.minChangeSompi, DEFAULT_MIN_CHANGE_SOMPI, "minChangeSompi");
  const needed = plan.swapInputSompi + plan.protocolFeeSompi;
  if (!Array.isArray(params.utxos)) throw new ConfigurationError("utxos must be an array");
  const foreign = params.utxos.filter((entry) => entry.address !== undefined && entry.address !== key.address);
  if (foreign.length > 0) {
    throw new TransactionBuildError(
      `only UTXOs of ${key.address} can be signed (the gateway rejects payments from more than ${MAX_INPUT_ADDRESSES} addresses)`,
    );
  }
  const ordered = [...params.utxos].sort(byAmountDescending);
  if (ordered.length === 0) throw new InsufficientFundsError(`no spendable UTXOs for ${key.address}`);
  const balance = ordered.reduce((sum, entry) => sum + entry.amount, 0n);
  if (balance < needed) throw new InsufficientFundsError(`balance of ${key.address} is below the required ${needed} sompi`);

  let running = 0n;
  let count = 0;
  for (const entry of ordered) {
    running += entry.amount;
    count += 1;
    if (running >= needed + maxNetworkFeeSompi) break;
  }
  let chosen: WasmPendingTransaction | undefined;
  let lastError: unknown;
  for (; count <= ordered.length && chosen === undefined; count += 1) {
    const prefix = ordered.slice(0, count);
    for (const candidate of [[...prefix].reverse(), prefix]) {
      let pending: WasmPendingTransaction[];
      try {
        pending = await planAtomic(kaspa, key, candidate, plan, params.payload);
      } catch (err) {
        if (String(err).includes("Insufficient funds") && count === ordered.length) {
          throw new InsufficientFundsError(`${key.address} cannot fund ${needed} sompi plus the network fee`, { cause: err });
        }
        lastError = err;
        continue;
      }
      const only = pending[0];
      if (pending.length !== 1 || only === undefined) {
        lastError = new TransactionBuildError(`payment needs ${pending.length} chained transactions`);
        continue;
      }
      const leftover = changeOf(only);
      if (leftover > 0n && leftover < minChangeSompi) {
        lastError = new DustChangeError(`change of ${leftover} sompi is below ${minChangeSompi}; adding inputs`);
        continue;
      }
      chosen = only;
      break;
    }
  }
  if (chosen === undefined) {
    if (balance - needed - maxNetworkFeeSompi < minChangeSompi) {
      throw new DustChangeError(
        `${key.address} holds ${balance} sompi: paying ${needed} sompi would leave change below ${minChangeSompi} sompi. Refusing to donate it to the miner fee`,
        { cause: lastError },
      );
    }
    throw new TransactionBuildError(
      `payment needs several chained transactions or exceeds storage mass; consolidate the wallet first (${String(lastError)})`,
      { cause: lastError },
    );
  }
  if (chosen.type !== "final") throw new TransactionBuildError("the SDK produced a batch transaction instead of a final payment");
  if (chosen.feeAmount > maxNetworkFeeSompi) throw new NetworkFeeTooHighError(chosen.feeAmount, maxNetworkFeeSompi);
  try {
    chosen.sign([new kaspa.PrivateKey(key.exportSecretHex())]);
  } catch (err) {
    throw new TransactionBuildError(`signing failed: ${String(err)}`, { cause: err });
  }
  const serializedTx = chosen.transaction.serializeToSafeJSON();
  const safe = JSON.parse(serializedTx) as SafeTx;
  verifyAtomicLayout(safe, {
    ...plan,
    payerAddress: key.address,
    minChangeSompi,
    ...(params.payload !== undefined ? { payload: params.payload } : {}),
  });
  const changeSompi = safe.outputs.length > 2 ? BigInt(safe.outputs[2]?.value ?? "0") : 0n;
  const offered = new Map(ordered.map((entry) => [outpointKey(entry.outpoint), entry]));
  let inputTotal = 0n;
  const spentOutpoints: Outpoint[] = [];
  for (const input of safe.inputs) {
    const entry = offered.get(outpointKey(input));
    if (entry === undefined) throw new TransactionBuildError("transaction spends an outpoint that was not offered to the builder");
    inputTotal += entry.amount;
    spentOutpoints.push({ transactionId: input.transactionId, index: input.index });
  }
  if (inputTotal !== needed + changeSompi + chosen.feeAmount) {
    throw new TransactionBuildError("inputs do not balance the two outputs, the change and the network fee exactly");
  }
  if (safe.id !== chosen.transaction.id) throw new TransactionBuildError("transaction id changed while serialising");
  return {
    txId: safe.id,
    serializedTx,
    payerAddress: key.address,
    depositAddress: plan.depositAddress,
    swapInputSompi: plan.swapInputSompi,
    treasuryAddress: plan.treasuryAddress,
    protocolFeeSompi: plan.protocolFeeSompi,
    totalBuyerSompi: needed,
    networkFeeSompi: chosen.feeAmount,
    changeSompi,
    spentOutpoints,
  };
}

/** Broadcast a built payment and require the node to report exactly its txid. */
export async function broadcastAtomicTwoOutput(built: BuiltAtomicTwoOutput, submit: TransactionSubmitter): Promise<string> {
  const reported = await submit(built.serializedTx);
  if (typeof reported !== "string" || reported.trim().toLowerCase() !== built.txId.toLowerCase()) {
    throw new RpcError(`the node reported txid ${String(reported)} for the atomic payment ${built.txId}`);
  }
  return built.txId;
}

export interface RpcTransactionSubmitterOptions {
  /** Explicit wRPC URL; default: the public Resolver for `network`. */
  rpcUrl?: string;
  /** `kaspa:testnet-10` (default) or `kaspa:mainnet`; the node must report exactly this network. */
  network?: KasGateNetwork;
  kaspa?: KaspaWasm;
}

interface SubmitRpc {
  connect(): Promise<void>;
  disconnect(): Promise<void>;
  getServerInfo(): Promise<{ networkId?: unknown }>;
  submitTransaction(request: { transaction: unknown; allowOrphan: boolean }): Promise<{ transactionId: unknown }>;
}

/** wRPC submitter: connects per call, refuses a node on another network, broadcasts and disconnects. */
export function createRpcTransactionSubmitter(options: RpcTransactionSubmitterOptions = {}): TransactionSubmitter {
  const network = resolveNetwork(options.network ?? NETWORK_TESTNET);
  const networkId = NETWORK_ID[network];
  return async (serializedTx) => {
    const kaspa = await loadKaspa(options.kaspa);
    const ctor = kaspa.RpcClient as unknown as new (config: Record<string, unknown>) => SubmitRpc;
    const rpc = new ctor(
      options.rpcUrl !== undefined ? { url: options.rpcUrl, networkId } : { resolver: new kaspa.Resolver(), networkId },
    );
    try {
      await rpc.connect();
      const info = await rpc.getServerInfo();
      if (String(info.networkId) !== networkId) throw new RpcError(`refusing to broadcast: the node is not on ${networkId}`);
      const wasm = kaspa as unknown as { Transaction: { deserializeFromSafeJSON(json: string): unknown } };
      const result = await rpc.submitTransaction({
        transaction: wasm.Transaction.deserializeFromSafeJSON(serializedTx),
        allowOrphan: false,
      });
      return String(result.transactionId);
    } catch (cause) {
      if (cause instanceof KasGateError) throw cause;
      throw new RpcError(`submit_transaction failed: ${scrubRpcError(cause, options.rpcUrl)}`);
    } finally {
      await rpc.disconnect().catch(() => undefined);
    }
  };
}

/**
 * Hides outpoints spent by payments and offers their unconfirmed change, each for a bounded time (the node's
 * confirmed UTXO set lags one block). `KasGateClient` shares ONE ledger between its 402 payment builder and
 * `payAtomicTwoOutput`, so back-to-back payments of either kind never select the same UTXO.
 */
export class AtomicUtxoLedger {
  readonly #spent = new Map<string, number>();
  readonly #change = new Map<string, { entry: UtxoEntry; expires: number }>();
  readonly #ttl: number;
  readonly #clock: () => number;

  constructor(ttlMs: number = DEFAULT_UTXO_QUARANTINE_MS, clock: () => number = Date.now) {
    this.#ttl = ttlMs;
    this.#clock = clock;
  }

  #prune(): void {
    const now = this.#clock();
    for (const [k, expires] of this.#spent) if (expires <= now) this.#spent.delete(k);
    for (const [k, v] of this.#change) if (v.expires <= now) this.#change.delete(k);
  }

  available(confirmed: UtxoEntry[]): UtxoEntry[] {
    this.#prune();
    const seen = new Set(confirmed.map((entry) => outpointKey(entry.outpoint)));
    const usable = confirmed.filter((entry) => !this.#spent.has(outpointKey(entry.outpoint)));
    for (const [k, { entry }] of this.#change) if (!seen.has(k) && !this.#spent.has(k)) usable.push(entry);
    return usable;
  }

  /** Broadcast accepted: hide the inputs, expose the change. */
  markSpent(built: LedgerPayment, key: BuyerKey): void {
    this.quarantine(built);
    if (built.changeSompi > 0n) {
      const outpoint = { transactionId: built.txId, index: 2 };
      this.#change.set(outpointKey(outpoint), {
        expires: this.#clock() + this.#ttl,
        entry: {
          outpoint,
          amount: built.changeSompi,
          scriptPublicKey: { version: 0, script: key.script },
          address: key.address,
          blockDaaScore: 0n,
          isCoinbase: false,
        },
      });
    }
  }

  /** Outcome unknown: hide the inputs, never trust the change. */
  quarantine(built: LedgerPayment): void {
    const expires = this.#clock() + this.#ttl;
    for (const outpoint of built.spentOutpoints) {
      this.#spent.set(outpointKey(outpoint), expires);
      this.#change.delete(outpointKey(outpoint));
    }
  }
}

export interface PayAtomicTwoOutputOptions extends AtomicTwoOutputParams {
  /** The buyer's 64-hex secret key (or pass `key`). */
  privateKeyHex?: string;
  /** The buyer key (its address prefix must match `network`). */
  key?: BuyerKey;
  /** `kaspa:testnet-10` (default) or `kaspa:mainnet`. */
  network?: string;
  /** Confirmed UTXOs of the buyer (default: wRPC through `rpcUrl` / the public Resolver). */
  utxoProvider?: (address: string) => Promise<UtxoEntry[]>;
  /** Broadcasts the signed transaction (default: wRPC through `rpcUrl` / the public Resolver). */
  submit?: TransactionSubmitter;
  kaspa?: KaspaWasm;
  rpcUrl?: string;
}

/**
 * Validate, fetch the buyer's UTXOs, build and sign ONE atomic 2-output transaction, broadcast it and return it.
 * Validation runs first: a bad amount or address never fetches a UTXO, signs or broadcasts anything. Hand the returned
 * `txId` to `POST /v1/pay/stablecoin/settlements/{id}/payment` as `buyer_kas_txid`.
 */
export async function payAtomicTwoOutput(options: PayAtomicTwoOutputOptions): Promise<BuiltAtomicTwoOutput> {
  if (options === null || typeof options !== "object") throw new ConfigurationError("options must be an object");
  const network = resolveNetwork(options.network ?? NETWORK_TESTNET);
  let key: BuyerKey;
  if (options.key !== undefined) {
    if (!(options.key instanceof BuyerKey)) throw new ConfigurationError("key must be a BuyerKey");
    key = options.key;
  } else if (options.privateKeyHex !== undefined) {
    key = BuyerKey.fromHex(options.privateKeyHex, `${NETWORK_ADDRESS_PREFIX[network]}:`);
  } else {
    throw new ConfigurationError("pass privateKeyHex or key");
  }
  if (!key.address.startsWith(`${NETWORK_ADDRESS_PREFIX[network]}:`)) {
    throw new ConfigurationError(`the buyer key ${key.address} is not on ${network}`);
  }
  validateAtomicTwoOutput(options, { network, payerAddress: key.address });
  const rpc = {
    network,
    ...(options.rpcUrl !== undefined ? { rpcUrl: options.rpcUrl } : {}),
    ...(options.kaspa !== undefined ? { kaspa: options.kaspa } : {}),
  };
  const utxoProvider = options.utxoProvider ?? createRpcUtxoProvider(rpc);
  const submit = options.submit ?? createRpcTransactionSubmitter(rpc);
  const kaspa = await loadKaspa(options.kaspa);
  const utxos = await utxoProvider(key.address);
  const built = await buildAtomicTwoOutputTransaction(kaspa, key, { ...options, utxos, network });
  await broadcastAtomicTwoOutput(built, submit);
  return built;
}

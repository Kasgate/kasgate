/** Payment layout and the default payment builder, a single real Kaspa transaction made with the Kaspa WASM SDK. */

import {
  DEFAULT_MAX_NETWORK_FEE_SOMPI,
  DEFAULT_MIN_CHANGE_SOMPI,
  DEFAULT_MIN_OUTPUT_SOMPI,
  DEFAULT_UTXO_QUARANTINE_MS,
  GATEWAY_MAX_RAW_TX_CHARS,
  type KasGateNetwork,
  MAX_INPUT_ADDRESSES,
  NETWORK_ID,
  NETWORK_TYPE,
  networkOfAddress,
} from "./constants.js";
import {
  DustChangeError,
  InsufficientFundsError,
  NetworkFeeTooHighError,
  TransactionBuildError,
} from "./errors.js";
import { type KaspaWasm, type WasmPendingTransaction, loadKaspa } from "./kaspa.js";
import { type BuyerKey, scriptForAddress } from "./keys.js";
import { bytesToHex, paymentPayload } from "./protocol.js";

export interface Outpoint {
  transactionId: string;
  index: number;
}

export interface UtxoEntry {
  outpoint: Outpoint;
  amount: bigint;
  scriptPublicKey?: { version: number; script: string };
  address?: string;
  blockDaaScore?: bigint;
  isCoinbase?: boolean;
}

export interface BuiltPayment {
  txId: string;
  rawTx: string;
  payerAddress: string;
  merchantSompi: bigint;
  feeSompi: bigint;
  networkFeeSompi: bigint;
  changeSompi: bigint;
  spentOutpoints: Outpoint[];
}

export interface BuildPaymentParams {
  payTo: string;
  feeTo: string;
  merchantSompi: bigint;
  feeSompi: bigint;
  nonce: string;
  utxos: UtxoEntry[];
  minOutputSompi?: bigint;
  maxNetworkFeeSompi?: bigint;
  minChangeSompi?: bigint;
}

export type PaymentBuilder = (params: BuildPaymentParams) => BuiltPayment | Promise<BuiltPayment>;

export interface PaymentBuilderOptions {
  /** A loaded Kaspa WASM SDK; default: dynamic import from the KASPA_WASM_PATH folder. */
  kaspa?: KaspaWasm;
  /** How long spent inputs stay hidden and unconfirmed change stays usable, in milliseconds. */
  quarantineMs?: number;
  clock?: () => number;
}

interface SafeTransaction {
  id: string;
  version: number;
  inputs: Array<{
    transactionId: string;
    index: number;
    sequence: string;
    sigOpCount: number;
    computeBudget?: number;
    signatureScript: string;
    utxo: { amount: string; scriptPublicKey: string; blockDaaScore: string; isCoinbase: boolean };
  }>;
  outputs: Array<{ value: string; scriptPublicKey: string }>;
  lockTime: string;
  subnetworkId: string;
  gas: string;
  mass?: string;
  storageMass?: string;
  payload: string;
}

function assertPositiveSplit(merchantSompi: bigint, feeSompi: bigint, minOutputSompi: bigint): void {
  if (merchantSompi < 2n * minOutputSompi || feeSompi < minOutputSompi) {
    throw new TransactionBuildError(
      `refusing to build outputs ${merchantSompi}/${feeSompi}: merchant must be >= ${2n * minOutputSompi} and fee >= ${minOutputSompi} sompi`,
    );
  }
}

const byAmountDescending = (a: UtxoEntry, b: UtxoEntry): number =>
  a.amount < b.amount ? 1 : a.amount > b.amount ? -1 : 0;

const MAX_PLANNED_TRANSACTIONS = 8;

const outpointKey = (o: Outpoint): string => `${o.transactionId}:${o.index}`;

/** Script of an output as the SDK's safe JSON prints it: 2-byte version prefix then the script. */
const withVersion = (script: string): string => `0000${script}`;

function wasmEntry(entry: UtxoEntry, payerAddress: string, payerScript: string): Record<string, unknown> {
  return {
    address: entry.address ?? payerAddress,
    outpoint: { transactionId: entry.outpoint.transactionId, index: entry.outpoint.index },
    amount: entry.amount,
    scriptPublicKey: entry.scriptPublicKey ?? { version: 0, script: payerScript },
    blockDaaScore: entry.blockDaaScore ?? 0n,
    isCoinbase: entry.isCoinbase ?? false,
  };
}

/**
 * The default builder: ONE real, signed Kaspa transaction made with the Kaspa WASM SDK `Generator`
 * (the same flow as the Python buyer SDK). outputs[0] pays the merchant, outputs[1] the treasury, change
 * (if any) goes last to the payer, and the payload is `kasgate:v1:<nonce>`. Change is never below
 * `minChangeSompi` and is never left to the miner: the builder spends more inputs or fails. The SDK is an
 * official Kaspa WASM SDK (GitHub release, see KASPA_WASM_PATH), loaded on first use.
 */
export function createPaymentBuilder(key: BuyerKey, options: PaymentBuilderOptions = {}): PaymentBuilder {
  const quarantineMs = options.quarantineMs ?? DEFAULT_UTXO_QUARANTINE_MS;
  const clock = options.clock ?? Date.now;
  const spent = new Map<string, number>();
  const change = new Map<string, { entry: UtxoEntry; expires: number }>();

  const prune = (): void => {
    const now = clock();
    for (const [k, expires] of spent) if (expires <= now) spent.delete(k);
    for (const [k, value] of change) if (value.expires <= now) change.delete(k);
  };

  return async (params) => {
    const kaspa = await loadKaspa(options.kaspa);
    prune();
    const offered = [
      ...params.utxos.filter((entry) => !spent.has(outpointKey(entry.outpoint))),
      ...[...change.values()]
        .map((value) => value.entry)
        .filter(
          (entry) =>
            !spent.has(outpointKey(entry.outpoint)) &&
            !params.utxos.some((known) => outpointKey(known.outpoint) === outpointKey(entry.outpoint)),
        ),
    ];
    const built = await buildPaymentTransaction(kaspa, key, { ...params, utxos: offered });
    const expires = clock() + quarantineMs;
    for (const outpoint of built.spentOutpoints) {
      spent.set(outpointKey(outpoint), expires);
      change.delete(outpointKey(outpoint));
    }
    if (built.changeSompi > 0n) {
      const changeOutpoint = { transactionId: built.txId, index: 2 };
      change.set(outpointKey(changeOutpoint), {
        expires,
        entry: {
          outpoint: changeOutpoint,
          amount: built.changeSompi,
          scriptPublicKey: { version: 0, script: key.script },
          address: key.address,
          blockDaaScore: 0n,
          isCoinbase: false,
        },
      });
    }
    return built;
  };
}

async function plan(
  kaspa: KaspaWasm,
  key: BuyerKey,
  entries: readonly UtxoEntry[],
  params: BuildPaymentParams,
  payload: Uint8Array,
): Promise<WasmPendingTransaction[]> {
  const network = payerNetwork(key, params);
  const privateKey = new kaspa.PrivateKey(key.exportSecretHex());
  const payer = privateKey.toAddress(NETWORK_TYPE[network]);
  const generator = new kaspa.Generator({
    entries: entries.map((entry) => wasmEntry(entry, key.address, key.script)),
    changeAddress: payer,
    networkId: NETWORK_ID[network],
    outputs: [
      { address: params.payTo, amount: params.merchantSompi },
      { address: params.feeTo, amount: params.feeSompi },
    ],
    payload,
    priorityFee: 0n,
  });
  const pending: WasmPendingTransaction[] = [];
  for (let item = await generator.next(); item; item = await generator.next()) {
    pending.push(item);
    if (pending.length > MAX_PLANNED_TRANSACTIONS) break;
  }
  return pending;
}

/** The payer's network (from its address prefix). `payTo` and `feeTo` must be on the same network: a payment is
 * never built across networks (e.g. a testnet-10 wallet paying a `kaspa:` challenge, or the reverse). */
export function payerNetwork(key: Pick<BuyerKey, "address">, params: Pick<BuildPaymentParams, "payTo" | "feeTo">): KasGateNetwork {
  const network = networkOfAddress(key.address);
  if (network === undefined) throw new TransactionBuildError(`unsupported payer address ${key.address}`);
  for (const [label, address] of [
    ["payTo", params.payTo],
    ["feeTo", params.feeTo],
  ] as const) {
    if (networkOfAddress(address) !== network) {
      throw new TransactionBuildError(`${label} ${address} is not on the payer's network ${network}; refusing to build`);
    }
  }
  return network;
}

function changeOf(item: WasmPendingTransaction): bigint {
  const safe = JSON.parse(item.transaction.serializeToSafeJSON()) as SafeTransaction;
  return safe.outputs.length > 2 ? BigInt(safe.outputs[2]?.value ?? "0") : 0n;
}

/** Builds and signs one payment transaction. Exported for tests and for callers that bring their own UTXOs. */
export async function buildPaymentTransaction(
  kaspa: KaspaWasm,
  key: BuyerKey,
  params: BuildPaymentParams,
): Promise<BuiltPayment> {
  const minOutputSompi = params.minOutputSompi ?? DEFAULT_MIN_OUTPUT_SOMPI;
  const maxNetworkFeeSompi = params.maxNetworkFeeSompi ?? DEFAULT_MAX_NETWORK_FEE_SOMPI;
  const minChangeSompi = params.minChangeSompi ?? DEFAULT_MIN_CHANGE_SOMPI;
  assertPositiveSplit(params.merchantSompi, params.feeSompi, minOutputSompi);
  const payload = paymentPayload(params.nonce);
  const needed = params.merchantSompi + params.feeSompi;

  const foreign = params.utxos.filter((entry) => entry.address !== undefined && entry.address !== key.address);
  if (foreign.length > 0) {
    throw new TransactionBuildError(
      `only UTXOs of ${key.address} can be signed (the gateway rejects payments from more than ${MAX_INPUT_ADDRESSES} addresses)`,
    );
  }
  const ordered = [...params.utxos].sort(byAmountDescending);
  if (ordered.length === 0) throw new InsufficientFundsError(`no spendable UTXOs for ${key.address}`);
  const balance = ordered.reduce((sum, entry) => sum + entry.amount, 0n);
  if (balance < needed) {
    throw new InsufficientFundsError(`balance of ${key.address} is below the required ${needed} sompi`);
  }

  // Smallest prefix of the largest UTXOs that can pay; widen it on a storage-mass error, a chained plan or small change.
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
        pending = await plan(kaspa, key, candidate, params, payload);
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
  if (chosen.type !== "final") {
    throw new TransactionBuildError("the SDK produced a batch transaction instead of a final payment");
  }
  if (chosen.feeAmount > maxNetworkFeeSompi) throw new NetworkFeeTooHighError(chosen.feeAmount, maxNetworkFeeSompi);
  try {
    chosen.sign([new kaspa.PrivateKey(key.exportSecretHex())]);
  } catch (err) {
    throw new TransactionBuildError(`signing failed: ${String(err)}`, { cause: err });
  }

  const safe = JSON.parse(chosen.transaction.serializeToSafeJSON()) as SafeTransaction;
  verifyLayout(safe, key, params, payload, minOutputSompi);
  const rawTx = JSON.stringify(toGatewayJson(safe), bigintReplacer).replace(/"__BIG(\d+)__"/g, "$1");
  if (rawTx.length > GATEWAY_MAX_RAW_TX_CHARS) {
    throw new TransactionBuildError("rawTx exceeds the gateway limit; consolidate the wallet's UTXOs");
  }
  return {
    txId: safe.id,
    rawTx,
    payerAddress: key.address,
    merchantSompi: params.merchantSompi,
    feeSompi: params.feeSompi,
    networkFeeSompi: chosen.feeAmount,
    changeSompi: safe.outputs.length > 2 ? BigInt(safe.outputs[2]?.value ?? "0") : 0n,
    spentOutpoints: safe.inputs.map((input) => ({ transactionId: input.transactionId, index: input.index })),
  };
}

function verifyLayout(
  tx: SafeTransaction,
  key: BuyerKey,
  params: BuildPaymentParams,
  payload: Uint8Array,
  minOutputSompi: bigint,
): void {
  if (tx.outputs.length !== 2 && tx.outputs.length !== 3) {
    throw new TransactionBuildError(`unexpected output count ${tx.outputs.length}`);
  }
  const expected: Array<[bigint, string]> = [
    [params.merchantSompi, withVersion(scriptForAddress(params.payTo))],
    [params.feeSompi, withVersion(scriptForAddress(params.feeTo))],
  ];
  expected.forEach(([value, script], index) => {
    const output = tx.outputs[index];
    if (output === undefined || BigInt(output.value) !== value || output.scriptPublicKey !== script) {
      throw new TransactionBuildError(`output ${index} does not match the required payment`);
    }
    if (value < minOutputSompi) throw new TransactionBuildError("a payment output is below the minimum output floor");
  });
  const changeOutput = tx.outputs[2];
  if (changeOutput !== undefined && changeOutput.scriptPublicKey !== withVersion(key.script)) {
    throw new TransactionBuildError("change output does not return to the payer address");
  }
  if (tx.payload.toLowerCase() !== bytesToHex(payload)) {
    throw new TransactionBuildError("signed transaction does not carry the challenge payload");
  }
  if (tx.version !== 0 || tx.gas !== "0") {
    throw new TransactionBuildError("only native version-0 transactions are accepted by the gateway");
  }
}

function bigintReplacer(_key: string, value: unknown): unknown {
  return typeof value === "bigint" ? `__BIG${value}__` : value;
}

function splitScript(spk: string): { version: number; script: string } {
  return { version: Number.parseInt(spk.slice(0, 4), 16), script: spk.slice(4) };
}

/** The shape the gateway parses with `Transaction.from_dict`: numbers as JSON numbers, nested outpoint and script. */
function toGatewayJson(tx: SafeTransaction): object {
  return {
    id: tx.id,
    version: tx.version,
    inputs: tx.inputs.map((input) => ({
      previousOutpoint: { transactionId: input.transactionId, index: input.index },
      signatureScript: input.signatureScript,
      sequence: BigInt(input.sequence),
      sigOpCount: input.sigOpCount,
      computeBudget: input.computeBudget ?? 0,
      utxo: {
        address: null,
        outpoint: { transactionId: input.transactionId, index: input.index },
        amount: BigInt(input.utxo.amount),
        scriptPublicKey: splitScript(input.utxo.scriptPublicKey),
        blockDaaScore: BigInt(input.utxo.blockDaaScore),
        isCoinbase: input.utxo.isCoinbase,
        covenantId: null,
      },
    })),
    outputs: tx.outputs.map((output) => ({
      value: BigInt(output.value),
      scriptPublicKey: splitScript(output.scriptPublicKey),
      covenant: null,
    })),
    lockTime: BigInt(tx.lockTime),
    subnetworkId: tx.subnetworkId,
    gas: BigInt(tx.gas),
    payload: tx.payload,
    mass: BigInt(tx.storageMass ?? tx.mass ?? "0"),
    storageMass: BigInt(tx.storageMass ?? tx.mass ?? "0"),
  };
}

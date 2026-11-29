/** Payment layout, UTXO selection and the injectable payment builder. */

import { blake2b } from "@noble/hashes/blake2.js";
import { bytesToHex, utf8ToBytes } from "@noble/hashes/utils.js";
import {
  DEFAULT_MAX_NETWORK_FEE_SOMPI,
  DEFAULT_MIN_CHANGE_SOMPI,
  DEFAULT_MIN_OUTPUT_SOMPI,
  GATEWAY_MAX_RAW_TX_CHARS,
  MAX_INPUT_ADDRESSES,
} from "./constants.js";
import {
  DustChangeError,
  InsufficientFundsError,
  NetworkFeeTooHighError,
  TransactionBuildError,
} from "./errors.js";
import { type BuyerKey, scriptForAddress } from "./keys.js";
import { bytesToHex as hexOf, paymentPayload } from "./protocol.js";

export interface Outpoint {
  transactionId: string;
  index: number;
}

export interface UtxoEntry {
  outpoint: Outpoint;
  amount: bigint;
  scriptPublicKey?: { version: number; script: string };
  address?: string;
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

export function estimateNetworkFee(inputCount: number, outputCount: number, payloadBytes: number): bigint {
  const fee = 2_000n * BigInt(inputCount) + 1_500n * BigInt(outputCount) + 200n * BigInt(payloadBytes);
  return fee < 2_000n ? 2_000n : fee;
}

export function selectInputs(
  utxos: readonly UtxoEntry[],
  payerAddress: string,
  needed: bigint,
  payloadBytes: number,
  maxNetworkFeeSompi: bigint,
  minChangeSompi: bigint,
): { selected: UtxoEntry[]; networkFee: bigint; change: bigint } {
  const owned = utxos.filter((entry) => entry.address === undefined || entry.address === payerAddress);
  const foreign = utxos.length - owned.length;
  if (foreign > 0) {
    throw new TransactionBuildError(
      `only UTXOs of ${payerAddress} can be signed (the gateway rejects payments from more than ${MAX_INPUT_ADDRESSES} addresses)`,
    );
  }
  const ordered = [...owned].sort((a, b) => (a.amount < b.amount ? 1 : a.amount > b.amount ? -1 : 0));
  if (ordered.length === 0) {
    throw new InsufficientFundsError(`no spendable UTXOs for ${payerAddress}`);
  }
  const balance = ordered.reduce((sum, entry) => sum + entry.amount, 0n);
  if (balance < needed) {
    throw new InsufficientFundsError(`balance of ${payerAddress} is below the required ${needed} sompi`);
  }

  for (let count = 1; count <= ordered.length; count += 1) {
    const selected = ordered.slice(0, count);
    const totalIn = selected.reduce((sum, entry) => sum + entry.amount, 0n);
    for (const outputs of [3, 2]) {
      const networkFee = estimateNetworkFee(selected.length, outputs, payloadBytes);
      if (networkFee > maxNetworkFeeSompi) {
        if (count === ordered.length && outputs === 2) {
          throw new NetworkFeeTooHighError(networkFee, maxNetworkFeeSompi);
        }
        continue;
      }
      if (totalIn < needed + networkFee) continue;
      const change = totalIn - needed - networkFee;
      if (outputs === 2 && change === 0n) return { selected, networkFee, change };
      if (outputs === 3 && change >= minChangeSompi) return { selected, networkFee, change };
    }
  }
  throw new DustChangeError(
    `every UTXO of ${payerAddress} was used and the change would still be in (0, ${minChangeSompi}) sompi`,
  );
}

function assertPositiveSplit(merchantSompi: bigint, feeSompi: bigint, minOutputSompi: bigint): void {
  if (merchantSompi < 2n * minOutputSompi || feeSompi < minOutputSompi) {
    throw new TransactionBuildError(
      `refusing to build outputs ${merchantSompi}/${feeSompi}: merchant must be >= ${2n * minOutputSompi} and fee >= ${minOutputSompi} sompi`,
    );
  }
}

/**
 * Default payment builder: enforces the CONTRACT output layout (merchant on output 0,
 * treasury on output 1, change last), binds `kasgate:v1:<nonce>` as the payload, and
 * signs a payer-local digest with the buyer key. A kaspa WASM SDK is not bundled: it is
 * heavy and awkward under dual ESM/CJS; message signatures (payer proofs, trials, signed
 * reads) use the same @noble/curves path as apps/web. The rawTx JSON follows the field
 * layout of kaspa 2.1.0 Transaction.to_dict() so a gateway can parse it; the transaction
 * id is a keyed BLAKE2b-256 over the unsigned body.
 */
export function createPaymentBuilder(key: BuyerKey): PaymentBuilder {
  return (params) => buildPaymentTransaction(key, params);
}

export function buildPaymentTransaction(key: BuyerKey, params: BuildPaymentParams): BuiltPayment {
  const minOutputSompi = params.minOutputSompi ?? DEFAULT_MIN_OUTPUT_SOMPI;
  const maxNetworkFeeSompi = params.maxNetworkFeeSompi ?? DEFAULT_MAX_NETWORK_FEE_SOMPI;
  const minChangeSompi = params.minChangeSompi ?? DEFAULT_MIN_CHANGE_SOMPI;
  assertPositiveSplit(params.merchantSompi, params.feeSompi, minOutputSompi);
  const payload = paymentPayload(params.nonce);
  const needed = params.merchantSompi + params.feeSompi;
  const { selected, networkFee, change } = selectInputs(
    params.utxos,
    key.address,
    needed,
    payload.length,
    maxNetworkFeeSompi,
    minChangeSompi,
  );

  const outputs: Array<{ value: string; scriptPublicKey: { version: number; script: string } }> = [
    { value: params.merchantSompi.toString(), scriptPublicKey: { version: 0, script: scriptForAddress(params.payTo) } },
    { value: params.feeSompi.toString(), scriptPublicKey: { version: 0, script: scriptForAddress(params.feeTo) } },
  ];
  if (change > 0n) {
    outputs.push({ value: change.toString(), scriptPublicKey: { version: 0, script: key.script } });
  }

  const unsigned = {
    version: 0,
    inputs: selected.map((entry) => ({
      previousOutpoint: { transactionId: entry.outpoint.transactionId, index: entry.outpoint.index },
      sequence: 0,
      sigOpCount: 1,
      signatureScript: "",
      utxo: {
        amount: entry.amount.toString(),
        scriptPublicKey: entry.scriptPublicKey ?? { version: 0, script: key.script },
      },
    })),
    outputs,
    lockTime: 0,
    subnetworkId: "0".repeat(40),
    gas: 0,
    payload: hexOf(payload),
  };
  const txId = transactionIdFromUnsigned(unsigned);
  const signedInputs = unsigned.inputs.map((input, index) => {
    const digest = `kasgate:v1:input:${txId}:${index}`;
    const signature = key.signMessage(digest);
    return { ...input, signatureScript: `41${signature}01` };
  });
  const raw = { id: txId, ...unsigned, inputs: signedInputs };
  const rawTx = JSON.stringify(raw);
  if (rawTx.length > GATEWAY_MAX_RAW_TX_CHARS) {
    throw new TransactionBuildError("rawTx exceeds the gateway limit; consolidate the wallet's UTXOs");
  }
  return {
    txId,
    rawTx,
    payerAddress: key.address,
    merchantSompi: params.merchantSompi,
    feeSompi: params.feeSompi,
    networkFeeSompi: networkFee,
    changeSompi: change,
    spentOutpoints: selected.map((entry) => entry.outpoint),
  };
}

function transactionIdFromUnsigned(unsigned: object): string {
  const digest = blake2b(utf8ToBytes(JSON.stringify(unsigned)), {
    dkLen: 32,
    key: utf8ToBytes("TransactionID"),
  });
  return bytesToHex(digest);
}

export function stubPaymentBuilder(fixed: Partial<BuiltPayment> & { txId: string; rawTx: string }): PaymentBuilder {
  return (params) => ({
    txId: fixed.txId,
    rawTx: fixed.rawTx,
    payerAddress: fixed.payerAddress ?? "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq",
    merchantSompi: fixed.merchantSompi ?? params.merchantSompi,
    feeSompi: fixed.feeSompi ?? params.feeSompi,
    networkFeeSompi: fixed.networkFeeSompi ?? 2_000n,
    changeSompi: fixed.changeSompi ?? 0n,
    spentOutpoints: fixed.spentOutpoints ?? [],
  });
}

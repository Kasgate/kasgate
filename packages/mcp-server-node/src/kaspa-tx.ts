/** Pure-TypeScript Kaspa v0 P2PK transaction builder, BIP-340 Schnorr sighash, and REST broadcaster. */

import { blake2b } from "@noble/hashes/blake2.js";
import { bytesToHex, hexToBytes, utf8ToBytes } from "@noble/hashes/utils.js";
import { scriptPublicKeyForAddress, type KaspaAgentKey } from "./crypto.js";

const SIGNING_KEY = utf8ToBytes("TransactionSigningHash");
const TX_ID_KEY = utf8ToBytes("TransactionID");
const ZERO_HASH = new Uint8Array(32);
const SUBNETWORK_NATIVE = "00".repeat(20);
const SIGHASH_ALL = 1;
const MIN_CHANGE_SOMPI = 10_000n;

export interface KaspaRestUtxo {
  transactionId: string;
  index: number;
  amount: bigint;
  scriptPublicKey: string;
  scriptVersion: number;
}

export interface KaspaPaymentOutput {
  address: string;
  amountSompi: bigint;
}

export interface BuiltSignedKaspaTx {
  txId: string;
  minerFeeSompi: bigint;
  totalSpentSompi: bigint;
  changeSompi: bigint;
  submitBody: {
    transaction: {
      version: number;
      inputs: Array<{
        previousOutpoint: { transactionId: string; index: number };
        signatureScript: string;
        sequence: number;
        sigOpCount: number;
      }>;
      outputs: Array<{
        amount: number;
        scriptPublicKey: { version: number; scriptPublicKey: string };
      }>;
      lockTime: number;
      subnetworkId: string;
      gas: number;
      payload: string;
    };
    allowOrphan: boolean;
  };
}

class KaspaHasher {
  readonly #parts: Uint8Array[] = [];
  readonly #key: Uint8Array;

  constructor(key: Uint8Array) {
    this.#key = key;
  }

  update(data: Uint8Array): this {
    this.#parts.push(data);
    return this;
  }

  le(value: bigint | number, bytes: number): this {
    const out = new Uint8Array(bytes);
    let v = BigInt(value);
    for (let i = 0; i < bytes; i += 1) {
      out[i] = Number(v & 0xffn);
      v >>= 8n;
    }
    return this.update(out);
  }

  varBytes(data: Uint8Array): this {
    return this.le(data.length, 8).update(data);
  }

  finalize(): Uint8Array {
    const total = this.#parts.reduce((acc, part) => acc + part.length, 0);
    const merged = new Uint8Array(total);
    let offset = 0;
    for (const part of this.#parts) {
      merged.set(part, offset);
      offset += part.length;
    }
    return blake2b(merged, { dkLen: 32, key: this.#key });
  }
}

function normalizeScriptHex(raw: string): { version: number; scriptHex: string } {
  const clean = raw.trim().toLowerCase();
  if (/^[0-9a-f]{4}20[0-9a-f]{64}ac$/.test(clean)) {
    return {
      version: Number.parseInt(clean.slice(0, 4), 16),
      scriptHex: clean.slice(4),
    };
  }
  return { version: 0, scriptHex: clean };
}

/** Parse Kaspa REST GET /addresses/<addr>/utxos JSON response. */
export function parseRestUtxos(raw: unknown, fallbackScriptHex: string): KaspaRestUtxo[] {
  if (!Array.isArray(raw)) {
    throw new Error("Kaspa REST UTXO response is not an array");
  }
  const utxos: KaspaRestUtxo[] = [];
  for (const item of raw) {
    if (typeof item !== "object" || item === null) continue;
    const rec = item as Record<string, unknown>;
    const outpoint = rec.outpoint as Record<string, unknown> | undefined;
    const entry = rec.utxoEntry as Record<string, unknown> | undefined;
    if (!outpoint || !entry) continue;
    const txId = typeof outpoint.transactionId === "string" ? outpoint.transactionId.toLowerCase() : "";
    const index = typeof outpoint.index === "number" ? outpoint.index : Number(outpoint.index);
    const amountRaw = entry.amount;
    if (!/^[0-9a-f]{64}$/.test(txId) || !Number.isInteger(index) || index < 0) continue;
    if (typeof amountRaw !== "string" && typeof amountRaw !== "number") continue;
    const amountStr = String(amountRaw);
    if (!/^[0-9]+$/.test(amountStr)) continue;
    const amount = BigInt(amountStr);
    if (amount <= 0n) continue;

    let scriptHex = fallbackScriptHex;
    let scriptVersion = 0;
    const spk = entry.scriptPublicKey;
    if (typeof spk === "string" && spk.length > 0) {
      const norm = normalizeScriptHex(spk);
      scriptHex = norm.scriptHex;
      scriptVersion = norm.version;
    } else if (typeof spk === "object" && spk !== null) {
      const spkRec = spk as Record<string, unknown>;
      if (typeof spkRec.scriptPublicKey === "string" && spkRec.scriptPublicKey.length > 0) {
        const norm = normalizeScriptHex(spkRec.scriptPublicKey);
        scriptHex = norm.scriptHex;
        scriptVersion = typeof spkRec.version === "number" ? spkRec.version : norm.version;
      }
    }

    utxos.push({
      transactionId: txId,
      index,
      amount,
      scriptPublicKey: scriptHex,
      scriptVersion,
    });
  }
  return utxos;
}

/** Deterministic conservative Kaspa L1 miner fee in sompi. */
export function estimateMinerFeeSompi(inputCount: number, outputCount: number, payloadBytes: number): bigint {
  return 3_000n + BigInt(inputCount) * 1_500n + BigInt(outputCount) * 1_000n + BigInt(payloadBytes) * 20n;
}

/** Compute Kaspa v0 SIGHASH_ALL Schnorr signature hash for a given input index. */
export function computeKaspaSighashAll(
  inputs: readonly KaspaRestUtxo[],
  outputs: ReadonlyArray<{ amount: bigint; scriptVersion: number; scriptHex: string }>,
  payloadHex: string,
  inputIndex: number,
): Uint8Array {
  const input = inputs[inputIndex];
  if (!input) {
    throw new Error(`Invalid input index ${inputIndex}`);
  }

  const prev = new KaspaHasher(SIGNING_KEY);
  for (const inp of inputs) {
    prev.update(hexToBytes(inp.transactionId)).le(inp.index, 4);
  }

  const seq = new KaspaHasher(SIGNING_KEY);
  for (let i = 0; i < inputs.length; i += 1) {
    seq.le(0n, 8);
  }

  const sigops = new KaspaHasher(SIGNING_KEY);
  for (let i = 0; i < inputs.length; i += 1) {
    sigops.le(1, 1);
  }

  const outs = new KaspaHasher(SIGNING_KEY);
  for (const out of outputs) {
    outs.le(out.amount, 8).le(out.scriptVersion, 2).varBytes(hexToBytes(out.scriptHex));
  }

  const payloadHash =
    payloadHex.length > 0
      ? new KaspaHasher(SIGNING_KEY).varBytes(hexToBytes(payloadHex)).finalize()
      : ZERO_HASH;

  const h = new KaspaHasher(SIGNING_KEY);
  h.le(0, 2) // version 0
    .update(prev.finalize())
    .update(seq.finalize())
    .update(sigops.finalize())
    .update(hexToBytes(input.transactionId))
    .le(input.index, 4)
    .le(input.scriptVersion, 2)
    .varBytes(hexToBytes(input.scriptPublicKey))
    .le(input.amount, 8)
    .le(0n, 8) // sequence
    .le(1, 1) // sigOpCount
    .update(outs.finalize())
    .le(0n, 8) // lockTime
    .update(hexToBytes(SUBNETWORK_NATIVE))
    .le(0n, 8) // gas
    .update(payloadHash)
    .update(Uint8Array.of(SIGHASH_ALL));

  return h.finalize();
}

/** Compute deterministic Kaspa v0 TransactionID (keyed BLAKE2b-256 without signature scripts). */
export function computeKaspaTxId(
  inputs: readonly KaspaRestUtxo[],
  outputs: ReadonlyArray<{ amount: bigint; scriptVersion: number; scriptHex: string }>,
  payloadHex: string,
): string {
  const h = new KaspaHasher(TX_ID_KEY);
  h.le(0, 2); // version
  h.le(inputs.length, 8);
  for (const inp of inputs) {
    h.update(hexToBytes(inp.transactionId)).le(inp.index, 4).varBytes(new Uint8Array(0)).le(0n, 8);
  }
  h.le(outputs.length, 8);
  for (const out of outputs) {
    h.le(out.amount, 8).le(out.scriptVersion, 2).varBytes(hexToBytes(out.scriptHex));
  }
  h.le(0n, 8); // lockTime
  h.update(hexToBytes(SUBNETWORK_NATIVE));
  h.le(0n, 8); // gas
  h.varBytes(payloadHex.length > 0 ? hexToBytes(payloadHex) : new Uint8Array(0));
  return bytesToHex(h.finalize());
}

/**
 * Select UTXOs and calculate exact outputs + miner fee BEFORE signing (so policy cap checks
 * run on the exact total including L1 miner fee before any signature is produced).
 */
export function planKaspaPaymentTx(input: {
  payerAddress: string;
  utxos: readonly KaspaRestUtxo[];
  outputs: readonly KaspaPaymentOutput[];
  payloadUtf8: string;
}): {
  selectedInputs: KaspaRestUtxo[];
  txOutputs: Array<{ amount: bigint; scriptVersion: number; scriptHex: string }>;
  payloadHex: string;
  paymentSumSompi: bigint;
  minerFeeSompi: bigint;
  totalSpentSompi: bigint;
  changeSompi: bigint;
} {
  if (input.outputs.length === 0) {
    throw new Error("Transaction must have at least one payment output");
  }

  const payerSpk = scriptPublicKeyForAddress(input.payerAddress);
  const payloadBytes = utf8ToBytes(input.payloadUtf8);
  const payloadHex = bytesToHex(payloadBytes);

  const txOutputs: Array<{ amount: bigint; scriptVersion: number; scriptHex: string }> = [];
  let paymentSumSompi = 0n;
  for (const out of input.outputs) {
    if (out.amountSompi <= 0n) {
      throw new Error("Payment output amount must be positive");
    }
    const spk = scriptPublicKeyForAddress(out.address);
    txOutputs.push({
      amount: out.amountSompi,
      scriptVersion: spk.version,
      scriptHex: spk.scriptHex,
    });
    paymentSumSompi += out.amountSompi;
  }

  // Sort UTXOs largest-first to minimize input count and miner fee
  const sorted = [...input.utxos].sort((a, b) => (b.amount > a.amount ? 1 : b.amount < a.amount ? -1 : 0));
  const selectedInputs: KaspaRestUtxo[] = [];
  let selectedSum = 0n;
  let minerFeeSompi = 0n;

  for (const utxo of sorted) {
    selectedInputs.push(utxo);
    selectedSum += utxo.amount;
    const feeWithChange = estimateMinerFeeSompi(selectedInputs.length, txOutputs.length + 1, payloadBytes.length);
    if (selectedSum >= paymentSumSompi + feeWithChange) {
      minerFeeSompi = feeWithChange;
      break;
    }
  }

  if (selectedInputs.length === 0) {
    throw new Error(`No spendable UTXOs found for ${input.payerAddress}`);
  }

  const feeNoChange = estimateMinerFeeSompi(selectedInputs.length, txOutputs.length, payloadBytes.length);
  if (selectedSum < paymentSumSompi + feeNoChange) {
    throw new Error(
      `Insufficient UTXO balance: have ${selectedSum} sompi, need at least ${paymentSumSompi + feeNoChange} sompi`,
    );
  }

  let changeSompi = selectedSum - paymentSumSompi - (minerFeeSompi || feeNoChange);
  if (changeSompi >= MIN_CHANGE_SOMPI) {
    minerFeeSompi = estimateMinerFeeSompi(selectedInputs.length, txOutputs.length + 1, payloadBytes.length);
    changeSompi = selectedSum - paymentSumSompi - minerFeeSompi;
    if (changeSompi >= MIN_CHANGE_SOMPI) {
      txOutputs.push({
        amount: changeSompi,
        scriptVersion: payerSpk.version,
        scriptHex: payerSpk.scriptHex,
      });
    } else {
      minerFeeSompi = selectedSum - paymentSumSompi;
      changeSompi = 0n;
    }
  } else {
    minerFeeSompi = selectedSum - paymentSumSompi;
    changeSompi = 0n;
  }

  return {
    selectedInputs,
    txOutputs,
    payloadHex,
    paymentSumSompi,
    minerFeeSompi,
    totalSpentSompi: paymentSumSompi + minerFeeSompi,
    changeSompi,
  };
}

/** Sign a planned Kaspa v0 P2PK transaction with the Agent Wallet key. */
export function signPlannedKaspaTx(
  plan: ReturnType<typeof planKaspaPaymentTx>,
  key: KaspaAgentKey,
): BuiltSignedKaspaTx {
  const signedInputs = plan.selectedInputs.map((inp, idx) => {
    const digest = computeKaspaSighashAll(plan.selectedInputs, plan.txOutputs, plan.payloadHex, idx);
    const sigHex = key.signDigest(digest);
    return {
      previousOutpoint: {
        transactionId: inp.transactionId,
        index: inp.index,
      },
      signatureScript: `41${sigHex}01`,
      sequence: 0,
      sigOpCount: 1,
    };
  });

  const txId = computeKaspaTxId(plan.selectedInputs, plan.txOutputs, plan.payloadHex);

  return {
    txId,
    minerFeeSompi: plan.minerFeeSompi,
    totalSpentSompi: plan.totalSpentSompi,
    changeSompi: plan.changeSompi,
    submitBody: {
      transaction: {
        version: 0,
        inputs: signedInputs,
        outputs: plan.txOutputs.map((out) => ({
          amount: Number(out.amount),
          scriptPublicKey: {
            version: out.scriptVersion,
            scriptPublicKey: out.scriptHex,
          },
        })),
        lockTime: 0,
        subnetworkId: SUBNETWORK_NATIVE,
        gas: 0,
        payload: plan.payloadHex,
      },
      allowOrphan: false,
    },
  };
}

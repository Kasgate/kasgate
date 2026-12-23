/** Pure-TypeScript Kaspa v0 P2PK transaction builder, BIP-340 Schnorr sighash, and REST broadcaster. */

import { blake2b } from "@noble/hashes/blake2.js";
import { bytesToHex, hexToBytes, utf8ToBytes } from "@noble/hashes/utils.js";
import { scriptPublicKeyForAddress, type KaspaAgentKey } from "./crypto.js";
import type { NetworkName } from "./types.js";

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

/** Kaspa v0 Schnorr signature script length: 0x41 || 64-byte signature || 0x01. */
const SCHNORR_SIG_SCRIPT_LEN = 66n;
/** rusty-kaspa v2.1.0 mass parameters (consensus params mass_per_tx_byte / mass_per_script_pub_key_byte). */
const MASS_PER_TX_BYTE = 1n;
const MASS_PER_SCRIPT_PUB_KEY_BYTE = 10n;
const GRAMS_PER_SIGOP = 1000n;

/** Minimum relay feerate floors in sompi per compute-mass gram. */
export const MIN_FEERATE_TESTNET_SOMPI_PER_GRAM = 100n;
export const MIN_FEERATE_MAINNET_SOMPI_PER_GRAM = 1n;

export function minFeerateSompiPerGram(network: NetworkName): bigint {
  return network === "testnet-10" ? MIN_FEERATE_TESTNET_SOMPI_PER_GRAM : MIN_FEERATE_MAINNET_SOMPI_PER_GRAM;
}

/**
 * Kaspa compute mass for a v0 transaction, matching rusty-kaspa v2.1.0
 * `MassCalculator::calc_non_contextual_masses`:
 *   estimated serialized size * mass_per_tx_byte
 *   + sum over outputs of (2 + script length) * mass_per_script_pub_key_byte
 *   + sum over inputs of sigOpCount * 1000.
 * A typical 1-input, 3-output payment with the kasgate:v1:<memo> payload has compute mass 2491.
 */
export function computeKaspaComputeMass(
  inputs: ReadonlyArray<{ sigOpCount?: number }>,
  outputs: ReadonlyArray<{ scriptVersion: number; scriptHex: string }>,
  payloadBytes: number,
): bigint {
  let size = 2n + 8n; // version + input count
  for (const _input of inputs) {
    // outpoint (32 + 4) + sig script length (8) + signature script + sequence (8)
    size += 36n + 8n + SCHNORR_SIG_SCRIPT_LEN + 8n;
  }
  size += 8n; // output count
  let spkMass = 0n;
  for (const out of outputs) {
    const scriptLen = BigInt(out.scriptHex.length / 2);
    size += 8n + 2n + 8n + scriptLen;
    spkMass += (2n + scriptLen) * MASS_PER_SCRIPT_PUB_KEY_BYTE;
  }
  size += 8n + 20n + 8n; // lock time + subnetwork id + gas
  size += 32n; // payload hash
  size += 8n + BigInt(payloadBytes); // payload length + payload
  let sigopMass = 0n;
  for (const input of inputs) {
    sigopMass += BigInt(input.sigOpCount ?? 1) * GRAMS_PER_SIGOP;
  }
  return size * MASS_PER_TX_BYTE + spkMass + sigopMass;
}

/** Miner fee priced from compute mass and feerate: ceil(computeMass * feerate). */
export function minerFeeForMass(computeMass: bigint, feerateSompiPerGram: bigint): bigint {
  if (feerateSompiPerGram <= 0n) {
    throw new Error("feerate must be positive");
  }
  return computeMass * feerateSompiPerGram;
}

/**
 * Read a live feerate (sompi per gram) from a Kaspa REST /info/fee-estimate body.
 * Uses the larger of normalBuckets[0].feerate and priorityBucket.feerate, then applies the network floor.
 * Returns the floor when the body is missing or malformed.
 */
export function feerateFromEstimate(body: unknown, network: NetworkName): bigint {
  const floor = minFeerateSompiPerGram(network);
  let live = 0n;
  const readRate = (bucket: unknown): bigint => {
    if (typeof bucket !== "object" || bucket === null) return 0n;
    const rate = (bucket as Record<string, unknown>).feerate;
    if (typeof rate !== "number" && typeof rate !== "string") return 0n;
    const n = Number(rate);
    if (!Number.isFinite(n) || n <= 0) return 0n;
    return BigInt(Math.ceil(n));
  };
  if (typeof body === "object" && body !== null) {
    const rec = body as Record<string, unknown>;
    const normal = Array.isArray(rec.normalBuckets) && rec.normalBuckets.length > 0 ? readRate(rec.normalBuckets[0]) : 0n;
    const priority = readRate(rec.priorityBucket);
    live = normal > priority ? normal : priority;
  }
  return live > floor ? live : floor;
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
  /** Sompi per compute-mass gram; defaults to the testnet-10 floor when omitted. */
  feerateSompiPerGram?: bigint;
}): {
  selectedInputs: KaspaRestUtxo[];
  txOutputs: Array<{ amount: bigint; scriptVersion: number; scriptHex: string }>;
  payloadHex: string;
  paymentSumSompi: bigint;
  minerFeeSompi: bigint;
  computeMass: bigint;
  feerateSompiPerGram: bigint;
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

  const feerate = input.feerateSompiPerGram ?? MIN_FEERATE_TESTNET_SOMPI_PER_GRAM;
  if (feerate <= 0n) {
    throw new Error("feerate must be positive");
  }
  const feeFor = (ins: readonly KaspaRestUtxo[], outs: ReadonlyArray<{ scriptVersion: number; scriptHex: string }>): bigint =>
    minerFeeForMass(computeKaspaComputeMass(ins.map(() => ({ sigOpCount: 1 })), outs, payloadBytes.length), feerate);

  // Sort UTXOs largest-first to minimize input count and miner fee
  const sorted = [...input.utxos].sort((a, b) => (b.amount > a.amount ? 1 : b.amount < a.amount ? -1 : 0));
  const selectedInputs: KaspaRestUtxo[] = [];
  let selectedSum = 0n;
  const changeOutput = { amount: 0n, scriptVersion: payerSpk.version, scriptHex: payerSpk.scriptHex };

  for (const utxo of sorted) {
    selectedInputs.push(utxo);
    selectedSum += utxo.amount;
    const feeWithChange = feeFor(selectedInputs, [...txOutputs, changeOutput]);
    if (selectedSum >= paymentSumSompi + feeWithChange + MIN_CHANGE_SOMPI) {
      break;
    }
  }

  if (selectedInputs.length === 0) {
    throw new Error(`No spendable UTXOs found for ${input.payerAddress}`);
  }

  let minerFeeSompi: bigint;
  let changeSompi = 0n;
  const feeWithChange = feeFor(selectedInputs, [...txOutputs, changeOutput]);
  const feeNoChange = feeFor(selectedInputs, txOutputs);
  if (selectedSum >= paymentSumSompi + feeWithChange + MIN_CHANGE_SOMPI) {
    minerFeeSompi = feeWithChange;
    changeSompi = selectedSum - paymentSumSompi - minerFeeSompi;
    txOutputs.push({ ...changeOutput, amount: changeSompi });
  } else if (selectedSum >= paymentSumSompi + feeNoChange) {
    // Leftover below the change minimum is donated to the miner, but never below the required fee.
    minerFeeSompi = selectedSum - paymentSumSompi;
    changeSompi = 0n;
  } else {
    // Try to cover the no-change fee by adding remaining inputs.
    for (const utxo of sorted) {
      if (selectedInputs.includes(utxo)) continue;
      selectedInputs.push(utxo);
      selectedSum += utxo.amount;
      if (selectedSum >= paymentSumSompi + feeFor(selectedInputs, txOutputs)) break;
    }
    const feeNoChange2 = feeFor(selectedInputs, txOutputs);
    if (selectedSum < paymentSumSompi + feeNoChange2) {
      throw new Error(
        `Insufficient UTXO balance: have ${selectedSum} sompi, need at least ${paymentSumSompi + feeNoChange2} sompi (including L1 miner fee)`,
      );
    }
    const feeWithChange2 = feeFor(selectedInputs, [...txOutputs, changeOutput]);
    if (selectedSum >= paymentSumSompi + feeWithChange2 + MIN_CHANGE_SOMPI) {
      minerFeeSompi = feeWithChange2;
      changeSompi = selectedSum - paymentSumSompi - minerFeeSompi;
      txOutputs.push({ ...changeOutput, amount: changeSompi });
    } else {
      minerFeeSompi = selectedSum - paymentSumSompi;
      changeSompi = 0n;
    }
  }

  const computeMass = computeKaspaComputeMass(
    selectedInputs.map(() => ({ sigOpCount: 1 })),
    txOutputs,
    payloadBytes.length,
  );

  return {
    selectedInputs,
    txOutputs,
    payloadHex,
    paymentSumSompi,
    minerFeeSompi,
    computeMass,
    feerateSompiPerGram: feerate,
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

/** Covenant-genesis funding transaction for kasgate-channels-v1 (testnet-10 only).
 *
 * Parity with `packages/buyer-sdk/kasgate_client/channel_chain.py` `build_funding_tx`: output 0 pays `capacity` to the
 * channel P2SH and binds it to a NEW covenant (genesis group authorized by input 0), output 1 is change to the wallet.
 * The fee is `fee_mass * clamped_feerate`, priced on the SIGNED size (every P2PK input carries a 66-byte signature
 * script). Nothing here holds a key: signing goes through an injected `ChannelSigner`.
 *
 * `populateGenesisCovenants` rewrites the outputs but leaves the cached `tx.id` stale (it is computed without the
 * covenant binding). The node hashes the covenant fields, so the txid is the return value of `finalize()`.
 */

import {
  DEFAULT_MAX_NETWORK_FEE_SOMPI,
  DEFAULT_MIN_CHANGE_SOMPI,
  NETWORK_ID_TESTNET,
  P2PK_BUDGET,
} from "./constants.js";
import { clampFeerate, networkFee } from "./channel.js";
import { ChannelProtocolError, ChannelSignerError, ChannelTransactionError, ConfigurationError, InsufficientFundsError } from "./errors.js";

export const MAX_FUNDING_INPUTS = 16;
/** Large value used only to switch the (value dependent) storage mass off when measuring relay mass. */
const HUGE_SOMPI = 10n ** 18n;
const HEX32_RE = /^[0-9a-f]{64}$/;

export interface ScriptPublicKeyLike {
  version: number;
  script: string;
}

export interface ChannelUtxo {
  outpoint: { transactionId: string; index: number };
  amount: bigint;
  scriptPublicKey: ScriptPublicKeyLike;
  blockDaaScore: bigint;
  /** Lowercase covenant id when the output is bound to a covenant, otherwise null. */
  covenantId: string | null;
}

/** The slice of a Kaspa WASM `Transaction` the channel code uses. */
export interface ChannelWasmTransaction {
  readonly id: { toString(): string } | string;
  populateGenesisCovenants(groups: unknown[]): void;
  finalize(): { toString(): string };
  serializeToObject(): SerializedChannelTx;
  serializeToSafeJSON(): string;
}

export interface SerializedChannelTx {
  id?: string;
  version?: number;
  inputs: {
    transactionId: string;
    index: number;
    sequence?: string | number | bigint;
    sigOpCount?: number;
    computeBudget?: number;
    signatureScript: string;
    utxo?: { amount: string | number | bigint; scriptPublicKey: string; blockDaaScore?: string | number | bigint; isCoinbase?: boolean };
  }[];
  outputs: {
    value: string | number | bigint;
    scriptPublicKey: string;
    covenant?: { authorizingInput: number; covenantId: string | { toString(): string } } | null;
  }[];
  lockTime?: string | number | bigint;
  gas?: string | number | bigint;
  subnetworkId?: string;
  payload?: string;
  storageMass?: string | number | bigint;
}

/** The slice of the Kaspa WASM SDK (v2.1.0 or newer) the channel code uses. */
export interface KaspaChannelWasm {
  Transaction: {
    new (args: unknown): ChannelWasmTransaction;
    deserializeFromObject(value: unknown): ChannelWasmTransaction;
    deserializeFromSafeJSON(json: string): ChannelWasmTransaction;
  };
  GenesisCovenantGroup: new (authorizingInput: number, outputs: number[]) => unknown;
  ScriptBuilder: { fromScript(script: string): { createPayToScriptHashScript(): ScriptPublicKeyLike } };
  payToAddressScript(address: string): ScriptPublicKeyLike;
  calculateTransactionMass(networkId: string, tx: ChannelWasmTransaction): bigint;
  PrivateKey: new (secretHex: string) => unknown;
  signTransaction(tx: ChannelWasmTransaction, keys: unknown[], verifySig: boolean): ChannelWasmTransaction;
}

/** Signs a funding transaction. The library never sees a private key: a browser wallet implements this interface. */
export interface ChannelSigner {
  /** 32-byte x-only public key of the funding wallet (also the channel `buyer` key). */
  readonly publicKey: Uint8Array;
  /** `kaspatest:q…` P2PK address of `publicKey`. */
  readonly address: string;
  /** Sign every input (all P2PK, Schnorr, SIGHASH_ALL) and return the signed transaction. */
  signTransaction(tx: ChannelWasmTransaction): ChannelWasmTransaction | Promise<ChannelWasmTransaction>;
}

export interface FundingPlan {
  tx: ChannelWasmTransaction;
  txId: string;
  outputIndex: 0;
  covenantId: string;
  feeSompi: bigint;
  changeSompi: bigint;
  feerate: bigint;
  mass: bigint;
  /** `serializeToSafeJSON()` of the signed transaction, kept for an idempotent rebroadcast. */
  serialized: string;
}

export interface BuildFundingOptions {
  maxNetworkFeeSompi?: bigint;
  minChangeSompi?: bigint;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Parse one wRPC UTXO entry (SDK object or JSON, nested `utxoEntry`/`entry` or flat) into a `ChannelUtxo`. */
export function channelUtxoFromRpc(raw: unknown): ChannelUtxo {
  const json: unknown = JSON.parse(JSON.stringify(raw, (_k, v: unknown) => (typeof v === "bigint" ? v.toString() : v)));
  if (!isRecord(json)) throw new ChannelProtocolError("the Kaspa node returned a malformed UTXO entry");
  const inner = isRecord(json.utxoEntry) ? json.utxoEntry : isRecord(json.entry) ? json.entry : {};
  const e: Record<string, unknown> = { ...json, ...inner };
  const outpoint = e.outpoint;
  if (!isRecord(outpoint)) throw new ChannelProtocolError("the Kaspa node returned a UTXO entry without an outpoint");
  const txId = outpoint.transactionId;
  const index = outpoint.index;
  if (typeof txId !== "string" || !HEX32_RE.test(txId.toLowerCase()) || typeof index !== "number" || !Number.isSafeInteger(index) || index < 0) {
    throw new ChannelProtocolError("the Kaspa node returned a malformed UTXO outpoint");
  }
  const amount = e.amount;
  if ((typeof amount !== "string" && typeof amount !== "number") || !/^[0-9]+$/.test(String(amount))) {
    throw new ChannelProtocolError("the Kaspa node returned a malformed UTXO amount");
  }
  const spk = e.scriptPublicKey;
  let script: ScriptPublicKeyLike | undefined;
  if (typeof spk === "string" && /^[0-9a-fA-F]{4,}$/.test(spk)) {
    script = { version: Number.parseInt(spk.slice(0, 4), 16), script: spk.slice(4).toLowerCase() };
  } else if (isRecord(spk) && typeof spk.script === "string") {
    script = { version: Number(spk.version ?? 0), script: spk.script.toLowerCase() };
  }
  if (script === undefined) throw new ChannelProtocolError("the Kaspa node returned a UTXO entry without a scriptPublicKey");
  const daa = e.blockDaaScore;
  const covenant = e.covenantId;
  return {
    outpoint: { transactionId: txId.toLowerCase(), index },
    amount: BigInt(String(amount)),
    scriptPublicKey: script,
    blockDaaScore: BigInt(typeof daa === "string" || typeof daa === "number" ? daa : 0),
    covenantId: typeof covenant === "string" && covenant !== "" ? covenant.toLowerCase() : null,
  };
}

/** Serialized script public key hex (`u16 BE version || script`). */
export function spkHexOf(spk: ScriptPublicKeyLike): string {
  return spk.version.toString(16).padStart(4, "0") + spk.script.toLowerCase();
}

function compareUtxos(a: ChannelUtxo, b: ChannelUtxo): number {
  if (a.amount !== b.amount) return a.amount > b.amount ? -1 : 1;
  if (a.outpoint.transactionId !== b.outpoint.transactionId) return a.outpoint.transactionId < b.outpoint.transactionId ? -1 : 1;
  return a.outpoint.index - b.outpoint.index;
}

function newTransaction(
  kaspa: KaspaChannelWasm,
  chosen: readonly ChannelUtxo[],
  signatureScript: string,
  outputs: readonly { spk: ScriptPublicKeyLike; value: bigint }[],
  mass: bigint,
): ChannelWasmTransaction {
  return new kaspa.Transaction({
    version: 1,
    inputs: chosen.map((u) => ({
      previousOutpoint: { transactionId: u.outpoint.transactionId, index: u.outpoint.index },
      signatureScript,
      sequence: 0n,
      sigOpCount: 0,
      computeBudget: Number(P2PK_BUDGET),
      utxo: {
        outpoint: { transactionId: u.outpoint.transactionId, index: u.outpoint.index },
        amount: u.amount,
        scriptPublicKey: { version: u.scriptPublicKey.version, script: u.scriptPublicKey.script },
        blockDaaScore: u.blockDaaScore,
        isCoinbase: false,
      },
    })),
    outputs: outputs.map((o) => ({
      value: o.value,
      scriptPublicKey: { version: o.spk.version, script: o.spk.script },
    })),
    lockTime: 0n,
    subnetworkId: "00".repeat(20),
    gas: 0n,
    payload: "",
    mass,
  });
}

function measureMass(kaspa: KaspaChannelWasm, tx: ChannelWasmTransaction): bigint {
  return BigInt(kaspa.calculateTransactionMass(NETWORK_ID_TESTNET, tx));
}

/**
 * The mass the mempool's minimum-relay rule prices: `max(compute, ceil(transient / 2))` with the compute mass
 * INCLUDING 100 grams per compute-budget unit and the storage mass EXCLUDED (rusty-kaspa #1004). The SDK's
 * `calculateTransactionMass` returns the max of all components and omits the budget, so the storage mass is switched
 * off by measuring a copy with huge input and output values, then the budget is added.
 */
export function relayMass(kaspa: KaspaChannelWasm, tx: ChannelWasmTransaction): bigint {
  const data = tx.serializeToObject();
  let budget = 0n;
  for (const input of data.inputs) {
    if (input.utxo !== undefined) input.utxo.amount = HUGE_SOMPI;
    budget += BigInt(input.computeBudget ?? 0);
  }
  for (const output of data.outputs) output.value = HUGE_SOMPI / 10n;
  const measured = measureMass(kaspa, kaspa.Transaction.deserializeFromObject(data));
  return measured + 100n * budget;
}

/** Spendable wallet entries, largest first (ties by outpoint), covenant outputs excluded, at most 16. */
export function selectFundingCandidates(entries: readonly ChannelUtxo[]): ChannelUtxo[] {
  return entries
    .filter((e) => e.covenantId === null)
    .sort(compareUtxos)
    .slice(0, MAX_FUNDING_INPUTS);
}

function scalar(value: unknown): string {
  if (value === undefined || value === null) return "";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

function covenantOf(output: SerializedChannelTx["outputs"][number]): string {
  const c = output.covenant;
  if (c === undefined || c === null) return "none";
  return `${scalar(c.authorizingInput)}:${String(c.covenantId).toLowerCase()}`;
}

/** Exact SIGHASH_ALL Schnorr signature script: push-65 (0x41), 64-byte signature, 0x01. */
const SCHNORR_SIGHASH_ALL_SCRIPT_RE = /^41[0-9a-f]{128}01$/;

/**
 * The signer is injected (a browser wallet, a hardware device, a remote service), so its answer is untrusted: the
 * signed transaction must equal the one that was built in EVERYTHING except the signature scripts, and each signature
 * script must be exactly `0x41 || 64-byte Schnorr signature || 0x01` (SIGHASH_ALL). Otherwise a signer could re-price
 * the change into a miner fee, redirect an output or sign with another sighash. Nothing is stored or broadcast before
 * this passes. Throws `ChannelSignerError`.
 */
export function assertSignedMatchesBuilt(built: SerializedChannelTx, signed: SerializedChannelTx): void {
  const fail = (what: string): never => {
    throw new ChannelSignerError(`the signer returned a funding transaction that differs from the built one (${what}); nothing was stored or broadcast`);
  };
  for (const field of ["version", "lockTime", "gas", "subnetworkId", "payload"] as const) {
    if (scalar(built[field]).toLowerCase() !== scalar(signed[field]).toLowerCase()) fail(field);
  }
  if (built.inputs.length !== signed.inputs.length) fail("input count");
  if (built.outputs.length !== signed.outputs.length) fail("output count");
  built.inputs.forEach((a, i) => {
    const b = signed.inputs[i];
    if (b === undefined) return fail(`input ${i}`);
    if (a.transactionId.toLowerCase() !== b.transactionId.toLowerCase() || a.index !== b.index) fail(`input ${i} outpoint`);
    if (scalar(a.sequence) !== scalar(b.sequence)) fail(`input ${i} sequence`);
    if (scalar(a.sigOpCount) !== scalar(b.sigOpCount)) fail(`input ${i} sigOpCount`);
    if (scalar(a.computeBudget) !== scalar(b.computeBudget)) fail(`input ${i} computeBudget`);
    if (!SCHNORR_SIGHASH_ALL_SCRIPT_RE.test(b.signatureScript.toLowerCase())) {
      fail(`input ${i} signature script is not 0x41 || 64-byte signature || 0x01 (SIGHASH_ALL)`);
    }
  });
  built.outputs.forEach((a, i) => {
    const b = signed.outputs[i];
    if (b === undefined) return fail(`output ${i}`);
    if (scalar(a.value) !== scalar(b.value)) fail(`output ${i} value`);
    if (scalar(a.scriptPublicKey).toLowerCase() !== scalar(b.scriptPublicKey).toLowerCase()) fail(`output ${i} script`);
    if (covenantOf(a) !== covenantOf(b)) fail(`output ${i} covenant binding`);
  });
}

/** Build, sign and finalize the funding transaction. Throws `InsufficientFundsError` or `ChannelTransactionError`. */
export async function buildFundingTx(
  kaspa: KaspaChannelWasm,
  walletEntries: readonly ChannelUtxo[],
  signer: ChannelSigner,
  channelRedeemP2sh: ScriptPublicKeyLike,
  capacitySompi: bigint,
  feerate: bigint,
  options: BuildFundingOptions = {},
): Promise<FundingPlan> {
  const maxFee = options.maxNetworkFeeSompi ?? DEFAULT_MAX_NETWORK_FEE_SOMPI;
  const minChange = options.minChangeSompi ?? DEFAULT_MIN_CHANGE_SOMPI;
  if (typeof capacitySompi !== "bigint" || capacitySompi <= 0n) {
    throw new ConfigurationError("capacity_sompi must be a positive bigint");
  }
  const walletSpk = kaspa.payToAddressScript(signer.address);
  const entries = selectFundingCandidates(walletEntries);
  let total = 0n;
  let lastFee = 0n;
  for (let count = 1; count <= entries.length; count += 1) {
    const chosen = entries.slice(0, count);
    total = chosen.reduce((sum, e) => sum + e.amount, 0n);
    if (total < capacitySompi + minChange) continue;
    const budget = P2PK_BUDGET * BigInt(count);
    let fee = 0n;
    let mass = 0n;
    let rate = 0n;
    for (let round = 0; round < 4; round += 1) {
      // measure the SIGNED size: every P2PK input carries a 66-byte signature script (zero-filled stand-in)
      const probe = newTransaction(kaspa, chosen, "00".repeat(66), [
        { spk: channelRedeemP2sh, value: capacitySompi },
        { spk: walletSpk, value: total - capacitySompi - fee },
      ], 0n);
      probe.populateGenesisCovenants([new kaspa.GenesisCovenantGroup(0, [0])]);
      mass = measureMass(kaspa, probe);
      rate = clampFeerate(feerate, mass, budget, maxFee, relayMass(kaspa, probe));
      const next = networkFee(mass, rate, budget);
      if (next === fee) break;
      fee = next;
    }
    lastFee = fee;
    if (fee > maxFee) {
      throw new ChannelTransactionError(`network fee ${fee} exceeds max_network_fee_sompi ${maxFee}`);
    }
    const change = total - capacitySompi - fee;
    if (change < minChange) continue;
    const final = newTransaction(kaspa, chosen, "", [
      { spk: channelRedeemP2sh, value: capacitySompi },
      { spk: walletSpk, value: change },
    ], mass);
    final.populateGenesisCovenants([new kaspa.GenesisCovenantGroup(0, [0])]);
    // Deep-clone: WASM `serializeToObject()` can return a cached object the signer may alias and mutate.
    const unsigned = structuredClone(final.serializeToObject());
    const signed = await signer.signTransaction(final);
    // The signer's object is untrusted: serializeToObject(), finalize() and serializeToSafeJSON() could disagree.
    // Re-parse the exact bytes that will be stored and broadcast, and check, hash and return only that canonical copy.
    const serialized = signed.serializeToSafeJSON();
    let canonical: ChannelWasmTransaction;
    try {
      canonical = kaspa.Transaction.deserializeFromSafeJSON(serialized);
    } catch (cause) {
      throw new ChannelSignerError("the signer returned a funding transaction that could not be re-parsed; nothing was stored or broadcast", { cause });
    }
    const canonicalObj = canonical.serializeToObject();
    assertSignedMatchesBuilt(unsigned, canonicalObj);
    const txId = canonical.finalize().toString();
    if (String(canonical.id) !== txId) {
      throw new ChannelTransactionError("funding transaction id is not stable after finalize");
    }
    // Re-serialize the canonical copy AFTER finalize so the stored/broadcast bytes carry the finalized id (the signer
    // may have serialized before finalizing; its object is never read again).
    const finalized = canonical.serializeToSafeJSON();
    const covenant = canonicalObj.outputs[0]?.covenant;
    const covenantId = covenant === undefined || covenant === null ? "" : String(covenant.covenantId).toLowerCase();
    if (!HEX32_RE.test(covenantId)) {
      throw new ChannelTransactionError("funding transaction carries no covenant binding");
    }
    return { tx: canonical, txId, outputIndex: 0, covenantId, feeSompi: fee, changeSompi: change, feerate: rate, mass, serialized: finalized };
  }
  throw new InsufficientFundsError(
    `wallet cannot fund a ${capacitySompi}-sompi channel (needs capacity + fee ${lastFee} + ${minChange} change; ` +
      `have ${total} in the ${entries.length} largest UTXOs)`,
  );
}

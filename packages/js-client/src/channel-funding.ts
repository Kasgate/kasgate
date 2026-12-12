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
  CHANNEL_ZERO_COVENANT_ID,
  DEFAULT_MAX_NETWORK_FEE_SOMPI,
  DEFAULT_MIN_CHANGE_SOMPI,
  NETWORK_ID_TESTNET,
  P2PK_BUDGET,
} from "./constants.js";
import { blake2b } from "@noble/hashes/blake2.js";
import { bytesToHex, hexToBytes } from "@noble/hashes/utils.js";
import { schnorr } from "@noble/curves/secp256k1.js";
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
  /**
   * BIP-340 Schnorr signature (64 bytes) of the 32-byte `digest` itself (no further hashing) with the private key of
   * `publicKey`. Used for the `buyer_sig` of `POST /v1/channels`: the registration is signed with the channel's buyer key.
   * The SDK verifies the signature against `publicKey` before it sends anything.
   */
  signChannelOpenDigest(digest: Uint8Array): Uint8Array | Promise<Uint8Array>;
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
  // Mass parameters are identical on testnet-10 and mainnet (same as Python `channel_chain._network_id`).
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
  for (const field of ["version", "lockTime", "gas", "subnetworkId", "payload", "storageMass"] as const) {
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
    if (utxoOf(a) !== utxoOf(b)) fail(`input ${i} UTXO metadata`);
  });
  built.outputs.forEach((a, i) => {
    const b = signed.outputs[i];
    if (b === undefined) return fail(`output ${i}`);
    if (scalar(a.value) !== scalar(b.value)) fail(`output ${i} value`);
    if (scalar(a.scriptPublicKey).toLowerCase() !== scalar(b.scriptPublicKey).toLowerCase()) fail(`output ${i} script`);
    if (covenantOf(a) !== covenantOf(b)) fail(`output ${i} covenant binding`);
  });
}

/** Canonical text of an input's attached UTXO entry (absent = "none"). The sighash commits to its amount and script. */
function utxoOf(input: SerializedChannelTx["inputs"][number]): string {
  const u = input.utxo as (SerializedChannelTx["inputs"][number]["utxo"] & { outpoint?: { transactionId?: string; index?: number } }) | undefined;
  if (u === undefined) return "none";
  const op = u.outpoint === undefined ? "" : `${String(u.outpoint.transactionId ?? "").toLowerCase()}:${scalar(u.outpoint.index)}`;
  return [op, scalar(u.amount), scalar(u.scriptPublicKey).toLowerCase(), scalar(u.blockDaaScore), scalar(u.isCoinbase)].join("|");
}

const SIGNING_KEY = new TextEncoder().encode("TransactionSigningHash");
const ZERO_HASH = new Uint8Array(32);
const SIGHASH_ALL = 1;

class SigningHasher {
  readonly #parts: Uint8Array[] = [];
  update(data: Uint8Array): this {
    this.#parts.push(data);
    return this;
  }
  /** Little-endian fixed-width unsigned integer (kaspa `write_u16/u32/u64`). */
  le(value: bigint | number, bytes: number): this {
    const out = new Uint8Array(bytes);
    let v = BigInt(value);
    for (let i = 0; i < bytes; i += 1) {
      out[i] = Number(v & 0xffn);
      v >>= 8n;
    }
    return this.update(out);
  }
  /** kaspa `write_var_bytes`: u64 LE length then the bytes. */
  varBytes(data: Uint8Array): this {
    return this.le(data.length, 8).update(data);
  }
  finalize(): Uint8Array {
    const total = this.#parts.reduce((n, p) => n + p.length, 0);
    const all = new Uint8Array(total);
    let offset = 0;
    for (const p of this.#parts) {
      all.set(p, offset);
      offset += p.length;
    }
    return blake2b(all, { dkLen: 32, key: SIGNING_KEY });
  }
}

function splitSpk(spk: string): { version: number; script: Uint8Array } {
  return { version: Number.parseInt(spk.slice(0, 4), 16), script: hexToBytes(spk.slice(4)) };
}

function hashSpk(h: SigningHasher, spk: string): void {
  const { version, script } = splitSpk(spk.toLowerCase());
  h.le(version, 2).varBytes(script);
}

function hashOutpoint(h: SigningHasher, input: SerializedChannelTx["inputs"][number]): void {
  h.update(hexToBytes(input.transactionId.toLowerCase())).le(input.index, 4);
}

function hashOutput(h: SigningHasher, output: SerializedChannelTx["outputs"][number], version: number): void {
  h.le(BigInt(String(output.value)), 8);
  hashSpk(h, String(output.scriptPublicKey));
  if (version >= 1) {
    const c = output.covenant;
    h.update(Uint8Array.of(c === undefined || c === null ? 0 : 1));
    if (c !== undefined && c !== null) h.le(c.authorizingInput, 2).update(hexToBytes(String(c.covenantId).toLowerCase()));
  }
}

/**
 * Kaspa Schnorr signature hash (SIGHASH_ALL) of one input, as rusty-kaspa v2.1.0 `calc_schnorr_signature_hash`
 * computes it (verified against the Python SDK's `compute_sighash`). Returns undefined if the input has no UTXO entry.
 */
export function schnorrSighashAll(tx: SerializedChannelTx, inputIndex: number): Uint8Array | undefined {
  const version = Number(tx.version ?? 0);
  const input = tx.inputs[inputIndex];
  if (input === undefined || input.utxo === undefined) return undefined;
  const prev = new SigningHasher();
  for (const i of tx.inputs) hashOutpoint(prev, i);
  const seq = new SigningHasher();
  for (const i of tx.inputs) seq.le(BigInt(String(i.sequence ?? 0)), 8);
  const outs = new SigningHasher();
  for (const o of tx.outputs) hashOutput(outs, o, version);
  const payload = tx.payload ?? "";
  let payloadHash: Uint8Array = ZERO_HASH;
  if (!(tx.subnetworkId ?? "00".repeat(20)) .match(/^(00)+$/) || payload !== "") {
    payloadHash = new SigningHasher().varBytes(hexToBytes(payload)).finalize();
  }
  const h = new SigningHasher();
  h.le(version, 2).update(prev.finalize()).update(seq.finalize());
  if (version < 1) {
    const sigops = new SigningHasher();
    for (const i of tx.inputs) sigops.le(i.sigOpCount ?? 0, 1);
    h.update(sigops.finalize());
  }
  hashOutpoint(h, input);
  hashSpk(h, String(input.utxo.scriptPublicKey));
  h.le(BigInt(String(input.utxo.amount)), 8).le(BigInt(String(input.sequence ?? 0)), 8);
  if (version < 1) h.le(input.sigOpCount ?? 0, 1);
  h.update(outs.finalize()).le(BigInt(String(tx.lockTime ?? 0)), 8).update(hexToBytes(tx.subnetworkId ?? "00".repeat(20))).le(BigInt(String(tx.gas ?? 0)), 8);
  h.update(payloadHash).update(Uint8Array.of(SIGHASH_ALL));
  return h.finalize();
}

/** x-only key of a P2PK Schnorr script public key (`0000 20 <32-byte key> ac`), else undefined. */
function p2pkKeyOf(spk: string): Uint8Array | undefined {
  const m = /^000020([0-9a-f]{64})ac$/.exec(spk.toLowerCase());
  return m === null ? undefined : hexToBytes(m[1] as string);
}

/**
 * Verify every input's Schnorr signature against its SIGHASH_ALL digest and the x-only key in the input UTXO's P2PK
 * script. A well-formed but invalid signature (e.g. `41 || ab*64 || 01`) is rejected here, before store and broadcast.
 */
export function assertInputSignaturesValid(tx: SerializedChannelTx): void {
  tx.inputs.forEach((input, i) => {
    const fail = (why: string): never => {
      throw new ChannelSignerError(`input ${i} of the signed funding transaction ${why}; nothing was stored or broadcast`);
    };
    const script = input.signatureScript.toLowerCase();
    if (!SCHNORR_SIGHASH_ALL_SCRIPT_RE.test(script)) fail("does not carry a 0x41 || 64-byte signature || 0x01 script");
    const key = input.utxo === undefined ? undefined : p2pkKeyOf(String(input.utxo.scriptPublicKey));
    if (key === undefined) fail("does not spend a P2PK Schnorr output");
    const digest = schnorrSighashAll(tx, i);
    if (digest === undefined) fail("has no UTXO entry to verify against");
    let ok = false;
    try {
      ok = schnorr.verify(hexToBytes(script.slice(2, 130)), digest as Uint8Array, key as Uint8Array);
    } catch {
      ok = false;
    }
    if (!ok) fail("has an invalid Schnorr signature");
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
    let serialized: string;
    try {
      serialized = signed.serializeToSafeJSON();
    } catch (cause) {
      throw new ChannelSignerError("the signer returned a funding transaction whose bytes could not be serialized; nothing was stored or broadcast", { cause });
    }
    let canonical: ChannelWasmTransaction;
    try {
      canonical = kaspa.Transaction.deserializeFromSafeJSON(serialized);
    } catch (cause) {
      throw new ChannelSignerError("the signer returned a funding transaction that could not be re-parsed; nothing was stored or broadcast", { cause });
    }
    const canonicalObj = canonical.serializeToObject();
    assertSignedMatchesBuilt(unsigned, canonicalObj);
    assertInputSignaturesValid(canonicalObj);
    const txId = canonical.finalize().toString();
    if (String(canonical.id) !== txId) {
      throw new ChannelTransactionError("funding transaction id is not stable after finalize");
    }
    // Re-serialize the canonical copy AFTER finalize so the stored/broadcast bytes carry the finalized id (the signer
    // may have serialized before finalizing; its object is never read again).
    const finalized = canonical.serializeToSafeJSON();
    const covenant = canonicalObj.outputs[0]?.covenant;
    const covenantId = covenant === undefined || covenant === null ? "" : String(covenant.covenantId).toLowerCase();
    if (!HEX32_RE.test(covenantId) || covenantId === CHANNEL_ZERO_COVENANT_ID) {
      throw new ChannelTransactionError("funding transaction carries no (or an all-zero) covenant binding");
    }
    return { tx: canonical, txId, outputIndex: 0, covenantId, feeSompi: fee, changeSompi: change, feerate: rate, mass, serialized: finalized };
  }
  throw new InsufficientFundsError(
    `wallet cannot fund a ${capacitySompi}-sompi channel (needs capacity + fee ${lastFee} + ${minChange} change; ` +
      `have ${total} in the ${entries.length} largest UTXOs)`,
  );
}

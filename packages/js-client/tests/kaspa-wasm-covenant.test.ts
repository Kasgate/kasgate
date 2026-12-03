/**
 * Loads the official rusty-kaspa 2.1.0 Node WASM SDK and proves genesis-covenant parity.
 * CI sets KASPA_WASM_PATH to the unzipped nodejs/kaspa folder. Locally the suite skips this file
 * when the path is unset; on GitHub Actions a missing path fails the job.
 */
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { hexToBytes, bytesToHex } from "@noble/hashes/utils.js";
import { describe, expect, it } from "vitest";
import { p2shScriptPublicKeyHex, renderChannelRedeem } from "../src/index.js";
import { loadKaspa } from "../src/kaspa.js";

type OpenVector = {
  buyer: string;
  seller: string;
  treasury_spk: string;
  network: number;
  timeout_daa: number;
  max_miner_fee: number;
  redeem: string;
  p2sh_spk: string;
  p2sh_address: string;
  capacity: number;
  change: number;
  owner_spk: string;
  outpoint_txid: string;
  outpoint_index: number;
  expected_covenant_id: string;
  expected_txid: string;
  expected_finalize: string;
};

const FIXTURE = new URL("../../../tests/fixtures/channel-script/open_vectors.json", import.meta.url);
const VECTORS = JSON.parse(readFileSync(FIXTURE, "utf8")) as OpenVector[];

const wasmPath = process.env.KASPA_WASM_PATH?.trim();
const onCI = process.env.GITHUB_ACTIONS === "true";

interface WasmHash {
  toString(): string;
}
interface WasmScriptPublicKey {
  version: number;
  script: string;
}
interface WasmTransaction {
  readonly id: WasmHash;
  outputs: { covenant?: { covenantId?: WasmHash } }[];
  populateGenesisCovenants(groups: unknown[]): void;
  finalize(): WasmHash;
  serializeToObject(): { outputs: { covenant?: { covenantId?: string | WasmHash } }[] };
}
interface KaspaCovenantModule {
  Transaction: new (args: unknown) => WasmTransaction;
  GenesisCovenantGroup: new (inputIndex: number, outputIndexes: number[]) => unknown;
  ScriptBuilder: { fromScript(script: string | Uint8Array): { createPayToScriptHashScript(): WasmScriptPublicKey } };
  covenantId: (outpoint: unknown, authOutputs: unknown[]) => WasmHash;
  TransactionOutpoint: new (txid: unknown, index: number) => unknown;
  Hash: new (hex: string) => unknown;
}

function spkHex(hex: string): { version: number; script: string } {
  return { version: Number.parseInt(hex.slice(0, 4), 16), script: hex.slice(4) };
}

function loadCovenantModule(): KaspaCovenantModule {
  if (wasmPath === undefined || wasmPath === "") {
    throw new Error("KASPA_WASM_PATH is not set");
  }
  const require = createRequire(import.meta.url);
  return require(resolve(wasmPath, "kaspa.js")) as KaspaCovenantModule;
}

describe.skipIf(wasmPath === undefined && !onCI)("kaspa-wasm 2.1.0 genesis covenants", () => {
  if (onCI && (wasmPath === undefined || wasmPath === "")) {
    throw new Error("CI must set KASPA_WASM_PATH to the official kaspa-wasm32-sdk v2.1.0 nodejs/kaspa folder");
  }

  it("loads the Node build and exposes covenantId, populateGenesisCovenants and finalize", async () => {
    const kaspa = loadCovenantModule();
    expect(typeof kaspa.covenantId).toBe("function");
    expect(typeof kaspa.Transaction).toBe("function");
    expect(typeof kaspa.GenesisCovenantGroup).toBe("function");
    const proto = kaspa.Transaction.prototype as { populateGenesisCovenants?: unknown; finalize?: unknown };
    expect(typeof proto.populateGenesisCovenants).toBe("function");
    expect(typeof proto.finalize).toBe("function");

    const viaLoader = await loadKaspa();
    expect(viaLoader.PrivateKey).toBeTypeOf("function");
    // The payment typings are a slice of the same module; the ESM import must resolve.
    const esm = (await import(pathToFileURL(resolve(wasmPath!, "kaspa.js")).href)) as { default?: unknown };
    expect(esm.default ?? esm).toBeTruthy();
  });

  it("matches Python covenantId and finalized txid on one smoke vector", () => {
    const v = VECTORS[0];
    expect(v).toBeDefined();
    expect(buildOpen(loadCovenantModule(), v!)).toEqual({
      redeem: v!.redeem,
      p2sh: v!.p2sh_spk,
      covenantId: v!.expected_covenant_id,
      staleTxid: v!.expected_txid,
      finalize: v!.expected_finalize,
      standalone: v!.expected_covenant_id,
    });
  });

  it("matches Python covenantId and finalized txid on all 200 offline open-tx vectors", () => {
    expect(VECTORS).toHaveLength(200);
    const kaspa = loadCovenantModule();
    for (const v of VECTORS) {
      expect(v.network).toBe(0x02);
      expect(v.p2sh_address.startsWith("kaspatest:")).toBe(true);
      const got = buildOpen(kaspa, v);
      expect(got.redeem, "redeem").toBe(v.redeem);
      expect(got.p2sh, "p2sh").toBe(v.p2sh_spk);
      expect(got.covenantId, "covenantId").toBe(v.expected_covenant_id);
      expect(got.finalize, "finalize txid").toBe(v.expected_finalize);
      expect(got.staleTxid, "stale pre-finalize tx.id").toBe(v.expected_txid);
      expect(got.finalize).not.toBe(got.staleTxid);
      expect(got.standalone, "standalone covenantId()").toBe(v.expected_covenant_id);
    }
  }, 30_000);
});

function buildOpen(kaspa: KaspaCovenantModule, v: OpenVector) {
  const redeem = bytesToHex(
    renderChannelRedeem({
      buyer: hexToBytes(v.buyer),
      seller: hexToBytes(v.seller),
      treasurySpk: hexToBytes(v.treasury_spk),
      network: v.network,
      timeoutDaa: BigInt(v.timeout_daa),
      maxMinerFee: BigInt(v.max_miner_fee),
    }),
  );
  const p2sh = kaspa.ScriptBuilder.fromScript(redeem).createPayToScriptHashScript();
  const p2shHex = p2sh.version.toString(16).padStart(4, "0") + p2sh.script;
  const mk = () =>
    new kaspa.Transaction({
      version: 1,
      inputs: [
        {
          previousOutpoint: { transactionId: v.outpoint_txid, index: v.outpoint_index },
          signatureScript: "",
          sequence: 0n,
          sigOpCount: 0,
          computeBudget: 10,
          utxo: {
            outpoint: { transactionId: v.outpoint_txid, index: v.outpoint_index },
            amount: BigInt(v.capacity + v.change + 100_000),
            scriptPublicKey: spkHex(v.owner_spk),
            blockDaaScore: 1n,
            isCoinbase: false,
          },
        },
      ],
      outputs: [
        { value: BigInt(v.capacity), scriptPublicKey: spkHex(p2shHex) },
        { value: BigInt(v.change), scriptPublicKey: spkHex(v.owner_spk) },
      ],
      lockTime: 0n,
      subnetworkId: "00".repeat(20),
      gas: 0n,
      payload: "",
      mass: 0n,
    });
  const tx = mk();
  tx.populateGenesisCovenants([new kaspa.GenesisCovenantGroup(0, [0])]);
  const staleTxid = tx.id.toString();
  const finalize = tx.finalize().toString();
  const rawCov = tx.serializeToObject().outputs[0]?.covenant?.covenantId;
  const covenantId = typeof rawCov === "string" ? rawCov : (rawCov?.toString() ?? "");
  const bare = mk();
  const standalone = kaspa
    .covenantId(new kaspa.TransactionOutpoint(new kaspa.Hash(v.outpoint_txid), v.outpoint_index), [
      { index: 0, output: bare.outputs[0] },
    ])
    .toString();
  if (p2shScriptPublicKeyHex(hexToBytes(redeem)) !== p2shHex) {
    throw new Error("P2SH script public key mismatch between noble blake2b and the WASM ScriptBuilder");
  }
  return { redeem, p2sh: p2shHex, covenantId, staleTxid, finalize, standalone };
}

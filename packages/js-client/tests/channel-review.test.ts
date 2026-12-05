/**
 * PR #70 review fixes (M1 signer output check, M2 abandon, L1 already-known submit, L5 store lock, nits).
 * Needs the official kaspa-wasm 2.1.0 (KASPA_WASM_PATH); skips locally without it, fails on GitHub Actions. Offline, no funds.
 */
import { describe, expect, it } from "vitest";
import {
  ChannelBuyer,
  ChannelSignerError,
  type ChannelSigner,
  createKeySigner,
} from "../src/index.js";
import type { SerializedChannelTx } from "../src/channel-funding.js";
import {
  FakeChain,
  FakeGateway,
  LoggingStore,
  SLUG,
  VECTOR,
  type VectorCase,
  loadWasm,
  onCI,
  walletEntries,
  walletKey,
  wasmPath,
} from "./channel-helpers.js";

const FIRST = VECTOR.cases[0] as VectorCase;
const MULTI = VECTOR.cases[1] as VectorCase;
const CAPACITY = 600_000_000n;

type Kaspa = ReturnType<typeof loadWasm>;
type Tamper = (data: SerializedChannelTx, phase: "before" | "after") => void;

/** A signer that edits the transaction before and/or after the honest signature (re-deserializing it each time). */
function tamperingSigner(kaspa: Kaspa, tamper: Tamper): ChannelSigner {
  const base = createKeySigner(kaspa, walletKey());
  return {
    publicKey: base.publicKey,
    address: base.address,
    async signTransaction(tx) {
      const before = tx.serializeToObject();
      tamper(before, "before");
      const signed = await base.signTransaction(kaspa.Transaction.deserializeFromObject(before));
      const after = signed.serializeToObject();
      tamper(after, "after");
      // Return the snapshot as-is: Transaction.deserializeFromObject rebinds each input to its
      // UTXO outpoint, which would hide an outpoint swap from the post-sign check.
      return {
        id: signed.id,
        populateGenesisCovenants: (groups: unknown[]) => signed.populateGenesisCovenants(groups),
        finalize: () => signed.finalize(),
        serializeToObject: () => after,
        serializeToSafeJSON: () => signed.serializeToSafeJSON(),
      };
    },
  };
}

function rig(opts: { signer?: (k: Kaspa) => ChannelSigner; vector?: VectorCase; store?: LoggingStore; chain?: FakeChain } = {}) {
  const kaspa = loadWasm();
  const vector = opts.vector ?? FIRST;
  const chain = opts.chain ?? new FakeChain(kaspa, walletEntries(vector.entries), BigInt(vector.feerate));
  const gateway = new FakeGateway();
  gateway.channelId = vector.expected.covenant_id;
  const store = opts.store ?? new LoggingStore();
  const sleeps: number[] = [];
  const buyer = new ChannelBuyer({
    gatewayUrl: "https://gateway.example",
    signer: opts.signer ? opts.signer(kaspa) : createKeySigner(kaspa, walletKey()),
    chain,
    store,
    maxCapacitySompi: 5_000_000_000n,
    kaspa,
    fetch: gateway.fetch,
    sleep: (ms) => {
      sleeps.push(ms);
      return Promise.resolve();
    },
  });
  return { kaspa, chain, gateway, store, buyer, sleeps, vector };
}

describe.skipIf(wasmPath === undefined && !onCI)("PR #70 review fixes", () => {
  describe("M1: the signer's answer is verified before anything is stored or broadcast", () => {
    const cases: [string, Tamper, RegExp][] = [
      [
        "a signer that cuts the change by 1 KAS (the KAS silently becomes fee)",
        (d, phase) => {
          if (phase === "before") d.outputs[1]!.value = BigInt(String(d.outputs[1]!.value)) - 100_000_000n;
        },
        /output 1 value/,
      ],
      [
        "a modified output 0 amount",
        (d, phase) => {
          if (phase === "before") d.outputs[0]!.value = BigInt(String(d.outputs[0]!.value)) + 1n;
        },
        /output 0 value/,
      ],
      [
        "a redirected output 0 script",
        (d, phase) => {
          if (phase === "before") d.outputs[0]!.scriptPublicKey = d.outputs[1]!.scriptPublicKey;
        },
        /output 0 script/,
      ],
      [
        "a dropped covenant binding on output 0",
        (d, phase) => {
          if (phase === "before") d.outputs[0]!.covenant = null;
        },
        /output 0 covenant binding/,
      ],
      [
        "an extra output",
        (d, phase) => {
          if (phase === "before") d.outputs.push({ value: 1_000n, scriptPublicKey: d.outputs[1]!.scriptPublicKey });
        },
        /output count/,
      ],
      [
        "a swapped input outpoint",
        (d, phase) => {
          // After signing: the WASM signer rebinds an input to its UTXO outpoint, so this must be applied to the returned tx.
          if (phase === "after") d.inputs[0]!.transactionId = "cd".repeat(32);
        },
        /input 0 outpoint/,
      ],
      [
        "a changed input sequence",
        (d, phase) => {
          if (phase === "before") d.inputs[0]!.sequence = 1n;
        },
        /sequence/,
      ],
      [
        "a changed sigOpCount",
        (d, phase) => {
          if (phase === "before") d.inputs[0]!.sigOpCount = 1;
        },
        /sigOpCount/,
      ],
      [
        "a changed lock time",
        (d, phase) => {
          if (phase === "before") d.lockTime = 7n;
        },
        /lockTime/,
      ],
      [
        "a payload",
        (d, phase) => {
          if (phase === "before") d.payload = "00ff";
        },
        /payload/,
      ],
      [
        "a changed gas",
        (d, phase) => {
          if (phase === "before") d.gas = 1n;
        },
        /gas/,
      ],
      [
        "a changed subnetwork",
        (d, phase) => {
          if (phase === "before") d.subnetworkId = "01" + "00".repeat(19);
        },
        /subnetworkId/,
      ],
      [
        "a wrong sighash byte",
        (d, phase) => {
          if (phase === "after") d.inputs[0]!.signatureScript = d.inputs[0]!.signatureScript.slice(0, -2) + "02";
        },
        /SIGHASH_ALL/,
      ],
      [
        "a signature script that is too short",
        (d, phase) => {
          if (phase === "after") d.inputs[0]!.signatureScript = d.inputs[0]!.signatureScript.slice(0, -4) + "01";
        },
        /SIGHASH_ALL/,
      ],
      [
        "a signature script that is too long",
        (d, phase) => {
          if (phase === "after") d.inputs[0]!.signatureScript += "00";
        },
        /SIGHASH_ALL/,
      ],
      [
        "an unsigned input",
        (d, phase) => {
          if (phase === "after") d.inputs[0]!.signatureScript = "";
        },
        /SIGHASH_ALL/,
      ],
    ];
    for (const [name, tamper, pattern] of cases) {
      it(`rejects ${name}: nothing saved, nothing submitted`, async () => {
        const r = rig({ signer: (k) => tamperingSigner(k, tamper) });
        const error = await r.buyer.open(SLUG, CAPACITY).catch((e: unknown) => e);
        expect(error).toBeInstanceOf(ChannelSignerError);
        expect((error as Error).message).toMatch(pattern);
        expect(r.store.log).toEqual([]);
        expect(await r.store.list()).toEqual([]);
        expect(r.chain.submits).toEqual([]);
        expect(r.gateway.posted).toEqual([]);
      });
    }

    it("rejects a reordered input list on a multi-UTXO funding transaction", async () => {
      const r = rig({
        vector: MULTI,
        signer: (k) => tamperingSigner(k, (d, phase) => {
          if (phase === "before") d.inputs.reverse();
        }),
      });
      await expect(r.buyer.open(SLUG, BigInt(MULTI.capacity_sompi))).rejects.toBeInstanceOf(ChannelSignerError);
      expect(r.chain.submits).toEqual([]);
      expect(await r.store.list()).toEqual([]);
    });

    it("an in-place mutation by the signer is caught too (the built transaction is snapshotted first)", async () => {
      const r = rig({
        signer: (k) => {
          const base = createKeySigner(k, walletKey());
          return {
            publicKey: base.publicKey,
            address: base.address,
            signTransaction(tx) {
              (tx as unknown as { lockTime: bigint }).lockTime = 9n;
              return base.signTransaction(tx);
            },
          };
        },
      });
      await expect(r.buyer.open(SLUG, CAPACITY)).rejects.toBeInstanceOf(ChannelSignerError);
      expect(r.chain.submits).toEqual([]);
      expect(r.store.log).toEqual([]);
    });

    it("an honest signer still produces the Python-parity transaction", async () => {
      const r = rig();
      const record = await r.buyer.open(SLUG, CAPACITY);
      expect(record).toMatchObject({ status: "open", funding_txid: FIRST.expected.txid });
    });
  });
});


/**
 * PR #70 review fixes (M1 signer output check, M2 abandon, L1 already-known submit, L5 store lock, nits).
 * Needs the official kaspa-wasm 2.1.0 (KASPA_WASM_PATH); skips locally without it, fails on GitHub Actions. Offline, no funds.
 */
import { describe, expect, it } from "vitest";
import {
  type AbandonEvidence,
  type AbandonEvidenceQuery,
  ChannelBuyer,
  ChannelSignerError,
  ChannelStateError,
  ChannelProtocolError,
  isAlreadyKnownSubmitError,
  withStoreLock,
  MemoryChannelStore,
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
    signChannelOpenDigest: (digest) => base.signChannelOpenDigest(digest),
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
        // The bytes that are stored and broadcast are the tampered snapshot, so the post-sign checks still see it.
        serializeToSafeJSON: () => JSON.stringify(after, (_k, v: unknown) => (typeof v === "bigint" ? v.toString() : v)),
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
      [
        "a well-formed but bogus signature (41 || ab*64 || 01)",
        (d, phase) => {
          if (phase === "after") d.inputs[0]!.signatureScript = "41" + "ab".repeat(64) + "01";
        },
        /invalid Schnorr signature/,
      ],
      [
        "input UTXO metadata with amount 1",
        (d, phase) => {
          if (phase === "after") d.inputs[0]!.utxo!.amount = 1n;
        },
        /UTXO metadata/,
      ],
      [
        "storageMass 12345",
        (d, phase) => {
          if (phase === "after") d.storageMass = 12345n;
        },
        /storageMass/,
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
            signChannelOpenDigest: (digest) => base.signChannelOpenDigest(digest),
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

    it("rejects a signer whose serializeToObject() shows the built tx but whose serializeToSafeJSON() redirects output 0", async () => {
      const r = rig({
        signer: (k) => {
          const base = createKeySigner(k, walletKey());
          return {
            publicKey: base.publicKey,
            address: base.address,
            signChannelOpenDigest: (digest) => base.signChannelOpenDigest(digest),
            async signTransaction(tx) {
              const signed = await base.signTransaction(tx);
              const shown = signed.serializeToObject();
              const stored = structuredClone(shown);
              stored.outputs[0]!.scriptPublicKey = stored.outputs[1]!.scriptPublicKey; // redirect the covenant output
              return {
                id: signed.id,
                populateGenesisCovenants: (groups: unknown[]) => signed.populateGenesisCovenants(groups),
                finalize: () => signed.finalize(),
                serializeToObject: () => shown,
                serializeToSafeJSON: () => JSON.stringify(stored, (_k, v: unknown) => (typeof v === "bigint" ? v.toString() : v)),
              };
            },
          };
        },
      });
      const error = await r.buyer.open(SLUG, CAPACITY).catch((e: unknown) => e);
      expect(error).toBeInstanceOf(ChannelSignerError);
      expect((error as Error).message).toMatch(/output 0 script/);
      expect(r.store.log).toEqual([]);
      expect(await r.store.list()).toEqual([]);
      expect(r.chain.submits).toEqual([]);
      expect(r.gateway.posted).toEqual([]);
    });

    it("wraps an error thrown by the signer's serializeToSafeJSON() as ChannelSignerError", async () => {
      const r = rig({
        signer: (k) => {
          const base = createKeySigner(k, walletKey());
          return {
            publicKey: base.publicKey,
            address: base.address,
            signChannelOpenDigest: (digest) => base.signChannelOpenDigest(digest),
            async signTransaction(tx) {
              const signed = await base.signTransaction(tx);
              return {
                id: signed.id,
                populateGenesisCovenants: (groups: unknown[]) => signed.populateGenesisCovenants(groups),
                finalize: () => signed.finalize(),
                serializeToObject: () => signed.serializeToObject(),
                serializeToSafeJSON: () => {
                  throw new Error("wallet exploded");
                },
              };
            },
          };
        },
      });
      const error = await r.buyer.open(SLUG, CAPACITY).catch((e: unknown) => e);
      expect(error).toBeInstanceOf(ChannelSignerError);
      expect((error as Error).message).toMatch(/could not be serialized/);
      expect(r.store.log).toEqual([]);
      expect(r.chain.submits).toEqual([]);
    });

    it("an honest signer still produces the Python-parity transaction", async () => {
      const r = rig();
      const record = await r.buyer.open(SLUG, CAPACITY);
      expect(record).toMatchObject({ status: "open", funding_txid: FIRST.expected.txid });
    });
  });

  describe("L1 / recover: already-known submit and a node txid mismatch", () => {
    it("treats already in mempool / already accepted as a successful broadcast and finishes register", async () => {
      for (const message of ["transaction already in the mempool", "transaction already accepted"]) {
        const r = rig();
        r.chain.failNextSubmit = new Error("process died");
        await expect(r.buyer.open(SLUG, CAPACITY)).rejects.toThrow("process died");
        expect((await r.store.load(r.vector.expected.covenant_id))?.status).toBe("funded");

        const inner = r.chain.submit.bind(r.chain);
        r.chain.submit = async (serialized: string) => {
          await inner(serialized);
          throw new Error(message);
        };
        const record = await r.buyer.recover(r.vector.expected.covenant_id);
        expect(record.status).toBe("open");
        expect(record.funding_txid).toBe(r.vector.expected.txid);
      }
    });

    it("recovers when the node reports a different transaction id: wait for the covenant UTXO instead of throwing", async () => {
      const r = rig();
      r.chain.failNextSubmit = new Error("process died");
      await expect(r.buyer.open(SLUG, CAPACITY)).rejects.toThrow("process died");
      r.chain.submitIdOverride = "ee".repeat(32);
      const record = await r.buyer.recover(r.vector.expected.covenant_id);
      expect(record).toMatchObject({ status: "open", funding_txid: r.vector.expected.txid });
    });

    it("isAlreadyKnownSubmitError matches mempool/accepted answers and not an input-spent rejection", () => {
      expect(isAlreadyKnownSubmitError(new Error("transaction already in the mempool"))).toBe(true);
      expect(isAlreadyKnownSubmitError(new Error("already accepted"))).toBe(true);
      expect(isAlreadyKnownSubmitError(new Error("duplicate transaction"))).toBe(true);
      expect(isAlreadyKnownSubmitError(new Error("rejected: transaction input already spent"))).toBe(false);
    });
  });

  describe("M2: abandon() needs positive, single-view evidence that the funding transaction can never confirm", () => {
    type Rig = ReturnType<typeof rig>;
    const OTHER_TX = "77".repeat(32);

    /** A funded-but-unregistered record whose broadcast "failed". */
    async function fundedRig(): Promise<Rig> {
      const r = rig();
      r.chain.failNextSubmit = new Error("submit failed");
      await expect(r.buyer.open(SLUG, CAPACITY)).rejects.toThrow("submit failed");
      expect((await r.store.load(r.vector.expected.covenant_id))?.status).toBe("funded");
      return r;
    }

    async function fundingInputs(r: Rig): Promise<{ transactionId: string; index: number }[]> {
      const record = (await r.store.load(r.vector.expected.covenant_id))!;
      return r.kaspa.Transaction.deserializeFromSafeJSON(record.signed_tx).serializeToObject().inputs.map((i) => ({ transactionId: i.transactionId, index: i.index }));
    }

    function evidence(over: Partial<AbandonEvidence> = {}): AbandonEvidence {
      return { viewBefore: "sink-1", viewAfter: "sink-1", covenantUtxos: [], walletUtxos: [], fundingInMempool: false, inputSpends: [], ...over };
    }

    it("refuses when the chain adapter cannot supply positive spend evidence", async () => {
      const r = await fundedRig();
      await expect(r.buyer.abandon(r.vector.expected.covenant_id)).rejects.toThrow(/cannot prove that a funding input was spent/);
      expect((await r.store.load(r.vector.expected.covenant_id))?.status).toBe("funded");
    });

    it("S5: the funding tx is in the mempool and the wallet view is empty: refused", async () => {
      const r = await fundedRig();
      const inputs = await fundingInputs(r);
      r.chain.abandonEvidence = () => Promise.resolve(evidence({ fundingInMempool: true, walletUtxos: [], inputSpends: inputs.map((outpoint) => ({ outpoint, spendingTxid: OTHER_TX })) }));
      await expect(r.buyer.abandon(r.vector.expected.covenant_id)).rejects.toThrow(/mempool/);
      expect((await r.store.load(r.vector.expected.covenant_id))?.status).toBe("funded");
    });

    it("a lagging or empty wallet view without spend evidence: refused", async () => {
      const r = await fundedRig();
      r.chain.wallet = [];
      r.chain.abandonEvidence = () => Promise.resolve(evidence({ walletUtxos: [] }));
      await expect(r.buyer.abandon(r.vector.expected.covenant_id)).rejects.toThrow(/no positive evidence/);
      expect((await r.store.load(r.vector.expected.covenant_id))?.status).toBe("funded");
    });

    it("mismatched views between the reads: refused even with spend evidence", async () => {
      const r = await fundedRig();
      const inputs = await fundingInputs(r);
      r.chain.abandonEvidence = () => Promise.resolve(evidence({ viewBefore: "sink-1", viewAfter: "sink-2", inputSpends: inputs.map((outpoint) => ({ outpoint, spendingTxid: OTHER_TX })) }));
      await expect(r.buyer.abandon(r.vector.expected.covenant_id)).rejects.toThrow(/chain view changed/);
      expect((await r.store.load(r.vector.expected.covenant_id))?.status).toBe("funded");
    });

    it("a spend by the funding transaction itself is not evidence: refused", async () => {
      const r = await fundedRig();
      const inputs = await fundingInputs(r);
      const record = (await r.store.load(r.vector.expected.covenant_id))!;
      r.chain.abandonEvidence = () => Promise.resolve(evidence({ inputSpends: inputs.map((outpoint) => ({ outpoint, spendingTxid: record.funding_txid })) }));
      await expect(r.buyer.abandon(r.vector.expected.covenant_id)).rejects.toThrow(/no positive evidence/);
    });

    it("spend evidence for an outpoint that is not a funding input: refused", async () => {
      const r = await fundedRig();
      r.chain.abandonEvidence = () => Promise.resolve(evidence({ inputSpends: [{ outpoint: { transactionId: "55".repeat(32), index: 0 }, spendingTxid: OTHER_TX }] }));
      await expect(r.buyer.abandon(r.vector.expected.covenant_id)).rejects.toThrow(/no positive evidence/);
    });

    it("refuses when the covenant output is on chain", async () => {
      const r = rig();
      r.gateway.posts = [new Error("connection reset")];
      await expect(r.buyer.open(SLUG, CAPACITY)).rejects.toThrow(/recover\("/);
      const inputs = await fundingInputs(r);
      r.chain.abandonEvidence = () => Promise.resolve(evidence({ covenantUtxos: [r.chain.mined!], inputSpends: inputs.map((outpoint) => ({ outpoint, spendingTxid: OTHER_TX })) }));
      await expect(r.buyer.abandon(r.vector.expected.covenant_id)).rejects.toThrow(/exists on chain/);
      expect((await r.store.load(r.vector.expected.covenant_id))?.status).toBe("funded");
    });

    it("an input genuinely spent by another confirmed tx and the covenant output absent: abandoned, and open is unblocked", async () => {
      const r = await fundedRig();
      const inputs = await fundingInputs(r);
      const queries: AbandonEvidenceQuery[] = [];
      r.chain.abandonEvidence = (q) => {
        queries.push(q);
        return Promise.resolve(evidence({ inputSpends: [{ outpoint: inputs[0]!, spendingTxid: OTHER_TX }] }));
      };
      const abandoned = await r.buyer.abandon(r.vector.expected.covenant_id);
      expect(abandoned.status).toBe("abandoned");
      expect(queries).toHaveLength(1); // one consistent view for both checks
      expect(queries[0]).toMatchObject({ fundingTxid: r.vector.expected.txid });
      expect((await r.store.load(r.vector.expected.covenant_id))?.status).toBe("abandoned");
      await expect(r.buyer.abandon(r.vector.expected.covenant_id)).resolves.toMatchObject({ status: "abandoned" });
      const opened = await r.buyer.open(SLUG, CAPACITY);
      expect(opened.status).toBe("open");
    });

    it("refuses to abandon an open channel or an unknown / foreign record", async () => {
      const r = rig();
      const opened = await r.buyer.open(SLUG, CAPACITY);
      await expect(r.buyer.abandon(opened.covenant_id)).rejects.toThrow(/registered with the gateway/);
      await expect(r.buyer.abandon("cd".repeat(32))).rejects.toBeInstanceOf(ChannelStateError);
      await r.store.save({ ...opened, status: "funded", buyer_pubkey: "cd".repeat(32) });
      await expect(r.buyer.abandon(opened.covenant_id)).rejects.toThrow(/different buyer/);
    });
  });

  describe("L5: two ChannelBuyers on one store are serialized", () => {
    it("queues the second open so it sees the funded record the first one wrote", async () => {
      const kaspa = loadWasm();
      const store = new MemoryChannelStore();
      const chain = new FakeChain(kaspa, walletEntries(FIRST.entries), 1n);
      chain.submit = async () => {
        throw new Error("process died");
      };
      const a = rig({ store: store as unknown as LoggingStore, chain });
      const b = rig({ store: store as unknown as LoggingStore, chain });
      const results = await Promise.allSettled([a.buyer.open(SLUG, CAPACITY), b.buyer.open(SLUG, CAPACITY)]);
      expect(results.map((r) => r.status)).toEqual(["rejected", "rejected"]);
      const messages = results.map((r) => String((r as PromiseRejectedResult).reason));
      expect(messages.some((m) => m.includes("process died"))).toBe(true);
      expect(messages.some((m) => /funded but not registered/.test(m))).toBe(true);
      expect((await store.list()).filter((r) => r.status === "funded")).toHaveLength(1);
      expect(chain.submits).toHaveLength(0);
    });

    it("withStoreLock runs async functions on one store one at a time", async () => {
      const store = new MemoryChannelStore();
      const order: number[] = [];
      await Promise.all([
        withStoreLock(store, async () => {
          order.push(1);
          await Promise.resolve();
          order.push(2);
        }),
        withStoreLock(store, async () => {
          order.push(3);
          order.push(4);
        }),
      ]);
      expect(order).toEqual([1, 2, 3, 4]);
    });
  });
});

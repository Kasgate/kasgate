/**
 * The public testnet-10 wRPC Resolver can return `covenantId: null` for a genuine covenant output. `open` (#waitForCovenantOutput)
 * and `recover` then fall back to the exact funding outpoint (funding_txid + output_index), script and amount; a non-null
 * covenant id stays strictly matched. Needs the official kaspa-wasm 2.1.0 (KASPA_WASM_PATH); skipped locally without it.
 */
import { describe, expect, it } from "vitest";
import { ChannelBuyer, type ChannelBuyerOptions, ChannelProtocolError, type ChannelUtxo, createKeySigner } from "../src/index.js";
import { ChannelTransactionError } from "../src/errors.js";
import { FakeChain, FakeGateway, LoggingStore, SLUG, VECTOR, type VectorCase, loadWasm, onCI, walletEntries, walletKey, wasmPath } from "./channel-helpers.js";

const FIRST: VectorCase = VECTOR.cases[0] as VectorCase;
const COVENANT = FIRST.expected.covenant_id;
const OTHER_COVENANT = "ab".repeat(32);

function rig(overrides: Partial<ChannelBuyerOptions> = {}) {
  const kaspa = loadWasm();
  const chain = new FakeChain(kaspa, walletEntries(FIRST.entries), BigInt(FIRST.feerate));
  const gateway = new FakeGateway();
  gateway.channelId = COVENANT;
  const store = new LoggingStore();
  const buyer = new ChannelBuyer({
    gatewayUrl: "https://gateway.example/",
    signer: createKeySigner(kaspa, walletKey()),
    chain,
    store,
    maxCapacitySompi: 5_000_000_000n,
    kaspa,
    fetch: gateway.fetch,
    sleep: () => Promise.resolve(),
    ...overrides,
  });
  return { kaspa, chain, gateway, store, buyer };
}

type Rig = ReturnType<typeof rig>;

/** Make the node report the covenant output the way the public Resolver does (or tampered): `edit` rewrites the entry. */
function reportAs(r: Rig, edit: (e: ChannelUtxo) => ChannelUtxo): void {
  const real = r.chain.utxos.bind(r.chain);
  r.chain.utxos = async (address) => {
    const list = await real(address);
    return address === walletKey().address ? list : list.map(edit);
  };
}

const asNull = (e: ChannelUtxo): ChannelUtxo => ({ ...e, covenantId: null });

describe.skipIf(wasmPath === undefined && !onCI)("channel buyer: covenantId null fallback", () => {
  if (onCI && (wasmPath === undefined || wasmPath === "")) {
    throw new Error("CI must set KASPA_WASM_PATH to the official kaspa-wasm32-sdk v2.1.0 nodejs/kaspa folder");
  }

  describe("a non-null covenantId stays strictly matched", () => {
    it("accepts the matching covenant id (open)", async () => {
      const r = rig();
      await expect(r.buyer.open(SLUG, 600_000_000n)).resolves.toMatchObject({ status: "open", covenant_id: COVENANT, funding_txid: FIRST.expected.txid, output_index: 0 });
    });

    it("rejects a different covenant id at the funding outpoint (open): nothing is registered", async () => {
      const r = rig({ confirmTimeoutMs: 3000 });
      reportAs(r, (e) => ({ ...e, covenantId: OTHER_COVENANT }));
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow(/not seen at .* recover\(/);
      expect(r.gateway.posted).toHaveLength(0);
      expect((await r.store.load(COVENANT))?.status).toBe("funded");
    });

    it("rejects a different covenant id (recover)", async () => {
      const r = rig({ confirmTimeoutMs: 3000 });
      r.chain.failNextSubmit = new Error("died before broadcast");
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow("died before broadcast");
      reportAs(r, (e) => ({ ...e, covenantId: OTHER_COVENANT }));
      await expect(r.buyer.recover(COVENANT)).rejects.toBeInstanceOf(ChannelTransactionError);
      expect(r.gateway.posted).toHaveLength(0);
    });
  });

  describe("covenantId null: exact outpoint + script + amount", () => {
    it("open succeeds and registers the real outpoint", async () => {
      const r = rig();
      reportAs(r, asNull);
      const record = await r.buyer.open(SLUG, 600_000_000n);
      expect(record).toMatchObject({ status: "open", covenant_id: COVENANT, funding_txid: FIRST.expected.txid, output_index: 0 });
      expect(r.gateway.posted).toHaveLength(1);
    });

    it("open polls (no covenant id) until the output appears", async () => {
      const r = rig();
      r.chain.visibleAfterPolls = 2;
      reportAs(r, asNull);
      await expect(r.buyer.open(SLUG, 600_000_000n)).resolves.toMatchObject({ status: "open" });
    });

    it("recover finds the null-covenant output without rebroadcasting", async () => {
      const r = rig();
      r.gateway.posts = [new Error("connection reset")];
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow("connection reset");
      expect(r.chain.submits).toHaveLength(1);
      reportAs(r, asNull);
      r.gateway.posts = [];
      const record = await r.buyer.recover(COVENANT);
      expect(record).toMatchObject({ status: "open", funding_txid: FIRST.expected.txid, output_index: 0 });
      expect(r.chain.submits).toHaveLength(1);
    });

    it("recover rebroadcasts the stored transaction when the null-covenant output is not there yet", async () => {
      const r = rig();
      r.chain.failNextSubmit = new Error("died before broadcast");
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow("died before broadcast");
      reportAs(r, asNull);
      const record = await r.buyer.recover(COVENANT);
      expect(record.status).toBe("open");
      expect(r.chain.submits.map((s) => s.txid)).toEqual([FIRST.expected.txid]);
    });

    const wrong: [string, (e: ChannelUtxo) => ChannelUtxo][] = [
      ["output_index", (e) => ({ ...e, outpoint: { ...e.outpoint, index: e.outpoint.index + 1 } })],
      ["funding txid", (e) => ({ ...e, outpoint: { ...e.outpoint, transactionId: "cd".repeat(32) } })],
    ];
    for (const [name, edit] of wrong) {
      it("open rejects a null-covenant output with the wrong " + name + ": nothing is registered", async () => {
        const r = rig({ confirmTimeoutMs: 3000 });
        reportAs(r, (e) => edit(asNull(e)));
        await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow(/not seen at .* recover\(/);
        expect(r.gateway.posted).toHaveLength(0);
        expect((await r.store.load(COVENANT))?.status).toBe("funded");
      });

      it("recover rejects a null-covenant output with the wrong " + name, async () => {
        const r = rig({ confirmTimeoutMs: 3000 });
        r.chain.failNextSubmit = new Error("died before broadcast");
        await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow("died before broadcast");
        reportAs(r, (e) => edit(asNull(e)));
        await expect(r.buyer.recover(COVENANT)).rejects.toBeInstanceOf(ChannelTransactionError);
        expect(r.gateway.posted).toHaveLength(0);
      });
    }

    const tampered: [string, (e: ChannelUtxo) => ChannelUtxo, RegExp][] = [
      ["script", (e) => ({ ...e, scriptPublicKey: { version: 0, script: "aa20" + "00".repeat(32) + "87" } }), /script_public_key differs/],
      ["amount", (e) => ({ ...e, amount: e.amount - 1n }), /amount differs/],
    ];
    for (const [name, edit, message] of tampered) {
      it("open rejects a null-covenant output at the funding outpoint with the wrong " + name, async () => {
        const r = rig();
        reportAs(r, (e) => edit(asNull(e)));
        const error = await r.buyer.open(SLUG, 600_000_000n).catch((e: unknown) => e);
        expect(error).toBeInstanceOf(ChannelProtocolError);
        expect((error as Error).message).toMatch(message);
        expect(r.gateway.posted).toHaveLength(0);
        expect((await r.store.load(COVENANT))?.status).toBe("funded");
      });

      it("recover rejects a null-covenant output at the funding outpoint with the wrong " + name, async () => {
        const r = rig();
        r.gateway.posts = [new Error("connection reset")];
        await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow("connection reset");
        reportAs(r, (e) => edit(asNull(e)));
        await expect(r.buyer.recover(COVENANT)).rejects.toThrow(message);
        expect((await r.store.load(COVENANT))?.status).toBe("funded");
      });
    }

    it("an unrelated null-covenant output at another outpoint is ignored next to the genuine covenant output", async () => {
      const r = rig();
      const real = r.chain.utxos.bind(r.chain);
      r.chain.utxos = async (address) => {
        const list = await real(address);
        if (address === walletKey().address) return list;
        return [...list, ...list.map((e) => ({ ...e, outpoint: { ...e.outpoint, transactionId: "cd".repeat(32) }, covenantId: null }))];
      };
      await expect(r.buyer.open(SLUG, 600_000_000n)).resolves.toMatchObject({ status: "open", funding_txid: FIRST.expected.txid });
    });

    it("two null-covenant entries at the funding outpoint are ambiguous and refused", async () => {
      const r = rig();
      const real = r.chain.utxos.bind(r.chain);
      r.chain.utxos = async (address) => {
        const list = await real(address);
        return address === walletKey().address ? list : [...list, ...list].map(asNull);
      };
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow(/expected exactly one UTXO/);
      expect(r.gateway.posted).toHaveLength(0);
    });
  });
});

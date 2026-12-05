import { describe, expect, it } from "vitest";
import { type KaspaWasm, RpcError, channelUtxoFromRpc, createRpcChannelChain } from "../src/index.js";

const TXID = "ab".repeat(32);

describe("channelUtxoFromRpc", () => {
  it("parses nested, flat and bigint-carrying entries, with the covenant id lowercased", () => {
    const nested = channelUtxoFromRpc({
      address: "kaspatest:q",
      outpoint: { transactionId: TXID, index: 1 },
      utxoEntry: { amount: 5n, scriptPublicKey: "0000aa20" + "00".repeat(32) + "87", blockDaaScore: 77n, covenantId: "CC".repeat(32) },
    });
    expect(nested).toEqual({
      outpoint: { transactionId: TXID, index: 1 },
      amount: 5n,
      scriptPublicKey: { version: 0, script: "aa20" + "00".repeat(32) + "87" },
      blockDaaScore: 77n,
      covenantId: "cc".repeat(32),
    });
    const flat = channelUtxoFromRpc({ outpoint: { transactionId: TXID, index: 0 }, amount: "9", scriptPublicKey: { version: 0, script: "51" } });
    expect(flat).toMatchObject({ amount: 9n, blockDaaScore: 0n, covenantId: null, scriptPublicKey: { version: 0, script: "51" } });
  });

  it("rejects malformed entries", () => {
    for (const bad of [
      null,
      "x",
      {},
      { outpoint: { transactionId: "zz", index: 0 }, amount: 1, scriptPublicKey: "0000" },
      { outpoint: { transactionId: TXID, index: -1 }, amount: 1, scriptPublicKey: "0000" },
      { outpoint: { transactionId: TXID, index: 0 }, amount: "1.5", scriptPublicKey: "0000" },
      { outpoint: { transactionId: TXID, index: 0 }, amount: 1 },
    ]) {
      expect(() => channelUtxoFromRpc(bad), JSON.stringify(bad)).toThrow();
    }
  });
});

function fakeKaspa(networkId: string, calls: string[]): KaspaWasm {
  class FakeRpc {
    async connect(): Promise<void> {
      calls.push("connect");
    }
    async disconnect(): Promise<void> {
      calls.push("disconnect");
    }
    async getServerInfo(): Promise<{ networkId: string }> {
      return { networkId };
    }
    async getUtxosByAddresses(request: { addresses: string[] }): Promise<{ entries: unknown[] }> {
      calls.push(`utxos:${request.addresses.join(",")}`);
      return { entries: [{ outpoint: { transactionId: TXID, index: 0 }, utxoEntry: { amount: "3", scriptPublicKey: "000051", blockDaaScore: "1" } }] };
    }
    async getFeeEstimate(): Promise<unknown> {
      return { estimate: { priorityBucket: { feerate: 9 }, normalBuckets: [{ feerate: 1.2 }] } };
    }
    async submitTransaction(request: { transaction: unknown; allowOrphan: boolean }): Promise<{ transactionId: string }> {
      calls.push(`submit:${String(request.transaction)}:${request.allowOrphan}`);
      return { transactionId: TXID };
    }
  }
  return {
    RpcClient: FakeRpc,
    Resolver: class {},
    PrivateKey: class {},
    Generator: class {},
    Transaction: { deserializeFromSafeJSON: (json: string) => `tx(${json})` },
  } as unknown as KaspaWasm;
}

describe("createRpcChannelChain", () => {
  it("reads UTXOs, the normal-bucket feerate (truncated like Python int()) and submits with allowOrphan=false, disconnecting each time", async () => {
    const calls: string[] = [];
    const chain = createRpcChannelChain({ kaspa: fakeKaspa("testnet-10", calls), rpcUrl: "wss://node" });
    expect(await chain.utxos("kaspatest:q")).toHaveLength(1);
    expect(await chain.feerate()).toBe(1n);
    expect(await chain.submit("{json}")).toBe(TXID);
    expect(calls).toEqual([
      "connect", "utxos:kaspatest:q", "disconnect",
      "connect", "disconnect",
      "connect", "submit:tx({json}):false", "disconnect",
    ]);
  });

  it("reports a non-finite feerate as RpcError, not RangeError", async () => {
    for (const feerate of [Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY]) {
      const chain = createRpcChannelChain({
        kaspa: {
          RpcClient: class {
            async connect() {}
            async disconnect() {}
            async getServerInfo() { return { networkId: "testnet-10" }; }
            async getFeeEstimate() { return { estimate: { priorityBucket: { feerate } } }; }
          },
          Resolver: class {},
          Transaction: { deserializeFromSafeJSON: (json: string) => json },
        } as unknown as KaspaWasm,
      });
      const error = await chain.feerate().catch((e: unknown) => e);
      expect(error).toBeInstanceOf(RpcError);
      expect(error).not.toBeInstanceOf(RangeError);
    }
  });

  it("refuses a node that is not on testnet-10 before any other call", async () => {
    const calls: string[] = [];
    const chain = createRpcChannelChain({ kaspa: fakeKaspa("mainnet", calls) });
    await expect(chain.utxos("kaspatest:q")).rejects.toBeInstanceOf(RpcError);
    await expect(chain.submit("{}")).rejects.toThrow(/not on testnet-10/);
    expect(calls.filter((c) => c.startsWith("submit") || c.startsWith("utxos"))).toEqual([]);
  });
});

describe("loadChannelWasm", () => {
  it("refuses an SDK without covenant genesis support", async () => {
    const { loadChannelWasm, ConfigurationError } = await import("../src/index.js");
    await expect(loadChannelWasm({ Transaction: class {} } as never)).rejects.toBeInstanceOf(ConfigurationError);
  });
});

/** Chain access for the channel buyer: the injected `ChannelChain` interface and a wRPC implementation. */

import { NETWORK_ID_TESTNET } from "./constants.js";
import { type ChannelUtxo, channelUtxoFromRpc } from "./channel-funding.js";
import { KasGateError, RpcError } from "./errors.js";
import { type KaspaWasm, loadKaspa } from "./kaspa.js";

/** What the channel buyer needs from a Kaspa node. Implement it over any transport; `createRpcChannelChain` is the default. */
export interface ChannelChain {
  /** Confirmed UTXOs of an address (an output is listed once it is accepted in a block). */
  utxos(address: string): Promise<ChannelUtxo[]>;
  /** Current feerate in sompi per gram, normal priority. */
  feerate(): Promise<bigint>;
  /** Broadcast a signed transaction (`serializeToSafeJSON` text); returns the id the node reports. */
  submit(serializedTx: string): Promise<string>;
}

interface RpcLike {
  connect(): Promise<void>;
  disconnect(): Promise<void>;
  getServerInfo(): Promise<{ networkId?: unknown }>;
  getUtxosByAddresses(request: { addresses: string[] }): Promise<{ entries: unknown[] }>;
  getFeeEstimate(): Promise<{ estimate: { priorityBucket?: { feerate?: unknown }; normalBuckets?: { feerate?: unknown }[] } }>;
  submitTransaction(request: { transaction: unknown; allowOrphan: boolean }): Promise<{ transactionId: unknown }>;
}

export interface RpcChannelChainOptions {
  /** Explicit wRPC URL; default: the public Resolver for testnet-10. */
  rpcUrl?: string;
  /** The loaded Kaspa WASM SDK (default: `KASPA_WASM_PATH`). */
  kaspa?: KaspaWasm;
}

function wrap(what: string, cause: unknown): KasGateError {
  return cause instanceof KasGateError ? cause : new RpcError(`${what} failed: ${String(cause)}`, { cause });
}

/** wRPC `ChannelChain`. Connects per call, refuses a node that is not on testnet-10, and disconnects afterwards. */
export function createRpcChannelChain(options: RpcChannelChainOptions = {}): ChannelChain {
  const withRpc = async <T>(what: string, fn: (rpc: RpcLike, kaspa: KaspaWasm) => Promise<T>): Promise<T> => {
    const kaspa = await loadKaspa(options.kaspa);
    const ctor = kaspa.RpcClient as unknown as new (config: Record<string, unknown>) => RpcLike;
    const rpc = new ctor(
      options.rpcUrl !== undefined
        ? { url: options.rpcUrl, networkId: NETWORK_ID_TESTNET }
        : { resolver: new kaspa.Resolver(), networkId: NETWORK_ID_TESTNET },
    );
    try {
      await rpc.connect();
      const info = await rpc.getServerInfo();
      if (String(info.networkId) !== NETWORK_ID_TESTNET) {
        throw new RpcError("refusing to continue: the node is not on testnet-10");
      }
      return await fn(rpc, kaspa);
    } catch (cause) {
      throw wrap(what, cause);
    } finally {
      await rpc.disconnect().catch(() => undefined);
    }
  };
  return {
    utxos: (address) =>
      withRpc("get_utxos_by_addresses", async (rpc) => (await rpc.getUtxosByAddresses({ addresses: [address] })).entries.map(channelUtxoFromRpc)),
    feerate: () =>
      withRpc("get_fee_estimate", async (rpc) => {
        const { estimate } = await rpc.getFeeEstimate();
        const bucket = estimate.normalBuckets?.[0] ?? estimate.priorityBucket;
        const value = bucket?.feerate;
        if (typeof value !== "number" && typeof value !== "bigint" && typeof value !== "string") {
          throw new RpcError("the node returned no feerate estimate");
        }
        // Python `int(bucket["feerate"])`: truncate toward zero; a non-finite estimate is an RPC failure, not a RangeError
        const rate = Number(value);
        if (!Number.isFinite(rate)) throw new RpcError(`the node returned a non-finite feerate estimate: ${String(value)}`);
        return BigInt(Math.trunc(rate));
      }),
    submit: (serializedTx) =>
      withRpc("submit_transaction", async (rpc, kaspa) => {
        const wasm = kaspa as unknown as { Transaction: { deserializeFromSafeJSON(json: string): unknown } };
        const result = await rpc.submitTransaction({ transaction: wasm.Transaction.deserializeFromSafeJSON(serializedTx), allowOrphan: false });
        return String(result.transactionId);
      }),
  };
}

export type { ChannelUtxo };

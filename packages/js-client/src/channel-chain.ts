/** Chain access for the channel buyer: the injected `ChannelChain` interface and a wRPC implementation. */

import { type ChannelNetwork } from "./constants.js";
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
  /**
   * OPTIONAL. One consistent chain view for `ChannelBuyer.abandon`: the covenant address, the buyer wallet and the
   * mempool status of the funding transaction, all read in one connection/session, plus POSITIVE evidence of confirmed
   * spends of the funding inputs. A missing wallet UTXO is never evidence of a spend (the view may lag).
   * The Kaspa wRPC API (rusty-kaspa v2.1.0) has no spent-outpoint or transaction-by-id lookup, so
   * `createRpcChannelChain` does not implement this and `abandon` refuses when it is absent.
   */
  abandonEvidence?(query: AbandonEvidenceQuery): Promise<AbandonEvidence>;
}

export interface AbandonEvidenceQuery {
  /** Funding transaction id (finalized txid of the stored signed transaction). */
  fundingTxid: string;
  /** P2SH address of the channel covenant (`kaspatest:`, or `kaspa:` on mainnet). */
  covenantAddress: string;
  /** P2PK address of the buyer wallet (change output), on the channel's network. */
  walletAddress: string;
}

export interface AbandonInputSpend {
  outpoint: { transactionId: string; index: number };
  /** Id of the CONFIRMED transaction that spent this outpoint (accepted in a block). */
  spendingTxid: string;
}

export interface AbandonEvidence {
  /** Chain-view identifier (e.g. the sink block hash) observed BEFORE the reads. */
  viewBefore: string;
  /** The same identifier observed AFTER the reads; `abandon` refuses when the two differ. */
  viewAfter: string;
  /** Confirmed UTXOs at `covenantAddress`. */
  covenantUtxos: ChannelUtxo[];
  /** Confirmed UTXOs at `walletAddress`. */
  walletUtxos: ChannelUtxo[];
  /** Whether the funding transaction is in the mempool (or orphan pool). */
  fundingInMempool: boolean;
  /** Confirmed spends of the funding transaction's inputs, when the adapter can prove them. */
  inputSpends: AbandonInputSpend[];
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
  /** Explicit wRPC URL; default: the public Resolver for `network`. */
  rpcUrl?: string;
  /** `testnet-10` (default) or `mainnet`; the node must report exactly this network id. */
  network?: ChannelNetwork;
  /** The loaded Kaspa WASM SDK (default: `KASPA_WASM_PATH`). */
  kaspa?: KaspaWasm;
}

function wrap(what: string, cause: unknown): KasGateError {
  return cause instanceof KasGateError ? cause : new RpcError(`${what} failed: ${String(cause)}`, { cause });
}

/** wRPC `ChannelChain`. Connects per call, refuses a node that is not on `options.network` (default testnet-10), and
 * disconnects afterwards. */
export function createRpcChannelChain(options: RpcChannelChainOptions = {}): ChannelChain {
  const networkId: ChannelNetwork = options.network ?? "testnet-10";
  if (networkId !== "testnet-10" && networkId !== "mainnet") {
    throw new RpcError(`unsupported channel network ${String(networkId)}`);
  }
  const withRpc = async <T>(what: string, fn: (rpc: RpcLike, kaspa: KaspaWasm) => Promise<T>): Promise<T> => {
    const kaspa = await loadKaspa(options.kaspa);
    const ctor = kaspa.RpcClient as unknown as new (config: Record<string, unknown>) => RpcLike;
    const rpc = new ctor(
      options.rpcUrl !== undefined
        ? { url: options.rpcUrl, networkId }
        : { resolver: new kaspa.Resolver(), networkId },
    );
    try {
      await rpc.connect();
      const info = await rpc.getServerInfo();
      if (String(info.networkId) !== networkId) {
        throw new RpcError(`refusing to continue: the node is not on ${networkId}`);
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

/** Channel records and the injected store interface (write-ahead state for open/register recovery).
 *
 * The library never touches a disk or a browser storage itself: the caller supplies a `ChannelStore` (IndexedDB,
 * localStorage, a file, ...). `save` MUST be durable before it resolves: the open flow persists the signed funding
 * transaction BEFORE broadcasting it, which is what makes crash recovery safe (the same transaction is rebroadcast,
 * so funds can never be committed twice).
 */

import type { ChannelParams } from "./channel.js";
import { type ChannelNetwork, NETWORK_ID_TESTNET } from "./constants.js";
import { ChannelStateError } from "./errors.js";

const HEX32_RE = /^[0-9a-f]{64}$/;

/**
 * - `funded`: the funding transaction is signed and stored; it may or may not have been broadcast or registered.
 * - `open`: the gateway registered the channel (201 or an idempotent 409 `channel_exists`).
 * - `abandoned`: `ChannelBuyer.abandon` proved the funding transaction can never confirm (an input was spent by another
 *   transaction and the covenant output does not exist). The record is kept for audit; it blocks nothing.
 */
export type ChannelOpenStatus = "funded" | "open" | "abandoned";

export interface ChannelOpenRecord {
  version: 1;
  status: ChannelOpenStatus;
  slug: string;
  /** Covenant id = channel id. */
  covenant_id: string;
  buyer_pubkey: string;
  funding_txid: string;
  output_index: number;
  capacity_sompi: bigint;
  price_sompi: bigint;
  /** Funding UTXO `blockDaaScore`; 0n until the output is seen on chain. */
  open_daa: bigint;
  params: ChannelParams;
  /** `serializeToSafeJSON()` of the signed funding transaction (rebroadcast source). */
  signed_tx: string;
}

export interface ChannelStore {
  /** Durably persist `record` (replacing any record with the same `covenant_id`). */
  save(record: ChannelOpenRecord): Promise<void>;
  /** The record of a channel, or `undefined`. */
  load(covenantId: string): Promise<ChannelOpenRecord | undefined>;
  /** Every record (any order). */
  list(): Promise<ChannelOpenRecord[]>;
}

/** Process-memory store: tests, and short-lived scripts that do not need crash recovery. */
export class MemoryChannelStore implements ChannelStore {
  readonly #records = new Map<string, string>();

  save(record: ChannelOpenRecord): Promise<void> {
    this.#records.set(record.covenant_id, serializeChannelRecord(record));
    return Promise.resolve();
  }

  load(covenantId: string): Promise<ChannelOpenRecord | undefined> {
    const text = this.#records.get(covenantId);
    return Promise.resolve(text === undefined ? undefined : parseChannelRecord(text));
  }

  list(): Promise<ChannelOpenRecord[]> {
    return Promise.resolve([...this.#records.values()].map(parseChannelRecord));
  }
}

const storeLocks = new WeakMap<object, Promise<void>>();

/**
 * Run `fn` while holding the mutex of this store INSTANCE (an in-process async lock). Every `ChannelBuyer` that shares a
 * store object queues its open / recover / abandon here, so two buyers cannot interleave the funded-record check and the
 * write-ahead save. It does not coordinate separate processes: a file-backed store must have ONE buyer process.
 */
export async function withStoreLock<T>(store: object, fn: () => Promise<T>): Promise<T> {
  const previous = storeLocks.get(store) ?? Promise.resolve();
  let release: () => void = () => undefined;
  const mine = new Promise<void>((resolve) => {
    release = resolve;
  });
  const tail = previous.then(() => mine);
  storeLocks.set(store, tail);
  await previous;
  try {
    return await fn();
  } finally {
    release();
    if (storeLocks.get(store) === tail) storeLocks.delete(store);
  }
}

function bigintReplacer(_key: string, value: unknown): unknown {
  return typeof value === "bigint" ? value.toString() : value;
}

/** JSON text of a record: every bigint is a decimal string. */
export function serializeChannelRecord(record: ChannelOpenRecord): string {
  return JSON.stringify(record, bigintReplacer);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function str(body: Record<string, unknown>, key: string): string {
  const value = body[key];
  if (typeof value !== "string") throw new ChannelStateError(`malformed channel record: ${key}`);
  return value;
}

function hex32(body: Record<string, unknown>, key: string): string {
  const value = str(body, key);
  if (!HEX32_RE.test(value)) throw new ChannelStateError(`malformed channel record: ${key}`);
  return value;
}

function big(body: Record<string, unknown>, key: string, min: bigint): bigint {
  const value = body[key];
  if (typeof value !== "string" || !/^[0-9]+$/.test(value)) throw new ChannelStateError(`malformed channel record: ${key}`);
  const parsed = BigInt(value);
  if (parsed < min) throw new ChannelStateError(`malformed channel record: ${key}`);
  return parsed;
}

/** Strict parse of `serializeChannelRecord` output; a corrupt record throws `ChannelStateError`. */
export function parseChannelRecord(text: string): ChannelOpenRecord {
  let body: unknown;
  try {
    body = JSON.parse(text);
  } catch (cause) {
    throw new ChannelStateError("malformed channel record: not JSON", { cause });
  }
  if (!isRecord(body) || body.version !== 1) throw new ChannelStateError("malformed channel record: version");
  const status = body.status;
  if (status !== "funded" && status !== "open" && status !== "abandoned") throw new ChannelStateError("malformed channel record: status");
  const index = body.output_index;
  if (typeof index !== "number" || !Number.isInteger(index) || index < 0) {
    throw new ChannelStateError("malformed channel record: output_index");
  }
  const p = body.params;
  if (!isRecord(p) || (p.network !== NETWORK_ID_TESTNET && p.network !== "mainnet")) {
    throw new ChannelStateError("malformed channel record: params");
  }
  // The record keeps its network; ChannelBuyer re-verifies params against its own network before using a record.
  const network: ChannelNetwork = p.network;
  return {
    version: 1,
    status,
    slug: str(body, "slug"),
    covenant_id: hex32(body, "covenant_id"),
    buyer_pubkey: hex32(body, "buyer_pubkey"),
    funding_txid: hex32(body, "funding_txid"),
    output_index: index,
    capacity_sompi: big(body, "capacity_sompi", 1n),
    price_sompi: big(body, "price_sompi", 1n),
    open_daa: big(body, "open_daa", 0n),
    params: {
      network,
      merchant_pubkey: hex32(p, "merchant_pubkey"),
      treasury_address: str(p, "treasury_address"),
      timeout_daa: big(p, "timeout_daa", 1n),
      min_capacity_sompi: big(p, "min_capacity_sompi", 1n),
      max_miner_fee_sompi: big(p, "max_miner_fee_sompi", 1n),
      price_sompi: big(p, "price_sompi", 1n),
      source_sha256: hex32(p, "source_sha256"),
      compiler_version: str(p, "compiler_version"),
      voucher_tag: str(p, "voucher_tag"),
    },
    signed_tx: str(body, "signed_tx"),
  };
}

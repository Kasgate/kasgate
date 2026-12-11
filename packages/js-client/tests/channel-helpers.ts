/** Fakes for the channel buyer tests: a chain that mines what it is sent, a scripted gateway and the wasm loader. */
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import {
  type AbandonEvidence,
  type AbandonEvidenceQuery,
  BuyerKey,
  type ChannelChain,
  type ChannelOpenRecord,
  type ChannelStore,
  type ChannelUtxo,
  type KaspaChannelWasm,
  MemoryChannelStore,
  channelUtxoFromRpc,
} from "../src/index.js";
import type { SerializedChannelTx } from "../src/channel-funding.js";
import { CHANNEL_COMPILER_VERSION, CHANNEL_SOURCE_SHA256, CHANNEL_VOUCHER_TAG } from "../src/constants.js";

export const wasmPath = process.env.KASPA_WASM_PATH?.trim();
export const onCI = process.env.GITHUB_ACTIONS === "true";

export function loadWasm(): KaspaChannelWasm {
  if (wasmPath === undefined || wasmPath === "") throw new Error("KASPA_WASM_PATH is not set");
  return createRequire(import.meta.url)(resolve(wasmPath, "kaspa.js")) as KaspaChannelWasm;
}

export interface VectorCase {
  name: string;
  capacity_sompi: number;
  feerate: number;
  max_network_fee_sompi: number;
  entries: unknown[];
  expected: {
    buyer_pubkey: string;
    redeem: string;
    channel_address: string;
    txid: string;
    covenant_id: string;
    mass: number;
    fee_sompi: number;
    change_sompi: number;
    tx_without_signatures: Record<string, unknown>;
    signature_shape: { inputs: { length: number; prefix: string; suffix: string }[] };
    register_body: Record<string, unknown>;
    record: { status: string; funding_txid: string; output_index: number; capacity_sompi: number; price_sompi: number; open_daa: number };
  };
}

export interface OpenVector {
  key_hex: string;
  wallet_address: string;
  slug: string;
  params: Record<string, unknown>;
  cases: VectorCase[];
}

export const VECTOR = JSON.parse(
  readFileSync(new URL("../../../tests/integration/channel_open.vector.json", import.meta.url), "utf8"),
) as OpenVector;

export const TREASURY = VECTOR.params.treasury_address as string;
export const SLUG = VECTOR.slug;

export function walletKey(): BuyerKey {
  return BuyerKey.fromHex(VECTOR.key_hex);
}

export function walletEntries(raw: unknown[]): ChannelUtxo[] {
  return raw.map(channelUtxoFromRpc);
}

/** Valid gateway params with optional overrides (undefined removes a field). */
export function paramsBody(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  const body: Record<string, unknown> = {
    ...VECTOR.params,
    source_sha256: CHANNEL_SOURCE_SHA256,
    compiler_version: CHANNEL_COMPILER_VERSION,
    voucher_tag: CHANNEL_VOUCHER_TAG,
    ...overrides,
  };
  for (const [k, v] of Object.entries(body)) if (v === undefined) delete body[k];
  return body;
}

export interface SubmitTx {
  txid: string;
  serialized: string;
}

/** A chain: serves wallet entries, "mines" every submitted transaction (covenant output visible after `visibleAfterPolls`). */
export class FakeChain implements ChannelChain {
  submits: SubmitTx[] = [];
  utxoCalls: string[] = [];
  failNextSubmit: Error | undefined;
  /** When set, `submit` answers with this id instead of the real one. */
  submitIdOverride: string | undefined;
  /** When true the transaction is accepted by `submit` but never appears (never mined). */
  neverMined = false;
  visibleAfterPolls = 0;
  #polls = 0;
  mined: ChannelUtxo | undefined;
  /** Set by a test to give this fake the optional `abandonEvidence` capability. */
  abandonEvidence?: (query: AbandonEvidenceQuery) => Promise<AbandonEvidence>;

  constructor(
    readonly kaspa: KaspaChannelWasm,
    public wallet: ChannelUtxo[],
    public rate = 1n,
  ) {}

  utxos(address: string): Promise<ChannelUtxo[]> {
    this.utxoCalls.push(address);
    if (address === walletKey().address) return Promise.resolve(this.wallet);
    if (this.mined === undefined) return Promise.resolve([]);
    this.#polls += 1;
    return Promise.resolve(this.#polls > this.visibleAfterPolls ? [this.mined] : []);
  }

  feerate(): Promise<bigint> {
    return Promise.resolve(this.rate);
  }

  submit(serialized: string): Promise<string> {
    if (this.failNextSubmit !== undefined) {
      const error = this.failNextSubmit;
      this.failNextSubmit = undefined;
      return Promise.reject(error);
    }
    const tx = this.kaspa.Transaction.deserializeFromSafeJSON(serialized);
    const txid = tx.id.toString();
    this.submits.push({ txid, serialized });
    if (!this.neverMined) this.#mine(tx.serializeToObject(), txid);
    return Promise.resolve(this.submitIdOverride ?? txid);
  }

  #mine(data: SerializedChannelTx, txid: string): void {
    const out = data.outputs[0];
    if (out === undefined) throw new Error("no output 0");
    const spk = String(out.scriptPublicKey);
    const covenant = out.covenant;
    this.mined = channelUtxoFromRpc({
        outpoint: { transactionId: txid, index: 0 },
        utxoEntry: {
          amount: String(out.value),
          scriptPublicKey: spk.length > 4 && /^[0-9a-f]+$/.test(spk) ? spk : { version: 0, script: spk },
          blockDaaScore: "5000",
          isCoinbase: false,
          covenantId: covenant === undefined || covenant === null ? null : String(covenant.covenantId),
        },
      });
  }
}

export interface GatewayCall {
  method: string;
  url: string;
  body: string | undefined;
}

export type GatewayReply = { status: number; body: unknown } | Error | ((request: Record<string, unknown>) => { status: number; body: unknown });

/** Scripted gateway `fetch`: params GET answers `params`, POSTs consume `posts` in order (the last repeats). */
export class FakeGateway {
  calls: GatewayCall[] = [];
  params: GatewayReply = { status: 200, body: paramsBody() };
  #posts: GatewayReply[] = [];
  get posts(): GatewayReply[] {
    return this.#posts;
  }
  /** Replacing the script restarts it from the first reply. */
  set posts(replies: GatewayReply[]) {
    this.#posts = replies;
    this.#postIndex = 0;
  }
  /** Filled by the test: the covenant id a 201 answers with. */
  channelId = "";
  #postIndex = 0;

  readonly fetch = (input: string, init?: RequestInit): Promise<Response> => {
    const method = init?.method ?? "GET";
    this.calls.push({ method, url: input, body: typeof init?.body === "string" ? init.body : undefined });
    const request = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : {};
    const price = (this.params instanceof Error || typeof this.params === "function" ? undefined : (this.params.body as Record<string, unknown>).price_sompi) as number | undefined;
    // A bare 201 (and `channel_id: "auto"`) answers like the gateway: the covenant id plus the slug and price it recorded.
    const created = { channel_id: this.channelId, slug: request.slug, price_sompi: price };
    const scripted = method === "GET" ? this.params : (this.posts[Math.min(this.#postIndex++, this.posts.length - 1)] ?? { status: 201, body: created });
    if (scripted instanceof Error) return Promise.reject(scripted);
    const reply = typeof scripted === "function" ? scripted(request) : scripted;
    const body = reply.status === 201 && (reply.body as { channel_id?: string }).channel_id === "auto" ? { ...created, ...(reply.body as object), channel_id: this.channelId } : reply.body;
    return Promise.resolve(new Response(typeof body === "string" ? body : JSON.stringify(body), { status: reply.status }));
  };

  get posted(): GatewayCall[] {
    return this.calls.filter((c) => c.method === "POST");
  }
}

/** A store that logs every save so tests can prove the write-ahead order. */
export class LoggingStore implements ChannelStore {
  readonly inner = new MemoryChannelStore();
  log: string[] = [];
  save(record: ChannelOpenRecord): Promise<void> {
    this.log.push(`save:${record.status}`);
    return this.inner.save(record);
  }
  load(id: string): Promise<ChannelOpenRecord | undefined> {
    return this.inner.load(id);
  }
  list(): Promise<ChannelOpenRecord[]> {
    return this.inner.list();
  }
}

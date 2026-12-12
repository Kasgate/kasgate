/** Loading and typing the optional Kaspa WASM SDK, and a UTXO provider on top of its wRPC client. */

import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { type KasGateNetwork, NETWORK_ID, NETWORK_TESTNET } from "./constants.js";
import { ConfigurationError, KasGateError } from "./errors.js";
import type { UtxoEntry } from "./payment.js";

/** Environment variable naming the folder of the official Rusty Kaspa WASM32 SDK for Node (contains kaspa.js). */
export const KASPA_WASM_PATH_ENV = "KASPA_WASM_PATH";
/** Where the official SDK is published: the Rusty Kaspa GitHub releases (kaspa-wasm32-sdk-v<version>.zip, folder nodejs/kaspa). */
export const KASPA_WASM_RELEASES_URL = "https://github.com/kaspanet/rusty-kaspa/releases";

export interface WasmAddress {
  toString(): string;
}

export interface WasmPrivateKey {
  toAddress(network: string): WasmAddress;
}

export interface WasmTransaction {
  readonly id: string;
  serializeToSafeJSON(): string;
}

export interface WasmPendingTransaction {
  readonly type: string;
  readonly feeAmount: bigint;
  readonly transaction: WasmTransaction;
  sign(keys: WasmPrivateKey[]): void;
}

export interface WasmGenerator {
  next(): Promise<WasmPendingTransaction | undefined | null>;
}

export interface WasmRpcClient {
  connect(): Promise<void>;
  disconnect(): Promise<void>;
  getUtxosByAddresses(request: { addresses: string[] }): Promise<{ entries: unknown[] }>;
}

/** The slice of the Kaspa WASM SDK this package uses. The real module satisfies it. */
export interface KaspaWasm {
  PrivateKey: new (secretHex: string) => WasmPrivateKey;
  Generator: new (settings: Record<string, unknown>) => WasmGenerator;
  Resolver: new () => unknown;
  RpcClient: new (config: { resolver?: unknown; url?: string; networkId: string }) => WasmRpcClient;
}

const WS_PACKAGE: string = "ws";
const REQUIRED_EXPORTS = ["PrivateKey", "Generator", "Resolver", "RpcClient"] as const;

let cached: Promise<KaspaWasm> | undefined;

function missingSdk(cause: unknown): ConfigurationError {
  return new ConfigurationError(
    `paying needs the official Kaspa WASM SDK (v2.1.0 or newer, from ${KASPA_WASM_RELEASES_URL}): unzip kaspa-wasm32-sdk and set ${KASPA_WASM_PATH_ENV} to its nodejs/kaspa folder, or pass the loaded module as the "kaspa" option`,
    { cause },
  );
}

function ensureWebSocket(): Promise<void> {
  if (typeof globalThis.WebSocket === "function") return Promise.resolve();
  return import(/* @vite-ignore */ WS_PACKAGE).then(
    (mod: { default?: unknown; WebSocket?: unknown }) => {
      (globalThis as { WebSocket?: unknown }).WebSocket = mod.WebSocket ?? mod.default;
    },
    (cause: unknown) => {
      throw new ConfigurationError(
        'the Kaspa RPC client needs a global WebSocket: use Node 22+ or run "npm install ws"',
        { cause },
      );
    },
  );
}

export function loadKaspa(provided?: KaspaWasm): Promise<KaspaWasm> {
  if (provided !== undefined) return Promise.resolve(provided);
  const folder = process.env[KASPA_WASM_PATH_ENV];
  if (folder === undefined || folder.trim() === "") return Promise.reject(missingSdk(new Error(`${KASPA_WASM_PATH_ENV} is not set`)));
  cached ??= import(/* @vite-ignore */ pathToFileURL(resolve(folder.trim(), "kaspa.js")).href).then(
    (mod: { default?: unknown }) => {
      const api = ((mod.default as object | undefined) ?? mod) as Partial<KaspaWasm>;
      for (const name of REQUIRED_EXPORTS) {
        if (api[name] === undefined) {
          throw missingSdk(new Error(`the SDK module does not export ${name}`));
        }
      }
      return api as KaspaWasm;
    },
    (cause: unknown) => {
      cached = undefined;
      throw missingSdk(cause);
    },
  );
  return cached;
}

function bigintToString(_key: string, value: unknown): unknown {
  return typeof value === "bigint" ? value.toString() : value;
}

interface RpcEntryJson {
  entry?: {
    address?: unknown;
    outpoint?: { transactionId?: unknown; index?: unknown };
    amount?: unknown;
    scriptPublicKey?: { version?: unknown; script?: unknown } | string;
    blockDaaScore?: unknown;
    isCoinbase?: unknown;
  };
}

/** Converts one wRPC UTXO entry (an SDK object or its JSON form) to this package's `UtxoEntry`. */
export function utxoFromRpc(raw: unknown): UtxoEntry {
  const json = JSON.parse(JSON.stringify(raw, bigintToString)) as RpcEntryJson & NonNullable<RpcEntryJson["entry"]>;
  const e = { ...json, ...(json.entry ?? {}) };
  const txId = e.outpoint?.transactionId;
  const index = e.outpoint?.index;
  if (typeof txId !== "string" || typeof index !== "number" || (typeof e.amount !== "string" && typeof e.amount !== "number")) {
    throw new KasGateError("the Kaspa node returned a malformed UTXO entry");
  }
  const spk = e.scriptPublicKey;
  let script: { version: number; script: string } | undefined;
  if (typeof spk === "string") {
    script = { version: Number.parseInt(spk.slice(0, 4), 16), script: spk.slice(4) };
  } else if (spk !== undefined && typeof spk.script === "string") {
    script = { version: Number(spk.version ?? 0), script: spk.script };
  }
  return {
    outpoint: { transactionId: txId, index },
    amount: BigInt(e.amount),
    ...(script !== undefined ? { scriptPublicKey: script } : {}),
    ...(typeof e.address === "string" ? { address: e.address } : {}),
    blockDaaScore: BigInt(typeof e.blockDaaScore === "string" || typeof e.blockDaaScore === "number" ? e.blockDaaScore : 0),
    isCoinbase: e.isCoinbase === true,
  };
}

/**
 * A node error as a short string that can never carry a keyed RPC endpoint: the configured URL (and any other
 * ws/http(s) URL in the text) is replaced by "<rpc-url>", and the text is capped at 300 characters.
 */
export function scrubRpcError(cause: unknown, rpcUrl?: string): string {
  let text = cause instanceof Error ? cause.message : String(cause);
  if (rpcUrl !== undefined && rpcUrl.length > 0) text = text.split(rpcUrl).join("<rpc-url>");
  text = text.replace(/\b(?:wss?|https?):\/\/[^\s"'<>)]+/gi, "<rpc-url>");
  return text.length > 300 ? `${text.slice(0, 300)}...` : text;
}

export interface RpcUtxoProviderOptions {
  /** Explicit wRPC URL; default: the public Resolver for `network`. */
  rpcUrl?: string;
  /** `kaspa:testnet-10` (default) or `kaspa:mainnet`. */
  network?: KasGateNetwork;
  kaspa?: KaspaWasm;
}

/** Fetches confirmed UTXOs over wRPC. Connects per call and disconnects, so no socket keeps the process alive. */
export function createRpcUtxoProvider(options: RpcUtxoProviderOptions = {}): (address: string) => Promise<UtxoEntry[]> {
  return async (address) => {
    const kaspa = await loadKaspa(options.kaspa);
    await ensureWebSocket();
    const networkId = NETWORK_ID[options.network ?? NETWORK_TESTNET];
    const rpc = new kaspa.RpcClient(
      options.rpcUrl !== undefined ? { url: options.rpcUrl, networkId } : { resolver: new kaspa.Resolver(), networkId },
    );
    try {
      await rpc.connect();
      const response = await rpc.getUtxosByAddresses({ addresses: [address] });
      return response.entries.map(utxoFromRpc);
    } catch (cause) {
      if (cause instanceof KasGateError) throw cause;
      throw new KasGateError(`cannot read UTXOs from a Kaspa node: ${scrubRpcError(cause, options.rpcUrl)}`);
    } finally {
      await rpc.disconnect().catch(() => undefined);
    }
  };
}

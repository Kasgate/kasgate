/** A mocked gateway + seller for kasgate-private-402-v1 tests. Throwaway keys only. */
import { schnorr } from "@noble/curves/secp256k1.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, hexToBytes } from "@noble/hashes/utils.js";
import { vi } from "vitest";
import { encodeHeader } from "../src/protocol.js";
import {
  HEADER_PRIVATE_INDEX,
  HEADER_REQUEST_TARGET,
  parseEnvelope,
  private402Kid,
  type Private402Key,
} from "../src/private402.js";
import { private402Seller, type Private402Handler, type Private402RawResponse } from "../src/private402-seller.js";
import { RECEIPT_TAG, jcsDumps, normalizeRequestTarget, requestSha256, taggedHash } from "../src/receipt.js";
import { x25519 } from "@noble/curves/ed25519.js";
import { challenge } from "./helpers.js";

export const GATEWAY = "https://gateway.test";
export const ENDPOINT = GATEWAY + "/p/demo";
export const TXID = "ef".repeat(32);
const GATEWAY_RECEIPT_SECRET = hexToBytes("44".repeat(32));
export const GATEWAY_RECEIPT_PUBKEY = bytesToHex(schnorr.getPublicKey(GATEWAY_RECEIPT_SECRET));
const KEY_ID = "aa".repeat(32);

export const OMIT = Symbol("omit");
type Copy = unknown | typeof OMIT;

export function sellerKeypair(): { secretKey: Uint8Array; key: Private402Key } {
  const secretKey = x25519.utils.randomSecretKey();
  const pub = x25519.getPublicKey(secretKey);
  return { secretKey, key: { v: 1, pubkey: bytesToHex(pub), kid: private402Kid(pub) } };
}

export interface SeenRequest {
  path: string;
  method: string;
  headers: Headers;
  body: Uint8Array;
}

export interface GatewayOptions {
  /** The seller's key; null makes the endpoint non-private. */
  seller: { secretKey: Uint8Array; key: Private402Key } | null;
  handler?: Private402Handler;
  directoryCopy?: Copy;
  catalogCopy?: Copy;
  headerCopy?: Copy;
  bodyCopy?: Copy;
  directoryStatus?: number;
  catalogStatus?: number;
  /** Omit the PAYMENT-REQUIRED header (prepaid_only style 402: terms and key only in the body). */
  noPaymentRequiredHeader?: boolean;
  /** A 402 with neither PAYMENT-REQUIRED nor payable terms in the body (the key stays in the body). */
  noTerms?: boolean;
  /** Add X-KasGate-Request-Target upstream (default true). */
  addTarget?: boolean;
  /** Rewrite what the seller returned before the gateway relays it (an active gateway, out of 4A scope). */
  afterSeller?: (out: Private402RawResponse, call: number) => Private402RawResponse;
}

export const defaultHandler: Private402Handler = async (request) =>
  new Response(JSON.stringify({ ok: true, method: request.method }), {
    status: 200,
    headers: { "content-type": "application/json", "x-seller-secret": "dropped" },
  });

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });
}

function signReceipt(fields: Record<string, string | number>): Record<string, string | number> {
  const prehash = taggedHash(RECEIPT_TAG, jcsDumps(fields));
  return { ...fields, gateway_signature: bytesToHex(schnorr.sign(prehash, GATEWAY_RECEIPT_SECRET)) };
}

export function mockGateway(options: GatewayOptions) {
  const seen: SeenRequest[] = [];
  const sellerSeen: Request[] = [];
  let paidCalls = 0;
  const published = options.seller?.key ?? null;
  const pick = (value: Copy | undefined): Copy => (value === undefined ? (published ?? OMIT) : value);
  const handler = options.handler ?? defaultHandler;
  const seller =
    options.seller === null
      ? null
      : private402Seller({
          secretKey: options.seller.secretKey,
          handler: async (request) => {
            sellerSeen.push(request.clone());
            return handler(request);
          },
        });

  const handle = async (method: string, url: URL, headers: Headers, body: Uint8Array): Promise<Response> => {
    seen.push({ path: url.pathname + url.search, method, headers, body });
    if (url.pathname === "/v1/directory") {
      if (options.directoryStatus !== undefined) return json(options.directoryStatus, { error: "x" });
      const entry: Record<string, unknown> = { slug: "demo", name: "Demo" };
      const copy = pick(options.directoryCopy);
      if (copy !== OMIT) entry.private402 = copy;
      return json(200, { network: "kaspa:testnet-10", min_output_sompi: 20_000_000, endpoints: [{ slug: "other" }, entry] });
    }
    if (url.pathname === "/v1/catalog/demo") {
      if (options.catalogStatus !== undefined) return json(options.catalogStatus, { error: "endpoint_not_found" });
      const item: Record<string, unknown> = { slug: "demo", name: "Demo" };
      const copy = pick(options.catalogCopy);
      if (copy !== OMIT) item.private402 = copy;
      return json(200, item);
    }
    if (!url.pathname.startsWith("/p/demo")) return json(404, { error: "endpoint_not_found" });
    const encrypted = headers.get("x-kasgate-encrypted") === "1";
    if (encrypted) {
      if (published === null) return json(400, { error: "private_not_enabled", message: "x" });
      try {
        const envelope = parseEnvelope(body, { rejectUnknownFields: false });
        if (envelope.kid !== published.kid) throw new Error("kid");
      } catch {
        return json(400, { error: "private_envelope_invalid", message: "bad envelope" });
      }
    }
    if (!headers.has("PAYMENT-SIGNATURE")) {
      const entry = challenge();
      const extensions: Record<string, unknown> = {};
      const headerCopy = pick(options.headerCopy);
      const bodyCopy = pick(options.bodyCopy);
      const header: Record<string, unknown> = {
        resource: { url: url.toString(), description: "" },
        accepts: [entry],
        ...entry,
      };
      if (headerCopy !== OMIT) header.extensions = { kasgate: { private402: headerCopy } };
      const payload: Record<string, unknown> = options.noTerms
        ? { error: "payment_required" }
        : { error: "payment_required", x402Version: 2, accepts: [entry] };
      if (bodyCopy !== OMIT) extensions.kasgate = { private402: bodyCopy };
      if (bodyCopy !== OMIT) payload.extensions = extensions;
      return json(402, payload, options.noPaymentRequiredHeader || options.noTerms ? {} : { "PAYMENT-REQUIRED": encodeHeader(header) });
    }
    paidCalls += 1;
    if (seller === null) return json(200, { plaintext: true });
    const target = normalizeRequestTarget(url.pathname + url.search);
    const forwarded = new Headers(headers);
    forwarded.delete("PAYMENT-SIGNATURE");
    forwarded.delete(HEADER_REQUEST_TARGET);
    forwarded.delete(HEADER_PRIVATE_INDEX);
    if (encrypted && options.addTarget !== false) forwarded.set(HEADER_REQUEST_TARGET, target);
    let out = await seller.raw({ method, url: "http://seller.test" + url.pathname + url.search, headers: forwarded, body });
    if (options.afterSeller) out = options.afterSeller(out, paidCalls);
    const responseSha = bytesToHex(sha256(out.body));
    const receipt = signReceipt({
      endpoint_slug: "demo",
      key_id: KEY_ID,
      request_sha256: requestSha256(method, target, body),
      response_sha256: responseSha,
      response_status: out.status,
      scheme: "kasgate-receipt-v1",
      settled_at: new Date().toISOString(),
      txid: TXID,
    });
    const relayed = new Headers(out.headers);
    relayed.set(
      "PAYMENT-RESPONSE",
      encodeHeader({
        txId: TXID,
        settled: true,
        network: "kaspa:testnet-10",
        usdValueAtSettlement: "1.23456789",
        extensions: { kasgate: { receipt } },
      }),
    );
    relayed.set("X-KasGate-Response-Hash", responseSha);
    return new Response(out.body, { status: out.status, headers: relayed });
  };

  const fetchImpl = vi.fn(async (input: string, init?: RequestInit) => {
    const raw = init?.body;
    const body =
      raw === undefined || raw === null
        ? new Uint8Array()
        : typeof raw === "string"
          ? new TextEncoder().encode(raw)
          : new Uint8Array(raw as Uint8Array);
    return handle((init?.method ?? "GET").toUpperCase(), new URL(String(input)), new Headers(init?.headers), body);
  });

  return {
    fetch: fetchImpl as unknown as typeof fetch,
    handle,
    seen,
    sellerSeen,
    proxied: () => seen.filter((r) => r.path.startsWith("/p/")),
    paidCalls: () => paidCalls,
  };
}

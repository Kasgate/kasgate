/**
 * private402Seller: a reference seller-side helper for kasgate-private-402-v1.
 *
 * For a request with `X-KasGate-Encrypted: 1` it decrypts the envelope with the
 * seller's X25519 private key, calls the handler with the plaintext request,
 * buffers the whole response and returns it encrypted to the buyer. Requests
 * without that header pass through to the handler unchanged. It never logs
 * bodies, envelopes or plaintext.
 *
 * An encrypted GET carries its envelope in the HTTP body, which a WHATWG
 * `Request` cannot hold. Use `seller.node(req, res)` (node:http) or
 * `seller.raw(...)` for the incoming side; the fetch-style call works for
 * methods that can carry a body.
 */

import type { IncomingMessage, ServerResponse } from "node:http";
import { bytesToHex } from "@noble/hashes/utils.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { PrivateEnvelopeError } from "./errors.js";
import {
  ENCRYPTED_CONTENT_TYPE,
  HEADER_ENCRYPTED,
  HEADER_REQUEST_TARGET,
  isEncrypted,
  openRequest,
  parseEnvelope,
  private402Kid,
  sealResponse,
  x25519PublicKey,
  x25519Shared,
  type OpenedRequest,
  type Private402Key,
  type PrivatePlaintext,
} from "./private402.js";

/** The plaintext upstream: receives the decrypted request, returns the plaintext response. */
export type Private402Handler = (request: Request) => Response | Promise<Response>;

/** A request as received, with its body bytes (any method, including GET). */
export interface Private402RawRequest {
  method: string;
  /** Absolute URL of the request. */
  url: string;
  headers: Headers;
  body: Uint8Array;
}

export interface Private402RawResponse {
  status: number;
  headers: Headers;
  body: Uint8Array;
}

export interface Private402SellerOptions {
  /**
   * Path of a local file holding the seller's X25519 private key: 64 hex
   * characters (surrounding whitespace ignored) or exactly 32 raw bytes. Read
   * once, on first use. Give exactly one of keyFile and secretKey.
   */
  keyFile?: string;
  /** The seller's X25519 private key as 32 bytes. */
  secretKey?: Uint8Array;
  /** The upstream handler that serves plaintext requests. */
  handler: Private402Handler;
  /** Largest request body `node()` reads (default 10 MiB, the gateway's MAX_REQUEST_BODY_BYTES). */
  maxRequestBytes?: number;
}

export interface Private402Seller {
  /** Fetch-style entry. A WHATWG Request cannot carry a GET body: serve encrypted GETs with node() or raw(). */
  (request: Request): Promise<Response>;
  /** Framework-neutral entry over raw method, URL, headers and body bytes. */
  raw(request: Private402RawRequest): Promise<Private402RawResponse>;
  /** node:http entry: reads the whole body (any method) and writes the buffered response. */
  node(req: IncomingMessage, res: ServerResponse): Promise<void>;
  /** The published `{v, pubkey, kid}` for this seller key. */
  publicKey(): Promise<Private402Key>;
}

const HEX_KEY_RE = /^[0-9a-fA-F]{64}$/;
const DEFAULT_MAX_REQUEST_BYTES = 10 * 1024 * 1024;
/** Methods whose WHATWG Request cannot carry a body. */
const BODYLESS = new Set(["GET", "HEAD"]);
/** Statuses whose WHATWG Response must have a null body. */
const NULL_BODY_STATUS = new Set([101, 103, 204, 205, 304]);
/** Upstream statuses answered as HTTP 200 with an empty b and upstream-status. */
const NO_CONTENT_STATUS = new Set([204, 205, 304]);

/** Read a seller X25519 private key from a local file (64 hex characters, or exactly 32 raw bytes). */
export async function loadPrivate402SecretKey(path: string): Promise<Uint8Array> {
  if (typeof path !== "string" || path.length === 0) {
    throw new PrivateEnvelopeError("keyFile must be a non-empty path");
  }
  const { readFile, stat } = await import("node:fs/promises");
  const raw = new Uint8Array(await readFile(path));
  await warnIfShared(path, stat);
  if (raw.length === 32) {
    if (raw.every((b) => HEX_BYTE.has(b))) {
      throw new PrivateEnvelopeError(
        "keyFile is 32 bytes of hex characters: it looks like a truncated hex key (a hex key is 64 characters)",
      );
    }
    return raw;
  }
  const text = new TextDecoder().decode(raw).trim();
  if (!HEX_KEY_RE.test(text)) {
    throw new PrivateEnvelopeError("keyFile must hold 64 hex characters or 32 raw bytes");
  }
  const out = new Uint8Array(32);
  for (let i = 0; i < 32; i += 1) out[i] = Number.parseInt(text.slice(i * 2, i * 2 + 2), 16);
  return out;
}

/** ASCII codes of 0-9, a-f, A-F. */
const HEX_BYTE = new Set(Array.from("0123456789abcdefABCDEF", (ch) => ch.charCodeAt(0)));

/** Warn (never with key bytes) when the key file is readable by group or others. Skipped on Windows. */
async function warnIfShared(path: string, stat: (p: string) => Promise<{ mode: number }>): Promise<void> {
  const platform = (globalThis as { process?: { platform?: string } }).process?.platform;
  if (platform === "win32") return;
  const { mode } = await stat(path);
  if ((mode & 0o077) !== 0) {
    console.warn(
      `private402Seller: the seller key file ${JSON.stringify(path)} is readable by group or others (mode ${(mode & 0o777).toString(8)}); run chmod 600 on it`,
    );
  }
}

/** RFC 9110 token, the shape of an HTTP method. */
const TOKEN_RE = /^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/;
/** Methods the envelope AAD can carry (letters only). */
const AAD_METHOD_RE = /^[A-Za-z]+$/;
/** Letters-only methods the envelope still refuses: the buyer never sends HEAD or OPTIONS, and TRACE and CONNECT cannot be a WHATWG Request. */
const UNSUPPORTED_METHODS = new Set(["HEAD", "OPTIONS", "TRACE", "CONNECT"]);

function internalError(): PrivatePlaintext {
  return {
    contentType: "application/json",
    upstreamStatus: null,
    body: new TextEncoder().encode(JSON.stringify({ error: "internal_error", message: "the seller failed to answer" })),
  };
}

function isHttpUrl(url: string): boolean {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

class BodyTooLarge extends Error {}

/** Read a WHATWG body stream, stopping past `limit` bytes. */
async function readLimited(request: Request, limit: number): Promise<Uint8Array> {
  const declared = request.headers.get("content-length");
  if (declared !== null && /^[0-9]+$/.test(declared) && Number(declared) > limit) throw new BodyTooLarge();
  if (request.body === null) return new Uint8Array(0);
  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.length;
    if (size > limit) {
      await reader.cancel().catch(() => undefined);
      throw new BodyTooLarge();
    }
    chunks.push(value);
  }
  return concatBytes(chunks, size);
}

function concatBytes(chunks: Uint8Array[], size: number): Uint8Array {
  const out = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.length;
  }
  return out;
}

function plainError(status: number, error: string, message: string): Private402RawResponse {
  return {
    status,
    headers: new Headers({ "content-type": "application/json" }),
    body: new TextEncoder().encode(JSON.stringify({ error, message })),
  };
}

type ResponseBinding = Pick<OpenedRequest, "method" | "target" | "kid" | "epk" | "envelopeSha256">;

function encrypted(
  secretKey: Uint8Array,
  bound: ResponseBinding,
  status: number,
  plaintext: PrivatePlaintext,
): Private402RawResponse {
  const body = sealResponse({
    sellerSecretKey: secretKey,
    method: bound.method,
    target: bound.target,
    kid: bound.kid,
    epk: bound.epk,
    requestEnvelopeSha256: bound.envelopeSha256,
    status,
    plaintext,
  });
  return {
    status,
    headers: new Headers({ "content-type": ENCRYPTED_CONTENT_TYPE, [HEADER_ENCRYPTED]: "1" }),
    body,
  };
}

function envelopeInvalid(): PrivatePlaintext {
  return {
    contentType: "application/json",
    upstreamStatus: null,
    body: new TextEncoder().encode(
      JSON.stringify({ error: "private_envelope_invalid", message: "the request envelope cannot be opened" }),
    ),
  };
}

/** The buyer epk when an encrypted error can be built: the envelope parses (unknown fields aside), the kid is ours, and the DH is not all-zero. */
function answerableEpk(envelopeBytes: Uint8Array, kid: string, secretKey: Uint8Array): Uint8Array | null {
  try {
    const parsed = parseEnvelope(envelopeBytes, { rejectUnknownFields: false });
    if (parsed.kid !== kid) return null;
    x25519Shared(secretKey, parsed.epk);
    return parsed.epk;
  } catch {
    return null;
  }
}

function toResponse(raw: Private402RawResponse): Response {
  return new Response(NULL_BODY_STATUS.has(raw.status) ? null : raw.body, { status: raw.status, headers: raw.headers });
}

/**
 * Build the seller-side Private 402 wrapper.
 *
 * - The AAD target comes only from `X-KasGate-Request-Target`. When it is
 *   missing the reply is a plaintext 400 `private_request_target_missing`
 *   (without the target no response can be encrypted).
 * - Unknown envelope fields, AEAD failure or a bad `h` return an encrypted 400
 *   `private_envelope_invalid`. An envelope that cannot be parsed at all, or
 *   whose kid is not this seller's, gets that error as plaintext, because no
 *   response the buyer can open can be built from it.
 * - An upstream 1xx, 204, 205 or 304 is returned as HTTP 200 with an empty `b` and
 *   `h["upstream-status"]`. Response headers other than content-type are dropped.
 * - A handler 402 on an opened request is an application response: it is returned
 *   as HTTP 200 with an encrypted envelope that keeps the handler body and content-type
 *   and sets h["upstream-status"] to "402". Only a gateway 402 (the payment challenge,
 *   before a request is opened) is plaintext.
 * - It never throws or rejects: a method that is not an HTTP token or a URL that
 *   cannot be parsed is a plaintext 400 `bad_request`; a method the envelope
 *   cannot carry (letters only, and not HEAD, OPTIONS, TRACE or CONNECT) is a plaintext 400 `private_method_unsupported`; a handler
 *   failure is an encrypted 500 `internal_error` once the request was opened,
 *   otherwise a plaintext 500.
 */
export function private402Seller(options: Private402SellerOptions): Private402Seller {
  if (typeof options !== "object" || options === null || typeof options.handler !== "function") {
    throw new PrivateEnvelopeError("private402Seller needs a handler function");
  }
  const hasFile = options.keyFile !== undefined;
  const hasKey = options.secretKey !== undefined;
  if (hasFile === hasKey) throw new PrivateEnvelopeError("give exactly one of keyFile and secretKey");
  if (hasKey && !(options.secretKey instanceof Uint8Array && options.secretKey.length === 32)) {
    throw new PrivateEnvelopeError("secretKey must be 32 bytes");
  }
  if (hasFile && (typeof options.keyFile !== "string" || options.keyFile.length === 0)) {
    throw new PrivateEnvelopeError("keyFile must be a non-empty path");
  }
  const maxRequestBytes = options.maxRequestBytes ?? DEFAULT_MAX_REQUEST_BYTES;
  if (typeof maxRequestBytes !== "number" || !Number.isSafeInteger(maxRequestBytes) || maxRequestBytes < 1) {
    throw new PrivateEnvelopeError("maxRequestBytes must be a positive integer");
  }
  const handler = options.handler;
  const fixedKey = hasKey ? Uint8Array.from(options.secretKey!) : undefined;
  let keyPromise: Promise<Uint8Array> | undefined;
  const secret = (): Promise<Uint8Array> => {
    keyPromise ??= fixedKey !== undefined ? Promise.resolve(fixedKey) : loadPrivate402SecretKey(options.keyFile!);
    return keyPromise;
  };

  /** Encryption context once a response the buyer can open can be built. */
  type Bound = { secretKey: Uint8Array; bound: ResponseBinding };

  const answer = async (request: Private402RawRequest, opened: (ctx: Bound) => void): Promise<Private402RawResponse> => {
    if (typeof request.method !== "string" || !TOKEN_RE.test(request.method)) {
      return plainError(400, "bad_request", "the request method is not an HTTP token");
    }
    if (typeof request.url !== "string" || !isHttpUrl(request.url)) {
      return plainError(400, "bad_request", "the request URL cannot be parsed");
    }
    const method = request.method.toUpperCase();
    if (!isEncrypted(request.headers)) {
      const passthrough = await handler(
        new Request(request.url, {
          method: request.method,
          headers: request.headers,
          ...(BODYLESS.has(method) || request.body.length === 0 ? {} : { body: request.body }),
        }),
      );
      return {
        status: passthrough.status,
        headers: passthrough.headers,
        body: new Uint8Array(await passthrough.arrayBuffer()),
      };
    }
    if (!AAD_METHOD_RE.test(request.method) || UNSUPPORTED_METHODS.has(method)) {
      return plainError(400, "private_method_unsupported", "this method cannot be carried by a Private 402 envelope");
    }
    const secretKey = await secret();
    const target = request.headers.get(HEADER_REQUEST_TARGET);
    if (target === null || !target.startsWith("/")) {
      return plainError(
        400,
        "private_request_target_missing",
        "X-KasGate-Request-Target is required to open and answer an encrypted request",
      );
    }
    const kid = private402Kid(x25519PublicKey(secretKey));
    let openedRequest: OpenedRequest;
    try {
      openedRequest = openRequest({ sellerSecretKey: secretKey, method, target, envelopeBytes: request.body });
    } catch (err) {
      if (!(err instanceof PrivateEnvelopeError)) throw err;
      const epk = answerableEpk(request.body, kid, secretKey);
      if (epk === null) return plainError(400, "private_envelope_invalid", "the request envelope cannot be opened");
      const bound = { method, target, kid, epk, envelopeSha256: bytesToHex(sha256(request.body)) };
      opened({ secretKey, bound });
      return encrypted(secretKey, bound, 400, envelopeInvalid());
    }
    opened({ secretKey, bound: openedRequest });
    const body = openedRequest.plaintext.body;
    if (BODYLESS.has(method) && body.length > 0) return encrypted(secretKey, openedRequest, 400, envelopeInvalid());
    const headers = new Headers(request.headers);
    headers.delete(HEADER_ENCRYPTED);
    headers.delete("content-length");
    if (openedRequest.plaintext.contentType !== null) headers.set("content-type", openedRequest.plaintext.contentType);
    else headers.delete("content-type");
    const upstream = await handler(
      new Request(request.url, {
        method: request.method,
        headers,
        ...(BODYLESS.has(method) || body.length === 0 ? {} : { body }),
      }),
    );
    const upstreamBody = new Uint8Array(await upstream.arrayBuffer());
    // A handler 402 is an application response, not a payment challenge: carry it inside a 200 so the
    // buyer (and the gateway) never read it as a challenge to pay again.
    if (upstream.status === 402) {
      return encrypted(secretKey, openedRequest, 200, {
        contentType: upstream.headers.get("content-type"),
        upstreamStatus: "402",
        body: upstreamBody,
      });
    }
    const noContent = NO_CONTENT_STATUS.has(upstream.status) || upstream.status < 200;
    return encrypted(secretKey, openedRequest, noContent ? 200 : upstream.status, {
      contentType: noContent ? null : upstream.headers.get("content-type"),
      upstreamStatus: noContent ? String(upstream.status) : null,
      body: noContent ? new Uint8Array(0) : upstreamBody,
    });
  };

  /** Never throws: a failure after the request was opened is an encrypted 500, otherwise a plaintext 500. */
  const raw = async (request: Private402RawRequest): Promise<Private402RawResponse> => {
    let ctx: Bound | undefined;
    try {
      return await answer(request, (c) => {
        ctx = c;
      });
    } catch {
      if (ctx !== undefined) {
        try {
          return encrypted(ctx.secretKey, ctx.bound, 500, internalError());
        } catch {
          /* fall through to plaintext */
        }
      }
      return plainError(500, "internal_error", "the seller failed to answer");
    }
  };

  const seller = (async (request: Request): Promise<Response> => {
    let body: Uint8Array;
    try {
      body = await readLimited(request, maxRequestBytes);
    } catch (err) {
      if (err instanceof BodyTooLarge) {
        return toResponse(plainError(413, "payload_too_large", "request body exceeds the seller limit"));
      }
      return toResponse(plainError(400, "bad_request", "the request body cannot be read"));
    }
    return toResponse(await raw({ method: request.method, url: request.url, headers: request.headers, body }));
  }) as Private402Seller;
  seller.raw = raw;
  seller.node = async (req: IncomingMessage, res: ServerResponse): Promise<void> => {
    const send = (out: Private402RawResponse, close = false): void => {
      const outHeaders: Record<string, string> = {};
      out.headers.forEach((value, key) => {
        outHeaders[key] = value;
      });
      if (close) outHeaders.connection = "close";
      const nullBody = NULL_BODY_STATUS.has(out.status);
      delete outHeaders["transfer-encoding"];
      if (!nullBody) outHeaders["content-length"] = String(out.body.length);
      res.writeHead(out.status, outHeaders);
      res.end(nullBody ? undefined : out.body);
    };
    try {
      const chunks: Uint8Array[] = [];
      let size = 0;
      for await (const chunk of req) {
        const bytes = typeof chunk === "string" ? new TextEncoder().encode(chunk) : new Uint8Array(chunk as Uint8Array);
        size += bytes.length;
        if (size > maxRequestBytes) {
          send(plainError(413, "payload_too_large", "request body exceeds the seller limit"), true);
          return;
        }
        chunks.push(bytes);
      }
      const body = concatBytes(chunks, size);
      const headers = new Headers();
      try {
        for (let i = 0; i + 1 < req.rawHeaders.length; i += 2) headers.append(req.rawHeaders[i]!, req.rawHeaders[i + 1]!);
      } catch {
        send(plainError(400, "bad_request", "the request headers cannot be parsed"));
        return;
      }
      const host = req.headers.host ?? "localhost";
      send(await raw({ method: req.method ?? "", url: "http://" + host + (req.url ?? "/"), headers, body }));
    } catch {
      try {
        if (!res.headersSent) send(plainError(500, "internal_error", "the seller failed to answer"), true);
        else res.destroy();
      } catch {
        res.destroy();
      }
    }
  };
  seller.publicKey = async () => {
    const pub = x25519PublicKey(await secret());
    return { v: 1, pubkey: bytesToHex(pub), kid: private402Kid(pub) };
  };
  return seller;
}

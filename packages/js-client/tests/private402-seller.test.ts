import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { chacha20poly1305 } from "@noble/ciphers/chacha.js";
import { x25519 } from "@noble/curves/ed25519.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, randomBytes } from "@noble/hashes/utils.js";
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { KasGateClient } from "../src/client.js";
import { PrivateEnvelopeError } from "../src/errors.js";
import {
  ENCRYPTED_CONTENT_TYPE,
  b64urlEncode,
  encodeEnvelope,
  openResponse,
  requestAad,
  requestKey,
  sealRequest,
  x25519Shared,
  type SealedRequest,
} from "../src/private402.js";
import { loadPrivate402SecretKey, private402Seller, type Private402Handler } from "../src/private402-seller.js";
import { nodeHttpFetch } from "../src/private402-transport.js";
import { PAYER_KEY, fakePaymentBuilder, utxo } from "./helpers.js";
import { GATEWAY_RECEIPT_PUBKEY, mockGateway, sellerKeypair } from "./private402-helpers.js";

const seller = sellerKeypair();
const enc = (text: string) => new TextEncoder().encode(text);

function sealed(method = "POST", target = "/p/demo?x=1", body = enc('{"q":1}'), contentType: string | null = "application/json") {
  return sealRequest({ sellerPubkey: seller.key.pubkey, kid: seller.key.kid, method, target, body, contentType });
}

function incoming(s: SealedRequest, target: string | null = s.target, body: Uint8Array = s.envelopeBytes, encrypted = "1") {
  const headers = new Headers({ "content-type": ENCRYPTED_CONTENT_TYPE, "X-KasGate-Encrypted": encrypted, "x-other": "kept" });
  if (target !== null) headers.set("X-KasGate-Request-Target", target);
  return { method: s.method, url: "http://seller.test" + (target ?? "/"), headers, body };
}

function withSha(s: SealedRequest, bytes: Uint8Array): SealedRequest {
  return { ...s, envelopeBytes: bytes, envelopeSha256: bytesToHex(sha256(bytes)) };
}

/** Encrypt an arbitrary inner plaintext to the seller, so a bad h reaches the seller intact. */
function sealRawInner(method: string, target: string, inner: string): SealedRequest {
  const esk = x25519.utils.randomSecretKey();
  const epk = x25519.getPublicKey(esk);
  const pub = x25519.getPublicKey(seller.secretKey);
  const key = requestKey(x25519Shared(esk, pub), epk, pub);
  const n = randomBytes(12);
  const ct = chacha20poly1305(key, n, requestAad(method, target, seller.key.kid)).encrypt(enc(inner));
  const envelopeBytes = encodeEnvelope({ v: 1, kid: seller.key.kid, epk, n, ct });
  return {
    envelopeBytes,
    envelopeSha256: bytesToHex(sha256(envelopeBytes)),
    method,
    target,
    kid: seller.key.kid,
    sellerPubkey: pub,
    epk,
    ephemeralSecretKey: esk,
  };
}

const echo: Private402Handler = async (request) =>
  new Response(JSON.stringify({ method: request.method, ct: request.headers.get("content-type"), body: await request.text() }), {
    status: 201,
    headers: { "content-type": "application/json", "set-cookie": "s=1", "x-upstream": "dropped" },
  });

describe("private402Seller", () => {
  const consoleSpies: ReturnType<typeof vi.spyOn>[] = [];
  beforeAll(() => {
    for (const method of ["log", "info", "warn", "error", "debug"] as const) {
      consoleSpies.push(vi.spyOn(console, method));
    }
  });
  afterEach(() => {
    for (const spy of consoleSpies) expect(spy).not.toHaveBeenCalled();
  });
  afterAll(() => {
    for (const spy of consoleSpies) spy.mockRestore();
  });

  it("decrypts the request, calls the handler with plaintext and encrypts the buffered response", async () => {
    const handler = vi.fn(echo);
    const s = sealed();
    const helper = private402Seller({ secretKey: seller.secretKey, handler });
    const out = await helper.raw(incoming(s));
    expect(out.status).toBe(201);
    expect([...out.headers.keys()].sort()).toEqual(["content-type", "x-kasgate-encrypted"]);
    expect(out.headers.get("content-type")).toBe(ENCRYPTED_CONTENT_TYPE);
    expect(out.headers.get("X-KasGate-Encrypted")).toBe("1");
    const plain = openResponse(s, 201, out.body);
    expect(plain.contentType).toBe("application/json");
    expect(JSON.parse(new TextDecoder().decode(plain.body))).toEqual({ method: "POST", ct: "application/json", body: '{"q":1}' });
    const inner = handler.mock.calls[0]![0];
    expect(inner.headers.get("x-kasgate-encrypted")).toBeNull();
    expect(inner.headers.get("x-other")).toBe("kept");
    expect((await helper.publicKey()).kid).toBe(seller.key.kid);
  });

  it("reads the key from a local file holding 64 hex characters or 32 raw bytes", async () => {
    const dir = mkdtempSync(join(tmpdir(), "kg-p402-"));
    try {
      const hexFile = join(dir, "seller.hex");
      writeFileSync(hexFile, bytesToHex(seller.secretKey) + "\n", { mode: 0o600 });
      const rawFile = join(dir, "seller.bin");
      writeFileSync(rawFile, seller.secretKey, { mode: 0o600 });
      const badFile = join(dir, "bad");
      writeFileSync(badFile, "not a key", { mode: 0o600 });
      expect(bytesToHex(await loadPrivate402SecretKey(hexFile))).toBe(bytesToHex(seller.secretKey));
      expect(bytesToHex(await loadPrivate402SecretKey(rawFile))).toBe(bytesToHex(seller.secretKey));
      await expect(loadPrivate402SecretKey(badFile)).rejects.toBeInstanceOf(PrivateEnvelopeError);
      const s = sealed();
      const out = await private402Seller({ keyFile: hexFile, handler: echo }).raw(incoming(s));
      expect(openResponse(s, 201, out.body).body.length).toBeGreaterThan(0);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("validates its options", () => {
    expect(() => private402Seller({ handler: echo })).toThrow(/exactly one/);
    expect(() => private402Seller({ handler: echo, keyFile: "/x", secretKey: seller.secretKey })).toThrow(/exactly one/);
    expect(() => private402Seller({ handler: echo, secretKey: new Uint8Array(31) })).toThrow(/32 bytes/);
    expect(() => private402Seller({ handler: echo, secretKey: seller.secretKey, maxRequestBytes: 1.5 })).toThrow(/maxRequestBytes/);
    expect(() => private402Seller({ handler: "x" as unknown as Private402Handler, secretKey: seller.secretKey })).toThrow();
  });

  it("passes a request without X-KasGate-Encrypted: 1 through unchanged (strict == 1)", async () => {
    const handler = vi.fn(async (request: Request) => new Response("plain:" + (await request.text()), { status: 200 }));
    const helper = private402Seller({ secretKey: seller.secretKey, handler });
    const s = sealed();
    for (const value of ["true", "1, 1", "0"]) {
      const out = await helper.raw(incoming(s, s.target, s.envelopeBytes, value));
      expect(out.headers.get("x-kasgate-encrypted")).toBeNull();
      expect(new TextDecoder().decode(out.body)).toBe("plain:" + new TextDecoder().decode(s.envelopeBytes));
    }
  });

  it("answers a missing X-KasGate-Request-Target with a plaintext 400 private_request_target_missing", async () => {
    const handler = vi.fn(echo);
    const s = sealed();
    const out = await private402Seller({ secretKey: seller.secretKey, handler }).raw(incoming(s, null));
    expect(out.status).toBe(400);
    expect(out.headers.get("x-kasgate-encrypted")).toBeNull();
    expect(JSON.parse(new TextDecoder().decode(out.body)).error).toBe("private_request_target_missing");
    expect(handler).not.toHaveBeenCalled();
  });

  it("answers unknown envelope fields, AEAD failure and a bad h with an encrypted 400 private_envelope_invalid", async () => {
    const handler = vi.fn(echo);
    const helper = private402Seller({ secretKey: seller.secretKey, handler });
    const s = sealed();
    const extra = enc(JSON.stringify({ ...JSON.parse(new TextDecoder().decode(s.envelopeBytes)), extra: true }));
    const flipped = (() => {
      const env = JSON.parse(new TextDecoder().decode(s.envelopeBytes)) as Record<string, string>;
      env.ct = (env.ct!.startsWith("A") ? "B" : "A") + env.ct!.slice(1);
      return enc(JSON.stringify(env));
    })();
    const badH = sealRawInner("POST", "/p/demo", JSON.stringify({ h: { "x-forwarded-for": "1.2.3.4" }, b: "" }));
    const upstreamInRequest = sealRawInner("POST", "/p/demo", JSON.stringify({ h: { "upstream-status": "200" }, b: "" }));
    const badB = sealRawInner("POST", "/p/demo", JSON.stringify({ h: {}, b: "AA==" }));
    const getWithBody = sealed("GET", "/p/demo", enc("x"), null);
    const cases: Array<[string, SealedRequest]> = [
      ["unknown field", withSha(s, extra)],
      ["aead", withSha(s, flipped)],
      ["bad h", badH],
      ["upstream-status in a request", upstreamInRequest],
      ["bad b", badB],
      ["GET with a body", getWithBody],
    ];
    for (const [label, req] of cases) {
      const out = await helper.raw(incoming(req, req.target, req.envelopeBytes));
      expect(out.status, label).toBe(400);
      expect(out.headers.get("x-kasgate-encrypted"), label).toBe("1");
      const plain = openResponse(req, 400, out.body);
      expect(JSON.parse(new TextDecoder().decode(plain.body)).error, label).toBe("private_envelope_invalid");
    }
    expect(handler).not.toHaveBeenCalled();
  });

  it("answers an unparseable envelope or a foreign kid with a plaintext 400 private_envelope_invalid", async () => {
    const helper = private402Seller({ secretKey: seller.secretKey, handler: echo });
    const s = sealed();
    const other = sellerKeypair();
    const foreign = sealRequest({ sellerPubkey: other.key.pubkey, kid: other.key.kid, method: "POST", target: "/p/demo", body: enc("x"), contentType: null });
    const lowOrder = enc(JSON.stringify({ v: 1, kid: seller.key.kid, epk: b64urlEncode(new Uint8Array(32)), n: b64urlEncode(new Uint8Array(12)), ct: b64urlEncode(new Uint8Array(16)) }));
    for (const body of [enc("not json"), new Uint8Array(), foreign.envelopeBytes, lowOrder]) {
      const out = await helper.raw(incoming(s, "/p/demo", body));
      expect(out.status).toBe(400);
      expect(out.headers.get("x-kasgate-encrypted")).toBeNull();
      expect(JSON.parse(new TextDecoder().decode(out.body)).error).toBe("private_envelope_invalid");
    }
  });

  it("returns an upstream 204 or 304 as HTTP 200 with an empty b and upstream-status", async () => {
    for (const status of [204, 304]) {
      const helper = private402Seller({
        secretKey: seller.secretKey,
        handler: async () => new Response(null, { status, headers: { etag: '"x"' } }),
      });
      const s = sealed("GET", "/p/demo", new Uint8Array(), null);
      const out = await helper.raw(incoming(s));
      expect(out.status).toBe(200);
      const plain = openResponse(s, 200, out.body);
      expect(plain.upstreamStatus).toBe(String(status));
      expect(plain.body.length).toBe(0);
      expect(plain.contentType).toBeNull();
    }
  });

  it("serves an encrypted GET over node:http, where the envelope travels as a GET body", async () => {
    const helper = private402Seller({ secretKey: seller.secretKey, handler: echo });
    const server: Server = createServer((req, res) => {
      void helper.node(req, res);
    });
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    try {
      const port = (server.address() as AddressInfo).port;
      const s = sealed("GET", "/p/demo?x=1", new Uint8Array(), null);
      const response = await nodeHttpFetch("http://127.0.0.1:" + port + "/p/demo?x=1", {
        method: "GET",
        headers: { "X-KasGate-Encrypted": "1", "X-KasGate-Request-Target": "/p/demo?x=1", "content-type": ENCRYPTED_CONTENT_TYPE },
        body: s.envelopeBytes,
      });
      expect(response.status).toBe(201);
      expect(response.headers.get("x-upstream")).toBeNull();
      const plain = openResponse(s, 201, new Uint8Array(await response.arrayBuffer()));
      expect(JSON.parse(new TextDecoder().decode(plain.body))).toEqual({ method: "GET", ct: null, body: "" });

      const tiny = private402Seller({ secretKey: seller.secretKey, handler: echo, maxRequestBytes: 8 });
      const small: Server = createServer((req, res) => {
        void tiny.node(req, res);
      });
      await new Promise<void>((resolve) => small.listen(0, "127.0.0.1", resolve));
      try {
        const tooBig = await nodeHttpFetch("http://127.0.0.1:" + (small.address() as AddressInfo).port + "/p/demo", {
          method: "POST",
          headers: { "X-KasGate-Encrypted": "1", "X-KasGate-Request-Target": "/p/demo" },
          body: s.envelopeBytes,
        });
        expect(tooBig.status).toBe(413);
        expect(((await tooBig.json()) as { error: string }).error).toBe("payload_too_large");
      } finally {
        await new Promise<void>((resolve) => small.close(() => resolve()));
      }
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  });

  it("nodeHttpFetch rejects an aborted call with the abort reason and a dead port with TypeError", async () => {
    const aborted = new AbortController();
    aborted.abort(new DOMException("stop", "TimeoutError"));
    await expect(nodeHttpFetch("http://127.0.0.1:9/", { method: "GET", signal: aborted.signal })).rejects.toMatchObject({
      name: "TimeoutError",
    });
    await expect(nodeHttpFetch("http://127.0.0.1:9/", { method: "GET" })).rejects.toBeInstanceOf(TypeError);
    await expect(nodeHttpFetch("file:///etc/hostname")).rejects.toBeInstanceOf(TypeError);
  });
});

describe("privateMode over real HTTP with the default transport", () => {
  it("pays and decrypts a private GET whose envelope travels as a GET body", async () => {
    const gateway = mockGateway({ seller });
    const server: Server = createServer((req, res) => {
      void (async () => {
        const chunks: Buffer[] = [];
        for await (const chunk of req) chunks.push(chunk as Buffer);
        const headers = new Headers();
        for (let i = 0; i + 1 < req.rawHeaders.length; i += 2) headers.append(req.rawHeaders[i]!, req.rawHeaders[i + 1]!);
        const url = new URL(req.url ?? "/", "http://" + req.headers.host);
        const out = await gateway.handle(req.method ?? "GET", url, headers, new Uint8Array(Buffer.concat(chunks)));
        const outHeaders: Record<string, string> = {};
        out.headers.forEach((value, key) => (outHeaders[key] = value));
        res.writeHead(out.status, outHeaders);
        res.end(Buffer.from(await out.arrayBuffer()));
      })();
    });
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    try {
      const base = "http://127.0.0.1:" + (server.address() as AddressInfo).port;
      const client = new KasGateClient(PAYER_KEY, {
        useFreeTrials: false,
        maxRedeliveries: 0,
        utxoProvider: async () => [utxo(10n * 100_000_000n)],
        paymentBuilder: fakePaymentBuilder,
        privateMode: true,
        verifyReceipt: true,
        receiptSigningPubkey: GATEWAY_RECEIPT_PUBKEY,
      });
      const response = await client.get(base + "/p/demo?x=1");
      expect(response.status).toBe(200);
      expect(await response.json()).toEqual({ ok: true, method: "GET" });
      const proxied = gateway.proxied();
      expect(proxied.length).toBe(2);
      for (const call of proxied) {
        expect(call.method).toBe("GET");
        expect(call.body.length).toBeGreaterThan(0);
      }
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  });
});

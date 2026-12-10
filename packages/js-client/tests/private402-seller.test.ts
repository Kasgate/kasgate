import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer, type Server } from "node:http";
import { connect, type AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { chacha20poly1305 } from "@noble/ciphers/chacha.js";
import { x25519 } from "@noble/curves/ed25519.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, randomBytes } from "@noble/hashes/utils.js";
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { KasGateClient } from "../src/client.js";
import { PrivateEnvelopeError, PrivateResponseInvalid } from "../src/errors.js";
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

describe("privateMode refuses redirects over real HTTP", () => {
  it("does not follow a 307 for a GET (node:http sender) or a POST (fetch), unpaid or paid", async () => {
    let evilHits = 0;
    const evil: Server = createServer((req, res) => {
      evilHits += 1;
      req.resume();
      res.writeHead(200, { "content-type": "text/plain" });
      res.end("stolen");
    });
    await new Promise<void>((resolve) => evil.listen(0, "127.0.0.1", resolve));
    const evilUrl = "http://127.0.0.1:" + (evil.address() as AddressInfo).port + "/p/demo";
    let redirectPaid = false;
    const gateway = mockGateway({ seller });
    const server: Server = createServer((req, res) => {
      void (async () => {
        const chunks: Buffer[] = [];
        for await (const chunk of req) chunks.push(chunk as Buffer);
        const headers = new Headers();
        for (let i = 0; i + 1 < req.rawHeaders.length; i += 2) headers.append(req.rawHeaders[i]!, req.rawHeaders[i + 1]!);
        const url = new URL(req.url ?? "/", "http://" + req.headers.host);
        if (url.pathname.startsWith("/p/") && headers.has("PAYMENT-SIGNATURE") === redirectPaid) {
          res.writeHead(307, { location: evilUrl });
          res.end();
          return;
        }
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
      for (const paid of [false, true]) {
        redirectPaid = paid;
        const client = new KasGateClient(PAYER_KEY, {
          useFreeTrials: false,
          maxRedeliveries: 0,
          utxoProvider: async () => [utxo(10n * 100_000_000n)],
          paymentBuilder: fakePaymentBuilder,
          privateMode: true,
        });
        for (const call of [() => client.get(base + "/p/demo"), () => client.post(base + "/p/demo", { body: '{"q":1}' })]) {
          const err = await call().catch((e: unknown) => e);
          expect(err).toBeInstanceOf(PrivateResponseInvalid);
          expect((err as PrivateResponseInvalid).status).toBe(307);
        }
      }
      expect(evilHits).toBe(0);
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
      await new Promise<void>((resolve) => evil.close(() => resolve()));
    }
  });
});

/** Send raw bytes over TCP and collect the whole reply (the request asks for Connection: close). */
function rawHttp(port: number, head: string, body: Uint8Array = new Uint8Array()): Promise<{ status: number; headers: string; body: Uint8Array }> {
  return new Promise((resolve, reject) => {
    const chunks: Uint8Array[] = [];
    const socket = connect(port, "127.0.0.1", () => {
      socket.write(head);
      if (body.length > 0) socket.write(body);
    });
    socket.setTimeout(5000, () => {
      socket.destroy();
      reject(new Error("no response"));
    });
    socket.on("data", (chunk: Uint8Array) => chunks.push(new Uint8Array(chunk)));
    socket.on("error", reject);
    socket.on("close", () => {
      const all = new Uint8Array(chunks.reduce((n, c) => n + c.length, 0));
      let off = 0;
      for (const c of chunks) {
        all.set(c, off);
        off += c.length;
      }
      const text = new TextDecoder("latin1").decode(all);
      const split = text.indexOf("\r\n\r\n");
      if (split < 0) return reject(new Error("no HTTP response: " + JSON.stringify(text.slice(0, 80))));
      const status = Number(text.slice(9, 12));
      resolve({ status, headers: text.slice(0, split).toLowerCase(), body: all.slice(split + 4) });
    });
  });
}

function rawRequest(method: string, path: string, host: string, extra: Record<string, string>, body: Uint8Array = new Uint8Array()): string {
  const lines = [method + " " + path + " HTTP/1.1", "Host: " + host, "Connection: close", "Content-Length: " + body.length];
  for (const [k, v] of Object.entries(extra)) lines.push(k + ": " + v);
  return lines.join("\r\n") + "\r\n\r\n";
}

describe("private402Seller hardening", () => {
  const handler: Private402Handler = async (request) => {
    const path = new URL(request.url).pathname;
    if (path === "/boom") throw new Error("handler failed");
    if (path === "/boom-sync") return (undefined as unknown as Response);
    if (path === "/pay") {
      return new Response('{"x402Version":2}', { status: 402, headers: { "PAYMENT-REQUIRED": "terms", "x-internal": "leak", "content-type": "application/json" } });
    }
    if (path === "/reset") return new Response(null, { status: 205 });
    return echo(request);
  };
  const helper = private402Seller({ secretKey: seller.secretKey, handler });
  let server: Server;
  let port = 0;
  let unhandled = 0;
  const onUnhandled = (): void => {
    unhandled += 1;
  };
  beforeAll(async () => {
    process.on("unhandledRejection", onUnhandled);
    process.on("uncaughtException", onUnhandled);
    server = createServer((req, res) => {
      void helper.node(req, res);
    });
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    port = (server.address() as AddressInfo).port;
  });
  afterAll(async () => {
    process.off("unhandledRejection", onUnhandled);
    process.off("uncaughtException", onUnhandled);
    await new Promise<void>((resolve) => server.close(() => resolve()));
  });
  const encHeaders = (target: string) => ({
    "Content-Type": ENCRYPTED_CONTENT_TYPE,
    "X-KasGate-Encrypted": "1",
    "X-KasGate-Request-Target": target,
  });
  const stillServing = async (): Promise<void> => {
    const out = await rawHttp(port, rawRequest("POST", "/ok", "127.0.0.1", {}, enc("ping")), enc("ping"));
    expect(out.status).toBe(201);
  };

  it("answers a bad Host with a plaintext 400 and keeps the process alive (plain and encrypted)", async () => {
    const plain = await rawHttp(port, rawRequest("GET", "/ok", "a b", {}));
    expect(plain.status).toBe(400);
    expect(new TextDecoder().decode(plain.body)).toContain("bad_request");
    const s = sealed("POST", "/p/demo");
    const encrypted = await rawHttp(port, rawRequest("POST", "/p/demo", "a b", encHeaders("/p/demo"), s.envelopeBytes), s.envelopeBytes);
    expect(encrypted.status).toBe(400);
    expect(encrypted.headers).not.toContain("x-kasgate-encrypted");
    await stillServing();
    expect(unhandled).toBe(0);
  });

  it("answers a non-AAD method such as M-SEARCH and keeps the process alive", async () => {
    const s = sealed("POST", "/p/demo");
    const encrypted = await rawHttp(port, rawRequest("M-SEARCH", "/p/demo", "127.0.0.1", encHeaders("/p/demo"), s.envelopeBytes), s.envelopeBytes);
    expect(encrypted.status).toBe(400);
    expect(new TextDecoder().decode(encrypted.body)).toContain("private_method_unsupported");
    const plain = await rawHttp(port, rawRequest("M-SEARCH", "/ok", "127.0.0.1", {}));
    expect(plain.status).toBeGreaterThanOrEqual(200);
    await stillServing();
    expect(unhandled).toBe(0);
  });

  it("answers a throwing handler with an encrypted 500 internal_error on an opened request, plaintext 500 otherwise", async () => {
    for (const path of ["/boom", "/boom-sync"]) {
      const s = sealed("POST", path);
      const out = await rawHttp(port, rawRequest("POST", path, "127.0.0.1", encHeaders(path), s.envelopeBytes), s.envelopeBytes);
      expect(out.status).toBe(500);
      expect(out.headers).toContain("x-kasgate-encrypted: 1");
      const inner = openResponse(s, 500, out.body);
      expect(JSON.parse(new TextDecoder().decode(inner.body)).error).toBe("internal_error");
      const plain = await rawHttp(port, rawRequest("POST", path, "127.0.0.1", {}, enc("x")), enc("x"));
      expect(plain.status).toBe(500);
      expect(plain.headers).not.toContain("x-kasgate-encrypted");
      expect(new TextDecoder().decode(plain.body)).toContain("internal_error");
    }
    await stillServing();
    expect(unhandled).toBe(0);
  });

  it("maps an unparsable method or URL to a plaintext 400 in raw()", async () => {
    const base = { headers: new Headers(), body: new Uint8Array() };
    for (const req of [
      { ...base, method: "GE T", url: "http://seller.test/" },
      { ...base, method: "", url: "http://seller.test/" },
      { ...base, method: "GET", url: "http://a b/" },
      { ...base, method: "GET", url: "not a url" },
      { ...base, method: "GET", url: "ftp://seller.test/" },
    ]) {
      const out = await helper.raw(req);
      expect(out.status, req.method + " " + req.url).toBe(400);
      expect(out.headers.get("x-kasgate-encrypted")).toBeNull();
    }
  });

  it("returns a handler 402 on an opened request as an encrypted 200 with upstream-status 402", async () => {
    const s = sealed("POST", "/pay");
    const out = await helper.raw(incoming(s));
    expect(out.status).toBe(200);
    expect(out.headers.get("x-kasgate-encrypted")).toBe("1");
    expect(out.headers.get("content-type")).toBe(ENCRYPTED_CONTENT_TYPE);
    // No handler header leaks, in particular neither PAYMENT-REQUIRED nor x-internal.
    expect(out.headers.get("PAYMENT-REQUIRED")).toBeNull();
    expect(out.headers.get("x-internal")).toBeNull();
    expect(new TextDecoder().decode(out.body)).not.toContain("x402Version");
    const inner = openResponse(s, 200, out.body);
    expect(inner.upstreamStatus).toBe("402");
    expect(inner.contentType).toBe("application/json");
    expect(new TextDecoder().decode(inner.body)).toBe('{"x402Version":2}');
    // The 402 status is not a valid AAD status for this envelope.
    expect(() => openResponse(s, 402, out.body)).toThrow();
  });

  it("returns an upstream 205 as HTTP 200 with an empty b and upstream-status 205", async () => {
    const s = sealed("POST", "/reset");
    const out = await helper.raw(incoming(s));
    expect(out.status).toBe(200);
    const inner = openResponse(s, 200, out.body);
    expect(inner.upstreamStatus).toBe("205");
    expect(inner.body.length).toBe(0);
    expect(inner.contentType).toBeNull();
  });

  it("answers HEAD, OPTIONS, TRACE, CONNECT and other token methods the envelope cannot carry with plaintext 400 private_method_unsupported", async () => {
    const called = vi.fn(echo);
    const guarded = private402Seller({ secretKey: seller.secretKey, handler: called });
    const s = sealed("POST", "/p/demo");
    for (const method of ["HEAD", "OPTIONS", "TRACE", "CONNECT", "head", "options", "M-SEARCH", "GET1", "A.B"]) {
      const out = await guarded.raw({ ...incoming(s), method });
      expect(out.status, method).toBe(400);
      expect(out.headers.get("x-kasgate-encrypted"), method).toBeNull();
      expect(new TextDecoder().decode(out.body), method).toContain("private_method_unsupported");
    }
    expect(called).not.toHaveBeenCalled();
  });

  it("answers a method that is not an RFC 9110 token (comma, space, parentheses, empty) with plaintext 400 bad_request", async () => {
    const called = vi.fn(echo);
    const guarded = private402Seller({ secretKey: seller.secretKey, handler: called });
    const s = sealed("POST", "/p/demo");
    for (const method of ["GE,T", "GE T", "GE;T", "(GET)", "GE/T", "GE:T", "GE@T", "GE=T", "GE\\T", "", "G\u00e9T"]) {
      for (const encrypted of [true, false]) {
        const req = encrypted ? incoming(s) : { method: "", url: "http://seller.test/ok", headers: new Headers(), body: new Uint8Array() };
        const out = await guarded.raw({ ...req, method });
        expect(out.status, JSON.stringify(method)).toBe(400);
        expect(out.headers.get("x-kasgate-encrypted")).toBeNull();
        expect(new TextDecoder().decode(out.body)).toContain("bad_request");
      }
    }
    expect(called).not.toHaveBeenCalled();
  });

  it("applies the request body limit in the fetch-style entry and answers 413", async () => {
    const small = private402Seller({ secretKey: seller.secretKey, handler, maxRequestBytes: 16 });
    const declared = await small(new Request("http://seller.test/ok", { method: "POST", body: "x".repeat(17) }));
    expect(declared.status).toBe(413);
    expect(await declared.text()).toContain("payload_too_large");
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        for (let i = 0; i < 4; i += 1) controller.enqueue(enc("xxxxxx"));
        controller.close();
      },
    });
    const streamed = await small(
      new Request("http://seller.test/ok", { method: "POST", body: stream, duplex: "half" } as RequestInit & { duplex: "half" }),
    );
    expect(streamed.status).toBe(413);
    const fits = await small(new Request("http://seller.test/ok", { method: "POST", body: "x".repeat(16) }));
    expect(fits.status).toBe(201);
  });

  it("rejects a 32-byte key file of hex characters as a truncated hex key", async () => {
    const dir = mkdtempSync(join(tmpdir(), "kg-p402-"));
    try {
      const file = join(dir, "seller.hex32");
      writeFileSync(file, bytesToHex(randomBytes(16)), { mode: 0o600 });
      await expect(loadPrivate402SecretKey(file)).rejects.toThrow(/truncated hex key/);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it.skipIf(process.platform === "win32")("warns, without the key, when the key file is group- or world-readable", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const dir = mkdtempSync(join(tmpdir(), "kg-p402-"));
    try {
      const keyHex = bytesToHex(seller.secretKey);
      const file = join(dir, "seller.hex");
      writeFileSync(file, keyHex);
      chmodSync(file, 0o600);
      await loadPrivate402SecretKey(file);
      expect(warn).not.toHaveBeenCalled();
      for (const mode of [0o640, 0o604]) {
        chmodSync(file, mode);
        expect(await loadPrivate402SecretKey(file)).toEqual(seller.secretKey);
      }
      expect(warn).toHaveBeenCalledTimes(2);
      for (const call of warn.mock.calls) {
        const text = call.map(String).join(" ");
        expect(text).toContain("chmod 600");
        expect(text).not.toContain(keyHex);
        expect(text.toLowerCase()).not.toContain(keyHex.slice(0, 16));
      }
    } finally {
      warn.mockRestore();
      rmSync(dir, { recursive: true, force: true });
    }
  });
});

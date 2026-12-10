import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { chacha20poly1305 } from "@noble/ciphers/chacha.js";
import { x25519 } from "@noble/curves/ed25519.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, hexToBytes, utf8ToBytes } from "@noble/hashes/utils.js";
import { describe, expect, it } from "vitest";
import { PrivateEnvelopeError } from "../src/errors.js";
import {
  b64urlDecode,
  b64urlEncode,
  encodeEnvelope,
  isEncrypted,
  openRequest,
  openResponse,
  parseEnvelope,
  encodePlaintext,
  parsePlaintext,
  parsePrivate402Key,
  private402Kid,
  requestAad,
  requestKey,
  responseAad,
  responseKey,
  sealRequest,
  sealResponse,
  x25519Shared,
  type SealedRequest,
} from "../src/private402.js";

interface VectorCase {
  name: string;
  method: string;
  target: string;
  esk: string;
  nonce: string;
  request_content_type: string | null;
  request_body_b64url: string;
  request_aad: string;
  key_req: string;
  request_plaintext: string;
  request_envelope: string;
  request_envelope_sha256: string;
  rsk: string;
  rnonce: string;
  status: number;
  response_content_type: string | null;
  upstream_status: string | null;
  response_body_b64url: string;
  response_aad: string;
  key_resp: string;
  response_plaintext: string;
  response_envelope: string;
}

const VECTORS = JSON.parse(
  readFileSync(fileURLToPath(new URL("./vectors/private402_v1.json", import.meta.url)), "utf8"),
) as { seller_sk: string; seller_pubkey: string; kid: string; cases: VectorCase[] };
const SELLER_SK = hexToBytes(VECTORS.seller_sk);
const SELLER_PUB = VECTORS.seller_pubkey;
const KID = VECTORS.kid;
const enc = (text: string) => utf8ToBytes(text);

// Low-order Curve25519 u-coordinates (and non-canonical encodings of them): X25519 with any of these is all-zero.
const LOW_ORDER = [
  "0000000000000000000000000000000000000000000000000000000000000000",
  "0100000000000000000000000000000000000000000000000000000000000000",
  "e0eb7a7c3b41b8ae1656e3faf19fc46ada098deb9c32b1fd866205165f49b800",
  "5f9c95bca3508c24b1d0b1559c83ef5b04445cc4581c8e86d8224eddd09f1157",
  "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
  "edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
  "eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
];

function seal(method = "POST", target = "/p/demo?x=1", body = enc('{"a":1}')): SealedRequest {
  return sealRequest({ sellerPubkey: SELLER_PUB, kid: KID, method, target, body, contentType: "application/json" });
}

function answer(sealed: SealedRequest, status = 200, method = sealed.method, target = sealed.target): Uint8Array {
  const opened = openRequest({ sellerSecretKey: SELLER_SK, method, target, envelopeBytes: sealed.envelopeBytes });
  return sealResponse({
    sellerSecretKey: SELLER_SK,
    method: opened.method,
    target: opened.target,
    kid: opened.kid,
    epk: opened.epk,
    requestEnvelopeSha256: opened.envelopeSha256,
    status,
    plaintext: { contentType: "application/json", upstreamStatus: null, body: enc('{"ok":true}') },
  });
}

function mutateJson(bytes: Uint8Array, edit: (o: Record<string, unknown>) => void): Uint8Array {
  const obj = JSON.parse(new TextDecoder().decode(bytes)) as Record<string, unknown>;
  edit(obj);
  return enc(JSON.stringify(obj));
}

describe("kasgate-private-402-v1 vectors (independent Python implementation)", () => {
  it("kid is the first 16 hex of SHA-256 over the raw pubkey bytes", () => {
    expect(private402Kid(SELLER_PUB)).toBe(KID);
    expect(private402Kid(hexToBytes(SELLER_PUB))).toBe(KID);
    expect(bytesToHex(sha256(enc(SELLER_PUB))).slice(0, 16)).not.toBe(KID);
    expect(bytesToHex(x25519.getPublicKey(SELLER_SK))).toBe(SELLER_PUB);
  });

  for (const v of VECTORS.cases) {
    it(`${v.name}: request and response envelopes are byte-identical in both directions`, () => {
      const body = b64urlDecode(v.request_body_b64url);
      const sealed = sealRequest({
        sellerPubkey: SELLER_PUB,
        kid: KID,
        method: v.method,
        target: v.target,
        body,
        contentType: v.request_content_type,
        ephemeralSecretKey: hexToBytes(v.esk),
        nonce: hexToBytes(v.nonce),
      });
      expect(new TextDecoder().decode(requestAad(v.method, v.target, KID))).toBe(v.request_aad);
      const esk = hexToBytes(v.esk);
      const epk = x25519.getPublicKey(esk);
      expect(bytesToHex(requestKey(x25519Shared(esk, hexToBytes(SELLER_PUB)), epk, hexToBytes(SELLER_PUB)))).toBe(v.key_req);
      expect(new TextDecoder().decode(sealed.envelopeBytes)).toBe(v.request_envelope);
      expect(sealed.envelopeSha256).toBe(v.request_envelope_sha256);

      const opened = openRequest({
        sellerSecretKey: SELLER_SK,
        method: v.method,
        target: v.target,
        envelopeBytes: enc(v.request_envelope),
      });
      expect(opened.plaintext.contentType).toBe(v.request_content_type);
      expect(b64urlEncode(opened.plaintext.body)).toBe(v.request_body_b64url);
      expect(opened.envelopeSha256).toBe(v.request_envelope_sha256);

      const rsk = hexToBytes(v.rsk);
      const rpk = x25519.getPublicKey(rsk);
      const keyResp = responseKey(
        x25519Shared(rsk, epk),
        x25519Shared(SELLER_SK, epk),
        rpk,
        epk,
        hexToBytes(SELLER_PUB),
      );
      expect(bytesToHex(keyResp)).toBe(v.key_resp);
      expect(new TextDecoder().decode(responseAad(v.method, v.target, KID, v.status, v.request_envelope_sha256))).toBe(
        v.response_aad,
      );
      const response = sealResponse({
        sellerSecretKey: SELLER_SK,
        method: v.method,
        target: v.target,
        kid: KID,
        epk,
        requestEnvelopeSha256: v.request_envelope_sha256,
        status: v.status,
        plaintext: {
          contentType: v.response_content_type,
          upstreamStatus: v.upstream_status,
          body: b64urlDecode(v.response_body_b64url),
        },
        ephemeralSecretKey: rsk,
        nonce: hexToBytes(v.rnonce),
      });
      expect(new TextDecoder().decode(response)).toBe(v.response_envelope);

      const plain = openResponse(sealed, v.status, enc(v.response_envelope));
      expect(plain.contentType).toBe(v.response_content_type);
      expect(plain.upstreamStatus).toBe(v.upstream_status);
      expect(b64urlEncode(plain.body)).toBe(v.response_body_b64url);
      // The inner plaintext the Python side encrypted is what we decrypt.
      const n = b64urlDecode(JSON.parse(v.response_envelope).n as string);
      const ct = b64urlDecode(JSON.parse(v.response_envelope).ct as string);
      const pt = chacha20poly1305(keyResp, n, enc(v.response_aad)).decrypt(ct);
      expect(new TextDecoder().decode(pt)).toBe(v.response_plaintext);
    });
  }
});

describe("envelope round trip and negative cases", () => {
  it("round trips a request and response with fresh keys and nonces per message", () => {
    const a = seal();
    const b = seal();
    expect(bytesToHex(a.envelopeBytes)).not.toBe(bytesToHex(b.envelopeBytes));
    expect(bytesToHex(a.epk)).not.toBe(bytesToHex(b.epk));
    const plain = openResponse(a, 200, answer(a));
    expect(new TextDecoder().decode(plain.body)).toBe('{"ok":true}');
    expect(plain.contentType).toBe("application/json");
  });

  it("drops a trailing bare ? from the AAD target on both sides", () => {
    const sealed = seal("GET", "/p/demo?", new Uint8Array());
    expect(sealed.target).toBe("/p/demo");
    expect(() => openRequest({ sellerSecretKey: SELLER_SK, method: "GET", target: "/p/demo", envelopeBytes: sealed.envelopeBytes })).not.toThrow();
    expect(new TextDecoder().decode(requestAad("get", "/p/demo?", KID))).toBe(
      ["kasgate-private-402-v1", "req", "GET", "/p/demo", KID].join("\n"),
    );
    expect(new TextDecoder().decode(requestAad("GET", "/p/demo?a=1", KID)).endsWith("\n")).toBe(false);
  });

  it("rejects a tampered ciphertext, nonce or epk", () => {
    const sealed = seal();
    for (const field of ["ct", "n", "epk"] as const) {
      const tampered = mutateJson(sealed.envelopeBytes, (o) => {
        const raw = b64urlDecode(o[field] as string);
        raw[0] = raw[0]! ^ 1;
        o[field] = b64urlEncode(raw);
      });
      expect(() =>
        openRequest({ sellerSecretKey: SELLER_SK, method: "POST", target: "/p/demo?x=1", envelopeBytes: tampered }),
      ).toThrow(PrivateEnvelopeError);
    }
    const response = answer(sealed);
    const flipped = Uint8Array.from(response);
    const tamperedResponse = mutateJson(flipped, (o) => {
      const raw = b64urlDecode(o.ct as string);
      raw[raw.length - 1] = raw[raw.length - 1]! ^ 0x80;
      o.ct = b64urlEncode(raw);
    });
    expect(() => openResponse(sealed, 200, tamperedResponse)).toThrow(/AEAD/);
  });

  it("rejects a wrong kid on both sides", () => {
    const sealed = seal();
    const wrongKid = mutateJson(sealed.envelopeBytes, (o) => (o.kid = "0123456789abcdef"));
    expect(() =>
      openRequest({ sellerSecretKey: SELLER_SK, method: "POST", target: "/p/demo?x=1", envelopeBytes: wrongKid }),
    ).toThrow(/kid/);
    const response = mutateJson(answer(sealed), (o) => (o.kid = "0123456789abcdef"));
    expect(() => openResponse(sealed, 200, response)).toThrow(/kid/);
    expect(() =>
      sealRequest({ sellerPubkey: SELLER_PUB, kid: "0123456789abcdef", method: "GET", target: "/p/x", body: new Uint8Array(), contentType: null }),
    ).toThrow(/kid/);
  });

  it("binds method and target into the request AAD", () => {
    const sealed = seal("POST", "/p/demo?x=1");
    for (const [method, target] of [["PUT", "/p/demo?x=1"], ["POST", "/p/demo?x=2"], ["POST", "/p/demo"]] as const) {
      expect(() => openRequest({ sellerSecretKey: SELLER_SK, method, target, envelopeBytes: sealed.envelopeBytes })).toThrow(
        /AEAD/,
      );
    }
  });

  it("binds method, target and status into the response AAD", () => {
    const sealed = seal();
    expect(() => openResponse(sealed, 201, answer(sealed, 200))).toThrow(/AEAD/);
    expect(() => openResponse(sealed, 200, answer(sealed, 500))).toThrow(/AEAD/);
    // A seller answering under another method or target than the buyer sent cannot satisfy the buyer.
    const viaOther = sealResponse({
      sellerSecretKey: SELLER_SK,
      method: "GET",
      target: sealed.target,
      kid: KID,
      epk: sealed.epk,
      requestEnvelopeSha256: sealed.envelopeSha256,
      status: 200,
      plaintext: { contentType: null, upstreamStatus: null, body: new Uint8Array() },
    });
    expect(() => openResponse(sealed, 200, viaOther)).toThrow(/AEAD/);
    const otherTarget = sealResponse({
      sellerSecretKey: SELLER_SK,
      method: sealed.method,
      target: "/p/demo?x=9",
      kid: KID,
      epk: sealed.epk,
      requestEnvelopeSha256: sealed.envelopeSha256,
      status: 200,
      plaintext: { contentType: null, upstreamStatus: null, body: new Uint8Array() },
    });
    expect(() => openResponse(sealed, 200, otherTarget)).toThrow(/AEAD/);
  });

  it("a replayed response does not open against a new request", () => {
    const first = seal();
    const oldResponse = answer(first);
    const second = seal();
    expect(() => openResponse(second, 200, oldResponse)).toThrow(PrivateEnvelopeError);
    // Same request epk but different envelope bytes (sha256 in the AAD differs) also fails.
    const sameEpk = { ...first, envelopeSha256: second.envelopeSha256 } as SealedRequest;
    expect(() => openResponse(sameEpk, 200, oldResponse)).toThrow(/AEAD/);
  });

  it("only the seller's private key produces a response the buyer accepts", () => {
    const sealed = seal();
    const impostor = x25519.utils.randomSecretKey();
    const forged = sealResponse({
      sellerSecretKey: impostor,
      method: sealed.method,
      target: sealed.target,
      kid: KID,
      epk: sealed.epk,
      requestEnvelopeSha256: sealed.envelopeSha256,
      status: 200,
      plaintext: { contentType: null, upstreamStatus: null, body: enc("forged") },
    });
    expect(() => openResponse(sealed, 200, forged)).toThrow(/AEAD/);
  });

  it("rejects an all-zero shared secret on every DH", () => {
    for (const hex of LOW_ORDER) {
      const point = hexToBytes(hex);
      expect(() => x25519Shared(SELLER_SK, point)).toThrow(/all-zero/);
      // request shared: seller side with a low-order buyer epk
      const env = encodeEnvelope({ v: 1, kid: KID, epk: point, n: new Uint8Array(12), ct: new Uint8Array(16) });
      expect(() => openRequest({ sellerSecretKey: SELLER_SK, method: "GET", target: "/p/x", envelopeBytes: env })).toThrow(
        /all-zero/,
      );
      // request shared: buyer side with a low-order seller pubkey
      expect(() =>
        sealRequest({ sellerPubkey: point, kid: private402Kid(point), method: "GET", target: "/p/x", body: new Uint8Array(), contentType: null }),
      ).toThrow(/all-zero/);
      // response dh_ee: buyer side with a low-order rpk
      const sealed = seal();
      const response = encodeEnvelope({ v: 1, kid: KID, epk: point, n: new Uint8Array(12), ct: new Uint8Array(16) });
      expect(() => openResponse(sealed, 200, response)).toThrow(/all-zero/);
      // response dh_ee and dh_se: seller side with a low-order request epk
      expect(() =>
        sealResponse({
          sellerSecretKey: SELLER_SK,
          method: "GET",
          target: "/p/x",
          kid: KID,
          epk: point,
          requestEnvelopeSha256: "00".repeat(32),
          status: 200,
          plaintext: { contentType: null, upstreamStatus: null, body: new Uint8Array() },
        }),
      ).toThrow(/all-zero/);
    }
  });

  it("the seller rejects unknown envelope fields and the error carries the parsed envelope", () => {
    const sealed = seal();
    const extra = mutateJson(sealed.envelopeBytes, (o) => (o.extra = 1));
    let caught: unknown;
    try {
      openRequest({ sellerSecretKey: SELLER_SK, method: "POST", target: "/p/demo?x=1", envelopeBytes: extra });
    } catch (err) {
      caught = err;
    }
    expect(caught).toBeInstanceOf(PrivateEnvelopeError);
    expect((caught as PrivateEnvelopeError).envelope?.kid).toBe(KID);
    expect(() => parseEnvelope(extra, { rejectUnknownFields: false })).not.toThrow();
    expect(() => openResponse(sealed, 200, mutateJson(answer(sealed), (o) => (o.x = "y")))).toThrow(/unknown fields/);
  });

  it("shape-checks v, kid and field lengths strictly, without coercion", () => {
    const sealed = seal();
    const cases: Array<[string, (o: Record<string, unknown>) => void]> = [
      ["v string", (o) => (o.v = "1")],
      ["v true", (o) => (o.v = true)],
      ["v 2", (o) => (o.v = 2)],
      ["v 1.5", (o) => (o.v = 1.5)],
      ["v missing", (o) => delete o.v],
      ["kid uppercase", (o) => (o.kid = KID.toUpperCase())],
      ["kid short", (o) => (o.kid = KID.slice(1))],
      ["kid number", (o) => (o.kid = 1234567890123456)],
      ["epk 31 bytes", (o) => (o.epk = b64urlEncode(new Uint8Array(31)))],
      ["epk 33 bytes", (o) => (o.epk = b64urlEncode(new Uint8Array(33)))],
      ["n 11 bytes", (o) => (o.n = b64urlEncode(new Uint8Array(11)))],
      ["n 13 bytes", (o) => (o.n = b64urlEncode(new Uint8Array(13)))],
      ["ct 15 bytes", (o) => (o.ct = b64urlEncode(new Uint8Array(15)))],
      ["ct array", (o) => (o.ct = [1, 2])],
      ["epk padded", (o) => (o.epk = (o.epk as string) + "=")],
    ];
    for (const [label, edit] of cases) {
      expect(() => parseEnvelope(mutateJson(sealed.envelopeBytes, edit)), label).toThrow(PrivateEnvelopeError);
    }
    expect(() => parseEnvelope(enc("[]"))).toThrow(/object/);
    expect(() => parseEnvelope(enc("not json"))).toThrow(/JSON/);
    expect(() => parseEnvelope(Uint8Array.from([0xff, 0xfe]))).toThrow(/UTF-8/);
    expect(() => parseEnvelope(new Uint8Array())).toThrow(PrivateEnvelopeError);
  });

  it("decodes base64url strictly", () => {
    expect(b64urlEncode(Uint8Array.from([0xfb, 0xff]))).toBe("-_8");
    expect(Array.from(b64urlDecode("-_8"))).toEqual([0xfb, 0xff]);
    for (const bad of ["+/8", "AA==", "AAA=", "A", "AB CD", "AB\nC", "Zm9vYg=", "AB", "AAB"]) {
      // "AB" and "AAB" carry non-zero unused bits: not canonical.
      expect(() => b64urlDecode(bad), bad).toThrow(PrivateEnvelopeError);
    }
    for (let len = 0; len < 40; len += 1) {
      const bytes = Uint8Array.from({ length: len }, (_, i) => (i * 37 + 11) & 0xff);
      const text = b64urlEncode(bytes);
      expect(text).toBe(Buffer.from(bytes).toString("base64url"));
      expect(Array.from(b64urlDecode(text))).toEqual(Array.from(bytes));
    }
  });

  it("accepts upstream-status only as a 3-digit string from 100 to 599, on parse and emit", () => {
    const parse = (value: unknown) =>
      parsePlaintext(enc(JSON.stringify({ h: { "upstream-status": value }, b: "" })), "resp");
    for (const ok of ["100", "103", "204", "205", "304", "599"]) expect(parse(ok).upstreamStatus).toBe(ok);
    for (const bad of ["099", "600", "999", "000", "20", "2040", " 204", "204 ", "+204", "2e2", 204, null]) {
      expect(() => parse(bad), String(bad)).toThrow(PrivateEnvelopeError);
    }
    const emit = (upstreamStatus: string) =>
      encodePlaintext({ contentType: null, upstreamStatus, body: new Uint8Array() }, "resp");
    expect(new TextDecoder().decode(emit("100"))).toContain('"upstream-status":"100"');
    for (const bad of ["099", "600", "2040", "abc"]) expect(() => emit(bad), bad).toThrow(PrivateEnvelopeError);
  });

  it("enforces the upstream-status rule when opening a response: outer 200 only, empty b unless 402", () => {
    const sealed = seal();
    const answerWith = (status: number, upstreamStatus: string | null, body: Uint8Array): Uint8Array => {
      const opened = openRequest({ sellerSecretKey: SELLER_SK, method: sealed.method, target: sealed.target, envelopeBytes: sealed.envelopeBytes });
      return sealResponse({
        sellerSecretKey: SELLER_SK,
        method: opened.method,
        target: opened.target,
        kid: opened.kid,
        epk: opened.epk,
        requestEnvelopeSha256: opened.envelopeSha256,
        status,
        plaintext: { contentType: null, upstreamStatus, body },
      });
    };
    const empty = new Uint8Array();
    const some = enc("body");
    // Valid: 402 may carry a body, any other upstream-status needs an empty b, all on an outer 200.
    expect(openResponse(sealed, 200, answerWith(200, "402", some)).body.length).toBe(4);
    expect(openResponse(sealed, 200, answerWith(200, "402", empty)).upstreamStatus).toBe("402");
    for (const ok of ["100", "103", "200", "204", "205", "304", "599"]) {
      expect(openResponse(sealed, 200, answerWith(200, ok, empty)).upstreamStatus).toBe(ok);
    }
    // Invalid: a body with any other value, and upstream-status on any outer status but 200.
    for (const bad of ["100", "200", "204", "205", "304", "500"]) {
      expect(() => openResponse(sealed, 200, answerWith(200, bad, some)), "body with " + bad).toThrow(PrivateEnvelopeError);
    }
    for (const status of [201, 204, 400, 402, 500]) {
      for (const value of ["402", "204"]) {
        expect(() => openResponse(sealed, status, answerWith(status, value, empty)), status + " with " + value).toThrow(PrivateEnvelopeError);
      }
    }
    // No upstream-status: any status and body stay valid.
    expect(openResponse(sealed, 500, answerWith(500, null, some)).upstreamStatus).toBeNull();
  });

  it("allows only content-type in request h, and content-type plus a decimal upstream-status in response h", () => {
    const ok = enc(JSON.stringify({ h: { "content-type": "a/b", "upstream-status": "204" }, b: "" }));
    expect(parsePlaintext(ok, "resp").upstreamStatus).toBe("204");
    expect(() => parsePlaintext(ok, "req")).toThrow(/unknown key/);
    const bad = [
      { h: { "x-other": "1" }, b: "" },
      { h: { "content-type": 1 }, b: "" },
      { h: { "upstream-status": 204 }, b: "" },
      { h: { "upstream-status": "0204" }, b: "" },
      { h: { "upstream-status": "20" }, b: "" },
      { h: [], b: "" },
      { h: {}, b: "AA==" },
      { h: {}, b: 1 },
      { h: {}, b: "", extra: true },
      { b: "" },
    ];
    for (const value of bad) {
      expect(() => parsePlaintext(enc(JSON.stringify(value)), "resp"), JSON.stringify(value)).toThrow(PrivateEnvelopeError);
    }
  });

  it("validates the published private402 object", () => {
    const pub = SELLER_PUB;
    expect(parsePrivate402Key({ v: 1, pubkey: pub, kid: KID })).toEqual({ v: 1, pubkey: pub, kid: KID });
    for (const bad of [
      null,
      { v: "1", pubkey: pub, kid: KID },
      { v: 1, pubkey: pub.toUpperCase(), kid: KID },
      { v: 1, pubkey: pub.slice(2), kid: KID },
      { v: 1, pubkey: pub, kid: "0123456789abcdef" },
      { v: 1, pubkey: pub, kid: bytesToHex(sha256(enc(pub))).slice(0, 16) },
    ]) {
      expect(() => parsePrivate402Key(bad)).toThrow(PrivateEnvelopeError);
    }
  });

  it("treats X-KasGate-Encrypted as present only when it is exactly 1", () => {
    expect(isEncrypted(new Headers({ "X-KasGate-Encrypted": "1" }))).toBe(true);
    expect(isEncrypted(new Headers({ "x-kasgate-encrypted": "1" }))).toBe(true);
    for (const value of ["true", "01", "yes", "0", ""]) {
      expect(isEncrypted(new Headers({ "X-KasGate-Encrypted": value })), value).toBe(false);
    }
    const twice = new Headers();
    twice.append("X-KasGate-Encrypted", "1");
    twice.append("X-KasGate-Encrypted", "1");
    expect(isEncrypted(twice)).toBe(false);
    expect(isEncrypted(new Headers())).toBe(false);
  });

  it("rejects AAD inputs that would need coercion", () => {
    expect(() => responseAad("GET", "/p/x", KID, 200.5, "00".repeat(32))).toThrow(/status/);
    expect(() => responseAad("GET", "/p/x", KID, 99, "00".repeat(32))).toThrow(/status/);
    expect(() => responseAad("GET", "/p/x", KID, 200, "AB".repeat(32))).toThrow(/sha256/);
    expect(() => requestAad("GE T", "/p/x", KID)).toThrow(/method/);
    expect(() => requestAad("GET", "https://host/p/x", KID)).toThrow(/target/);
    expect(new TextDecoder().decode(responseAad("get", "/p/x?", KID, 200, "ab".repeat(32)))).toBe(
      ["kasgate-private-402-v1", "resp", "GET", "/p/x", KID, "200", "ab".repeat(32)].join("\n"),
    );
  });
});

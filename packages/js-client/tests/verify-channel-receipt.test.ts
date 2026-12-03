import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { schnorr } from "@noble/curves/secp256k1.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, hexToBytes } from "@noble/hashes/utils.js";
import { afterEach, describe, expect, it, vi } from "vitest";
import { KasGateClient } from "../src/client.js";
import { PaymentRejectedError, ReceiptInvalid, ReceiptMissing } from "../src/errors.js";
import { encodeHeader } from "../src/protocol.js";
import { RECEIPTS_PATH } from "../src/constants.js";
import {
  CHANNEL_CANONICAL_RECEIPT_FIELDS,
  RECEIPT_TAG,
  canonicalChannelReceipt,
  canonicalReceipt,
  jcsDumps,
  normalizeRequestTarget,
  requestSha256,
  taggedHash,
  verifyReceipt,
  type ChannelDeliveryReceipt,
  type DeliveryReceipt,
} from "../src/receipt.js";
import { PAYER_KEY, fakePaymentBuilder, jsonResponse, requiredHeader, utxo } from "./helpers.js";

const FIXTURE = fileURLToPath(new URL("../../../tests/fixtures/kasgate-receipt-v1/", import.meta.url));
const VECTOR_PATH = fileURLToPath(new URL("./channel-receipt.vector.json", import.meta.url));
const ONCHAIN_BODY = readFileSync(`${FIXTURE}body`);
const ONCHAIN_RECEIPT = JSON.parse(readFileSync(`${FIXTURE}receipt.json`, "utf8")) as DeliveryReceipt;
const KEYPAIR = JSON.parse(readFileSync(`${FIXTURE}keypair.json`, "utf8")) as { secret: string; pubkey: string };
const PUBKEY = KEYPAIR.pubkey;
const SECRET = hexToBytes(KEYPAIR.secret);
const WRONG_KEY = "11".repeat(32);

const VECTOR = JSON.parse(readFileSync(VECTOR_PATH, "utf8")) as {
  body_utf8: string;
  receipt: Record<string, string | number>;
  channel_canonical_jcs_sha256: string;
  onchain_canonical_jcs_sha256: string;
  onchain_canonical_jcs_utf8: string;
};
const BODY = new TextEncoder().encode(VECTOR.body_utf8);
const SIGNED = VECTOR.receipt;
const CHANNEL_ID = String(SIGNED.channel_id);
const SEQUENCE = 3;
const SETTLED = 180_000_000n;
const REQUEST_METHOD = "GET";
const REQUEST_TARGET = "/p/kas-price";
const REQUEST_BODY = new Uint8Array();
const BIND = {
  channelId: CHANNEL_ID,
  sequence: SEQUENCE,
  settledSompi: SETTLED,
  requestMethod: REQUEST_METHOD,
  requestTarget: REQUEST_TARGET,
  requestBody: REQUEST_BODY,
};
const GATEWAY = "https://gateway.test/p/kas-price";

function signChannelReceipt(fields: Record<string, string | number | bigint>): Record<string, string | number | bigint> {
  const payload = { ...fields };
  delete payload.gateway_signature;
  const signed: Record<string, string | number | bigint> = {};
  for (const name of CHANNEL_CANONICAL_RECEIPT_FIELDS) {
    const value = payload[name];
    if (value === undefined) throw new Error(`missing ${name}`);
    signed[name] = value;
  }
  const prehash = taggedHash(RECEIPT_TAG, jcsDumps(signed));
  return { ...payload, gateway_signature: bytesToHex(schnorr.sign(prehash, SECRET)) };
}

function encodeReceipt(payload: Record<string, string | number | bigint>): string {
  return Buffer.from(jcsDumps(payload)).toString("base64");
}

function responseWithUrl(body: Uint8Array | string, init: ResponseInit, url: string): Response {
  const response = new Response(body, init);
  Object.defineProperty(response, "url", { value: url });
  return response;
}

function client(fetchImpl: typeof fetch) {
  return new KasGateClient(PAYER_KEY, {
    network: "kaspa:testnet-10",
    useFreeTrials: false,
    unavailableRetryDelayMs: 0,
    fetch: fetchImpl,
    utxoProvider: async () => [utxo(10n * 100_000_000n)],
    paymentBuilder: fakePaymentBuilder,
    verifyReceipt: true,
    receiptSigningPubkey: PUBKEY,
  });
}

function settled(txId: string, headers: Record<string, string> = {}, body: Uint8Array = BODY, trailers?: Headers) {
  const encoded = encodeHeader({
    txId,
    settled: true,
    network: "kaspa:testnet-10",
    usdValueAtSettlement: "1.23456789",
  });
  const response = new Response(body, {
    status: 200,
    headers: { "content-type": "application/json", "PAYMENT-RESPONSE": encoded, ...headers },
  });
  if (trailers !== undefined) {
    Object.defineProperty(response, "trailers", { value: Promise.resolve(trailers) });
  }
  return response;
}

function paidThen(after: (txId: string, url: string) => Response) {
  const fetchImpl: typeof fetch = vi.fn(async (input, init) => {
    const url = String(input);
    const signature = new Headers(init?.headers).get("PAYMENT-SIGNATURE");
    if (signature === null && !url.includes("/v1/receipts/")) {
      return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() });
    }
    if (signature !== null) {
      const payload = JSON.parse(Buffer.from(signature, "base64").toString("utf8")) as { txId: string };
      return after(payload.txId, url);
    }
    return after("", url);
  }) as unknown as typeof fetch;
  return fetchImpl;
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("verifyReceipt channel-paid shape", () => {
  it("agrees with the Python SDK on a fixture-key channel receipt", () => {
    const parsed = verifyReceipt(SIGNED, BODY, PUBKEY, BIND);
    expect(parsed.scheme).toBe("kasgate-receipt-v1");
    expect("payment_kind" in parsed && parsed.payment_kind === "channel").toBe(true);
    const channel = parsed as ChannelDeliveryReceipt;
    expect(channel.channel_id).toBe(CHANNEL_ID);
    expect(channel.sequence).toBe(SEQUENCE);
    expect(channel.settled_sompi).toBe(SETTLED);
    expect("txid" in channel).toBe(false);
    expect(bytesToHex(sha256(jcsDumps(canonicalChannelReceipt(channel))))).toBe(
      VECTOR.channel_canonical_jcs_sha256,
    );
  });

  it("keeps on-chain canonicalReceipt() byte-identical to the Python SDK", () => {
    const parsed = verifyReceipt(ONCHAIN_RECEIPT, ONCHAIN_BODY, PUBKEY);
    expect("txid" in parsed).toBe(true);
    const onchain = parsed as DeliveryReceipt;
    const jcs = jcsDumps(canonicalReceipt(onchain));
    expect(new TextDecoder().decode(jcs)).toBe(VECTOR.onchain_canonical_jcs_utf8);
    expect(bytesToHex(sha256(jcs))).toBe(VECTOR.onchain_canonical_jcs_sha256);
  });

  it("rejects a receipt whose payment_kind was dropped", () => {
    const tampered = { ...SIGNED };
    delete tampered.payment_kind;
    expect(() => verifyReceipt(tampered, BODY, PUBKEY)).toThrow(ReceiptInvalid);
  });

  it.each([
    ["channel_id", "cd".repeat(32)],
    ["sequence", SEQUENCE + 1],
    ["settled_sompi", SETTLED + 1n],
  ] as const)("rejects a swapped %s binding", (field, value) => {
    const tampered = { ...SIGNED, [field]: typeof value === "bigint" ? Number(value) : value };
    expect(() => verifyReceipt(tampered, BODY, PUBKEY, BIND)).toThrow(ReceiptInvalid);
    const other = signChannelReceipt({
      ...SIGNED,
      [field]: typeof value === "bigint" ? value : value,
    });
    expect(() => verifyReceipt(other, BODY, PUBKEY, BIND)).toThrow(ReceiptInvalid);
  });

  it("rejects a changed body", () => {
    const flipped = Uint8Array.from(BODY, (byte, i) => (i === 0 ? byte ^ 1 : byte));
    expect(() => verifyReceipt(SIGNED, flipped, PUBKEY, BIND)).toThrow(ReceiptInvalid);
  });

  it("rejects a channel receipt that includes txid", () => {
    expect(() => verifyReceipt({ ...SIGNED, txid: "aa".repeat(32) }, BODY, PUBKEY, BIND)).toThrow(/txid/);
  });

  it("rejects a signature from the wrong key", () => {
    expect(() => verifyReceipt(SIGNED, BODY, WRONG_KEY, BIND)).toThrow(ReceiptInvalid);
  });

  it("rejects an expired key_id", () => {
    expect(() =>
      verifyReceipt(
        SIGNED,
        BODY,
        [
          {
            key_id: PUBKEY,
            pubkey: PUBKEY,
            valid_from: "2026-01-01T00:00:00.000Z",
            valid_until: "2026-12-03T09:15:00.000Z",
          },
        ],
        BIND,
      ),
    ).toThrow(/validity window/);
  });

  it("accepts a published, unexpired key set", () => {
    const parsed = verifyReceipt(
      SIGNED,
      BODY,
      [
        {
          key_id: PUBKEY,
          pubkey: PUBKEY,
          valid_from: "2026-01-01T00:00:00.000Z",
          valid_until: null,
        },
      ],
      BIND,
    );
    expect(parsed.key_id).toBe(PUBKEY);
  });

  it("parses settled_sompi larger than MAX_SAFE_INTEGER from raw JSON as BigInt", () => {
    const huge = 9007199254740993n;
    const fields = signChannelReceipt({
      ...SIGNED,
      settled_sompi: huge,
      response_sha256: bytesToHex(sha256(BODY)),
    });
    const raw = JSON.stringify(fields, (_key, value) => (typeof value === "bigint" ? value.toString() : value));
    // JSON.stringify turned the bigint into a string; rebuild a raw JSON number.
    const rawNumber = raw.replace(`"settled_sompi":"${huge.toString()}"`, `"settled_sompi":${huge.toString()}`);
    const parsed = verifyReceipt(rawNumber, BODY, PUBKEY, { ...BIND, settledSompi: huge });
    expect((parsed as ChannelDeliveryReceipt).settled_sompi).toBe(huge);
  });

  it("rejects bare verifyReceipt on a channel receipt", () => {
    expect(() => verifyReceipt(SIGNED, BODY, PUBKEY)).toThrow(ReceiptInvalid);
  });

  it("ignores a nested settled_sompi literal in favor of the top-level key", () => {
    const raw = JSON.stringify(SIGNED);
    const injected = raw.replace("{", '{"wrapper":{"settled_sompi":1},');
    const parsed = verifyReceipt(injected, BODY, PUBKEY, BIND);
    expect((parsed as ChannelDeliveryReceipt).settled_sompi).toBe(SETTLED);
  });

  it("rejects a settled_sompi exponent literal", () => {
    const raw = JSON.stringify(SIGNED).replace(/"settled_sompi"\s*:\s*180000000/, '"settled_sompi":1e16');
    expect(raw).toContain("1e16");
    expect(() => verifyReceipt(raw, BODY, PUBKEY, BIND)).toThrow(ReceiptInvalid);
  });

  it("rejects duplicate top-level settled_sompi keys", () => {
    const raw = JSON.stringify(SIGNED);
    const injected = raw.replace("{", '{"settled_sompi":1,');
    expect(() => verifyReceipt(injected, BODY, PUBKEY, BIND)).toThrow(ReceiptInvalid);
  });


  it("binds request_sha256 for a GET with a query", () => {
    const method = "GET";
    const target = "/p/weather?city=hanoi";
    const body = new Uint8Array();
    const receipt = signChannelReceipt({ ...SIGNED, request_sha256: requestSha256(method, target, body) });
    const parsed = verifyReceipt(receipt, BODY, PUBKEY, {
      ...BIND,
      requestMethod: method,
      requestTarget: target,
      requestBody: body,
    });
    expect((parsed as ChannelDeliveryReceipt).request_sha256).toBe(requestSha256(method, target, body));
  });

  it("binds request_sha256 for a POST with a body", () => {
    const method = "POST";
    const target = "/p/weather";
    const body = new TextEncoder().encode('{"q":1}');
    const receipt = signChannelReceipt({ ...SIGNED, request_sha256: requestSha256(method, target, body) });
    const parsed = verifyReceipt(receipt, BODY, PUBKEY, {
      ...BIND,
      requestMethod: method,
      requestTarget: target,
      requestBody: body,
    });
    expect((parsed as ChannelDeliveryReceipt).request_sha256).toBe(requestSha256(method, target, body));
  });

  it("drops a trailing empty query like the gateway", () => {
    expect(normalizeRequestTarget("/p/foo?")).toBe("/p/foo");
    expect(requestSha256("GET", "/p/foo?", new Uint8Array())).toBe(requestSha256("GET", "/p/foo", new Uint8Array()));
    const receipt = signChannelReceipt({
      ...SIGNED,
      request_sha256: requestSha256("GET", "/p/foo", new Uint8Array()),
    });
    const parsed = verifyReceipt(receipt, BODY, PUBKEY, {
      ...BIND,
      requestMethod: "GET",
      requestTarget: "/p/foo?",
      requestBody: new Uint8Array(),
    });
    expect((parsed as ChannelDeliveryReceipt).request_sha256).toBe(requestSha256("GET", "/p/foo", new Uint8Array()));
  });

  it("keeps a non-empty query a=1", () => {
    const method = "GET";
    const target = "/p/foo?a=1";
    const body = new Uint8Array();
    expect(normalizeRequestTarget(target)).toBe(target);
    const receipt = signChannelReceipt({ ...SIGNED, request_sha256: requestSha256(method, target, body) });
    const parsed = verifyReceipt(receipt, BODY, PUBKEY, {
      ...BIND,
      requestMethod: method,
      requestTarget: target,
      requestBody: body,
    });
    expect((parsed as ChannelDeliveryReceipt).request_sha256).toBe(requestSha256(method, target, body));
    expect((parsed as ChannelDeliveryReceipt).request_sha256).not.toBe(requestSha256("GET", "/p/foo", body));
  });

  it("rejects bind values taken from the receipt lookup GET", () => {
    const lookupTarget = `${RECEIPTS_PATH}/channel:${CHANNEL_ID}:${SEQUENCE}`;
    expect(() =>
      verifyReceipt(SIGNED, BODY, PUBKEY, {
        ...BIND,
        requestMethod: "GET",
        requestTarget: lookupTarget,
        requestBody: new Uint8Array(),
      }),
    ).toThrow(ReceiptInvalid);
  });

  it("rejects a tampered request body", () => {
    const method = "POST";
    const target = "/p/weather";
    const body = new TextEncoder().encode('{"q":1}');
    const receipt = signChannelReceipt({ ...SIGNED, request_sha256: requestSha256(method, target, body) });
    expect(() =>
      verifyReceipt(receipt, BODY, PUBKEY, {
        ...BIND,
        requestMethod: method,
        requestTarget: target,
        requestBody: new TextEncoder().encode('{"q":2}'),
      }),
    ).toThrow(ReceiptInvalid);
  });

  it("rejects a different path or query", () => {
    const method = "GET";
    const target = "/p/weather?city=hanoi";
    const body = new Uint8Array();
    const receipt = signChannelReceipt({ ...SIGNED, request_sha256: requestSha256(method, target, body) });
    expect(() =>
      verifyReceipt(receipt, BODY, PUBKEY, {
        ...BIND,
        requestMethod: method,
        requestTarget: "/p/weather?city=saigon",
        requestBody: body,
      }),
    ).toThrow(ReceiptInvalid);
    expect(() =>
      verifyReceipt(receipt, BODY, PUBKEY, {
        ...BIND,
        requestMethod: method,
        requestTarget: "/p/other?city=hanoi",
        requestBody: body,
      }),
    ).toThrow(ReceiptInvalid);
  });

  it("rejects a swapped method", () => {
    const receipt = signChannelReceipt({
      ...SIGNED,
      request_sha256: requestSha256("GET", "/p/weather", new Uint8Array()),
    });
    expect(() =>
      verifyReceipt(receipt, BODY, PUBKEY, {
        ...BIND,
        requestMethod: "POST",
        requestTarget: "/p/weather",
        requestBody: new Uint8Array(),
      }),
    ).toThrow(ReceiptInvalid);
  });

  it("rejects a receipt replayed from a different request with the same channel and sequence", () => {
    const receipt = signChannelReceipt({
      ...SIGNED,
      request_sha256: requestSha256("GET", "/p/weather?city=hanoi", new Uint8Array()),
    });
    expect(() =>
      verifyReceipt(receipt, BODY, PUBKEY, {
        ...BIND,
        requestMethod: "POST",
        requestTarget: "/p/weather",
        requestBody: new TextEncoder().encode('{"q":1}'),
      }),
    ).toThrow(ReceiptInvalid);
  });

  it("rejects an uppercase request_sha256", () => {
    expect(() => verifyReceipt({ ...SIGNED, request_sha256: String(SIGNED.request_sha256).toUpperCase() }, BODY, PUBKEY, BIND)).toThrow(
      /request_sha256/,
    );
  });

  it("rejects a missing request_sha256", () => {
    const tampered = { ...SIGNED };
    delete tampered.request_sha256;
    expect(() => verifyReceipt(tampered, BODY, PUBKEY, BIND)).toThrow(/request_sha256/);
  });

  it("rejects a channel receipt without request bind options", () => {
    expect(() =>
      verifyReceipt(SIGNED, BODY, PUBKEY, {
        channelId: CHANNEL_ID,
        sequence: SEQUENCE,
        settledSompi: SETTLED,
      }),
    ).toThrow(/requestMethod/);
  });
});

describe("KasGateClient.enforceChannelReceipt", () => {
  it("verifies a receipt from the X-KasGate-Receipt header", async () => {
    const fetchImpl = vi.fn(async (input) => {
      throw new Error(`unexpected fetch ${String(input)}`);
    }) as unknown as typeof fetch;
    const raw = responseWithUrl(
      BODY,
      { status: 200, headers: { "X-KasGate-Receipt": encodeReceipt(SIGNED) } },
      GATEWAY,
    );
    await client(fetchImpl).enforceChannelReceipt(raw, BIND);
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it("rejects bind values taken from the receipt lookup GET", async () => {
    const fetchImpl = vi.fn(async (input) => {
      throw new Error(`unexpected fetch ${String(input)}`);
    }) as unknown as typeof fetch;
    const raw = responseWithUrl(
      BODY,
      { status: 200, headers: { "X-KasGate-Receipt": encodeReceipt(SIGNED) } },
      GATEWAY,
    );
    const lookupTarget = `${RECEIPTS_PATH}/channel:${CHANNEL_ID}:${SEQUENCE}`;
    await expect(
      client(fetchImpl).enforceChannelReceipt(raw, {
        ...BIND,
        requestMethod: "GET",
        requestTarget: lookupTarget,
        requestBody: new Uint8Array(),
      }),
    ).rejects.toBeInstanceOf(ReceiptInvalid);
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it("verifies a receipt from the X-KasGate-Receipt trailer", async () => {
    const fetchImpl = vi.fn(async (input) => {
      throw new Error(`unexpected fetch ${String(input)}`);
    }) as unknown as typeof fetch;
    const raw = responseWithUrl(BODY, { status: 200 }, GATEWAY);
    Object.defineProperty(raw, "trailers", {
      value: Promise.resolve(new Headers({ "X-KasGate-Receipt": encodeReceipt(SIGNED) })),
    });
    await client(fetchImpl).enforceChannelReceipt(raw, BIND);
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it("falls back to GET /v1/receipts/channel:<id>:<seq>", async () => {
    const fetchImpl = vi.fn(async (input) => {
      const url = String(input);
      expect(url.includes(`/v1/receipts/channel:${CHANNEL_ID}:${SEQUENCE}`) || url.includes(encodeURIComponent(`channel:${CHANNEL_ID}:${SEQUENCE}`))).toBe(true);
      return new Response(JSON.stringify(SIGNED), { status: 200, headers: { "content-type": "application/json" } });
    }) as unknown as typeof fetch;
    const raw = responseWithUrl(BODY, { status: 200 }, GATEWAY);
    await client(fetchImpl).enforceChannelReceipt(raw, BIND);
    expect(fetchImpl).toHaveBeenCalled();
  });

  it("throws ReceiptMissing when the lookup is 404", async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({ error: "receipt_not_found" }), { status: 404 })) as unknown as typeof fetch;
    const raw = responseWithUrl(BODY, { status: 200 }, GATEWAY);
    await expect(
      client(fetchImpl).enforceChannelReceipt(raw, BIND),
    ).rejects.toBeInstanceOf(ReceiptMissing);
  });

  it("throws ReceiptInvalid when the lookup is 503", async () => {
    const fetchImpl = vi.fn(async () => new Response(JSON.stringify({ error: "service_unavailable" }), { status: 503 })) as unknown as typeof fetch;
    const raw = responseWithUrl(BODY, { status: 200 }, GATEWAY);
    await expect(
      client(fetchImpl).enforceChannelReceipt(raw, BIND),
    ).rejects.toSatisfy((err: unknown) => err instanceof ReceiptInvalid && /503/.test(String(err)));
  });

  it("fails a 402 without looking up a receipt", async () => {
    const fetchImpl = vi.fn(async (input) => {
      throw new Error(`unexpected fetch ${String(input)}`);
    }) as unknown as typeof fetch;
    const raw = responseWithUrl(
      JSON.stringify({
        error: "channel_payment_rejected",
        reason: "channels_disabled",
        message: "off",
      }),
      { status: 402, headers: { "content-type": "application/json" } },
      GATEWAY,
    );
    await expect(
      client(fetchImpl).enforceChannelReceipt(raw, BIND),
    ).rejects.toBeInstanceOf(PaymentRejectedError);
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it("rejects disagreeing X-KasGate-Receipt header and trailer", async () => {
    const fetchImpl = vi.fn(async (input) => {
      throw new Error(`unexpected fetch ${String(input)}`);
    }) as unknown as typeof fetch;
    const other = signChannelReceipt({ ...SIGNED, sequence: SEQUENCE + 1 });
    const raw = responseWithUrl(
      BODY,
      { status: 200, headers: { "X-KasGate-Receipt": encodeReceipt(SIGNED) } },
      GATEWAY,
    );
    Object.defineProperty(raw, "trailers", {
      value: Promise.resolve(new Headers({ "X-KasGate-Receipt": encodeReceipt(other) })),
    });
    await expect(
      client(fetchImpl).enforceChannelReceipt(raw, BIND),
    ).rejects.toBeInstanceOf(ReceiptInvalid);
    expect(fetchImpl).not.toHaveBeenCalled();
  });
});

describe("on-chain KasGateClient rejects a channel receipt", () => {
  it("rejects a validly signed channel receipt in the header", async () => {
    const fetchImpl = paidThen((txId) => settled(txId, { "X-KasGate-Receipt": encodeReceipt(SIGNED) }, BODY));
    await expect(client(fetchImpl).get(GATEWAY)).rejects.toBeInstanceOf(ReceiptInvalid);
  });

  it("rejects a validly signed channel receipt in the trailer", async () => {
    const fetchImpl = paidThen((txId) =>
      settled(txId, {}, BODY, new Headers({ "X-KasGate-Receipt": encodeReceipt(SIGNED) })),
    );
    await expect(client(fetchImpl).get(GATEWAY)).rejects.toBeInstanceOf(ReceiptInvalid);
  });

  it("rejects a validly signed channel receipt from lookup", async () => {
    const fetchImpl = paidThen((txId, url) => {
      if (url.includes("/v1/receipts/")) {
        return new Response(JSON.stringify(SIGNED), { status: 200, headers: { "content-type": "application/json" } });
      }
      return settled(txId, {}, BODY);
    });
    await expect(client(fetchImpl).get(GATEWAY)).rejects.toBeInstanceOf(ReceiptInvalid);
  });
});

describe("requestSha256 CONTRACTS vector", () => {
  const vectorPath = fileURLToPath(new URL("../../../tests/integration/request_sha256.vector.json", import.meta.url));
  const vector = JSON.parse(readFileSync(vectorPath, "utf8")) as {
    hash_cases: { name: string; method: string; target: string; body_utf8: string; request_sha256: string }[];
  };

  it("includes the empty-query and a=1 cases", () => {
    const names = new Set(vector.hash_cases.map((entry) => entry.name));
    expect(names).toContain("GET trailing empty query");
    expect(names).toContain("GET with query a=1");
    expect(names).toContain("GET /p/foo");
    const byName = Object.fromEntries(vector.hash_cases.map((entry) => [entry.name, entry]));
    expect(byName["GET trailing empty query"]!.request_sha256).toBe(byName["GET /p/foo"]!.request_sha256);
    expect(byName["GET with query a=1"]!.request_sha256).not.toBe(byName["GET /p/foo"]!.request_sha256);
  });

  it.each(vector.hash_cases)("$name matches the Python fingerprint", (entry) => {
    const body = new TextEncoder().encode(entry.body_utf8);
    expect(requestSha256(entry.method, entry.target, body)).toBe(entry.request_sha256);
  });
});


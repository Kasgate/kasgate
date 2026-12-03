import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import { KasGateClient, receiptOf } from "../src/client.js";
import { ReceiptInvalid, ReceiptMissing } from "../src/errors.js";
import { encodeHeader } from "../src/protocol.js";
import { verifyReceipt, type DeliveryReceipt } from "../src/receipt.js";
import { PAYER_KEY, fakePaymentBuilder, jsonResponse, requiredHeader, utxo } from "./helpers.js";

const FIXTURE = fileURLToPath(new URL("../../../tests/fixtures/kasgate-receipt-v1/", import.meta.url));
const BODY = readFileSync(`${FIXTURE}body`);
const RECEIPT = JSON.parse(readFileSync(`${FIXTURE}receipt.json`, "utf8")) as DeliveryReceipt;
const PUBKEY = (JSON.parse(readFileSync(`${FIXTURE}keypair.json`, "utf8")) as { pubkey: string }).pubkey;
const WRONG_KEY = "11".repeat(32);
const ENDPOINT = "https://gateway.test/p/kas-price";

function client(fetchImpl: typeof fetch, extras: ConstructorParameters<typeof KasGateClient>[1] = {}) {
  return new KasGateClient(PAYER_KEY, {
    network: "kaspa:testnet-10",
    useFreeTrials: false,
    unavailableRetryDelayMs: 0,
    fetch: fetchImpl,
    utxoProvider: async () => [utxo(10n * 100_000_000n)],
    paymentBuilder: fakePaymentBuilder,
    ...extras,
  });
}

function settled(txId: string, headers: Record<string, string> = {}, body: Uint8Array = BODY, trailers?: Headers) {
  const encoded = encodeHeader({
    txId,
    settled: true,
    network: "kaspa:testnet-10",
    usdValueAtSettlement: "1.23456789",
    ...(headers["PAYMENT-RESPONSE"] ? {} : {}),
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

function settledWithReceipt(txId: string, receipt: DeliveryReceipt = RECEIPT) {
  return new Response(BODY, {
    status: 200,
    headers: {
      "content-type": "application/json",
      "PAYMENT-RESPONSE": encodeHeader({
        txId,
        settled: true,
        network: "kaspa:testnet-10",
        usdValueAtSettlement: "1.23456789",
        extensions: { kasgate: { receipt } },
      }),
    },
  });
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

describe("verifyReceipt", () => {
  it("verifies the saved valid receipt against the fixture pubkey", () => {
    const parsed = verifyReceipt(RECEIPT, BODY, PUBKEY);
    expect(parsed.scheme).toBe("kasgate-receipt-v1");
    expect(parsed.key_id).toBe(PUBKEY);
    expect(parsed.response_status).toBe(200);
  });

  it("fails when one byte of raw_body is flipped", () => {
    const flipped = Uint8Array.from(BODY, (byte, i) => (i === 0 ? byte ^ 1 : byte));
    expect(() => verifyReceipt(RECEIPT, flipped, PUBKEY)).toThrow(ReceiptInvalid);
  });

  it("fails when a canonical field is flipped", () => {
    expect(() => verifyReceipt({ ...RECEIPT, txid: "ab".repeat(32) }, BODY, PUBKEY)).toThrow(ReceiptInvalid);
    expect(() => verifyReceipt({ ...RECEIPT, response_status: 502 }, BODY, PUBKEY)).toThrow(ReceiptInvalid);
  });

  it("fails when the signature is from the wrong key", () => {
    expect(() => verifyReceipt(RECEIPT, BODY, WRONG_KEY)).toThrow(ReceiptInvalid);
  });

  it("still verifies a key retired after settled_at but before now", () => {
    const parsed = verifyReceipt(RECEIPT, BODY, [
      {
        key_id: PUBKEY,
        pubkey: PUBKEY,
        valid_from: "2026-01-01T00:00:00.000Z",
        valid_until: "2026-12-03T09:16:00.000Z",
      },
    ]);
    expect(parsed.key_id).toBe(PUBKEY);
  });

  it("rejects a receipt whose settled_at falls outside the key window", () => {
    expect(() =>
      verifyReceipt(RECEIPT, BODY, [
        {
          key_id: PUBKEY,
          pubkey: PUBKEY,
          valid_from: "2026-01-01T00:00:00.000Z",
          valid_until: "2026-12-03T09:15:00.000Z",
        },
      ]),
    ).toThrow(ReceiptInvalid);
    expect(() =>
      verifyReceipt(RECEIPT, BODY, [
        {
          key_id: PUBKEY,
          pubkey: PUBKEY,
          valid_from: "2026-12-03T09:15:00.001Z",
          valid_until: null,
        },
      ]),
    ).toThrow(ReceiptInvalid);
  });
});

describe("KasGateClient verifyReceipt", () => {
  it("verifies a receipt nested in PAYMENT-RESPONSE", async () => {
    const fetchImpl = paidThen((txId, url) => {
      expect(url).not.toContain("/v1/receipts/");
      return settledWithReceipt(txId);
    });
    const response = await client(fetchImpl, { verifyReceipt: true, receiptSigningPubkey: PUBKEY }).get(ENDPOINT);
    expect(receiptOf(response)?.txId).toBeTruthy();
  });

  it("verifies a receipt in the X-KasGate-Receipt trailer", async () => {
    const fetchImpl = paidThen((txId) =>
      settled(txId, {}, BODY, new Headers({ "X-KasGate-Receipt": encodeHeader(RECEIPT) })),
    );
    const response = await client(fetchImpl, { verifyReceipt: true, receiptSigningPubkey: PUBKEY }).get(ENDPOINT);
    expect(receiptOf(response)?.txId).toBeTruthy();
  });

  it("falls back to GET /v1/receipts/{txid} when the trailer is absent", async () => {
    const fetchImpl = paidThen((txId, url) => {
      if (url.includes("/v1/receipts/")) {
        expect(url.endsWith(`/v1/receipts/${txId}`) || url.includes(encodeURIComponent(txId))).toBe(true);
        return new Response(JSON.stringify(RECEIPT), { status: 200, headers: { "content-type": "application/json" } });
      }
      return settled(txId);
    });
    const response = await client(fetchImpl, { verifyReceipt: true, receiptSigningPubkey: PUBKEY }).get(ENDPOINT);
    expect(receiptOf(response)?.txId).toBeTruthy();
    const urls = vi.mocked(fetchImpl).mock.calls.map(([input]) => String(input));
    expect(urls.some((item) => item.includes("/v1/receipts/"))).toBe(true);
  });

  it("throws ReceiptMissing when the lookup is 404", async () => {
    const fetchImpl = paidThen((txId, url) => {
      if (url.includes("/v1/receipts/")) return new Response("{}", { status: 404 });
      return settled(txId);
    });
    await expect(
      client(fetchImpl, { verifyReceipt: true, receiptSigningPubkey: PUBKEY }).get(ENDPOINT),
    ).rejects.toBeInstanceOf(ReceiptMissing);
  });

  it("does not require a receipt or X-KasGate-Response-Hash on the 402 quote", async () => {
    const fetchImpl = paidThen((txId) => settledWithReceipt(txId));
    await client(fetchImpl, { verifyReceipt: true, receiptSigningPubkey: PUBKEY }).get(ENDPOINT);
    const first = vi.mocked(fetchImpl).mock.results[0]?.value as Response;
    const quote = await first;
    expect(quote.status).toBe(402);
    expect(quote.headers.get("PAYMENT-RESPONSE")).toBeNull();
    expect(quote.headers.get("X-KasGate-Response-Hash")).toBeNull();
    expect(quote.headers.get("X-KasGate-Receipt")).toBeNull();
  });
});

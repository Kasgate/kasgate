import { afterEach, describe, expect, it, vi } from "vitest";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex } from "@noble/hashes/utils.js";
import { KasGateClient, receiptOf } from "../src/client.js";
import { ResponseHashMismatchError } from "../src/errors.js";
import {
  PAYER_KEY,
  fakePaymentBuilder,
  jsonResponse,
  receiptHeader,
  requiredHeader,
  utxo,
} from "./helpers.js";

const URL = "https://gateway.test/p/demo";
const BODY = { ok: true };
const BODY_BYTES = new TextEncoder().encode(JSON.stringify(BODY));
const DIGEST = bytesToHex(sha256(BODY_BYTES));
const WRONG = "ab".repeat(32);
const MALFORMED = "NOT-A-HASH";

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

function paidThen(after: (txId: string) => Response) {
  const fetchImpl: typeof fetch = vi.fn(async (_input, init) => {
    const signature = new Headers(init?.headers).get("PAYMENT-SIGNATURE");
    if (signature === null) {
      return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() });
    }
    const payload = JSON.parse(Buffer.from(signature, "base64").toString("utf8")) as { txId: string };
    return after(payload.txId);
  }) as unknown as typeof fetch;
  return fetchImpl;
}

function settled(txId: string, headers: Record<string, string> = {}) {
  return jsonResponse(200, BODY, { "PAYMENT-RESPONSE": receiptHeader(txId), ...headers });
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("response hash on paid receipts", () => {
  it("records a matching X-KasGate-Response-Hash", async () => {
    const response = await client(paidThen((txId) => settled(txId, { "X-KasGate-Response-Hash": DIGEST }))).get(URL);
    const receipt = receiptOf(response);
    expect(receipt?.responseSha256).toBe(DIGEST);
    expect(receipt?.responseHashHeader).toBe(DIGEST);
    expect(receipt?.responseHashMatch).toBe(true);
    expect(await response.json()).toEqual(BODY);
  });

  it("reports a mismatch without throwing when verifyResponseHash is off", async () => {
    const response = await client(paidThen((txId) => settled(txId, { "X-KasGate-Response-Hash": WRONG }))).get(URL);
    const receipt = receiptOf(response);
    expect(receipt?.responseSha256).toBe(DIGEST);
    expect(receipt?.responseHashHeader).toBe(WRONG);
    expect(receipt?.responseHashMatch).toBe(false);
  });

  it("throws ResponseHashMismatchError when verifyResponseHash is on and the header does not match", async () => {
    const c = client(paidThen((txId) => settled(txId, { "X-KasGate-Response-Hash": WRONG })), { verifyResponseHash: true });
    try {
      await c.get(URL);
      throw new Error("expected ResponseHashMismatchError");
    } catch (err) {
      expect(err).toBeInstanceOf(ResponseHashMismatchError);
      const mismatch = err as ResponseHashMismatchError;
      expect(mismatch.responseSha256).toBe(DIGEST);
      expect(mismatch.responseHashHeader).toBe(WRONG);
    }
  });

  it("treats a malformed header as a mismatch when verifying", async () => {
    const c = client(paidThen((txId) => settled(txId, { "X-KasGate-Response-Hash": MALFORMED })), { verifyResponseHash: true });
    await expect(c.get(URL)).rejects.toBeInstanceOf(ResponseHashMismatchError);
  });

  it("leaves match null when the header is absent, even with verifyResponseHash", async () => {
    const response = await client(paidThen((txId) => settled(txId)), { verifyResponseHash: true }).get(URL);
    const receipt = receiptOf(response);
    expect(receipt?.responseSha256).toBe(DIGEST);
    expect(receipt?.responseHashHeader).toBeNull();
    expect(receipt?.responseHashMatch).toBeNull();
  });
});

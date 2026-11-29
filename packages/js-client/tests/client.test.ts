import { describe, expect, it, vi } from "vitest";
import { KasGateClient, trialReceiptOf } from "../src/client.js";
import { InvalidBalanceSignatureError, InvalidChallengeError } from "../src/errors.js";
import {
  PREPAID_BALANCE_READ_PURPOSE,
  PREPAID_REFUNDS_READ_PURPOSE,
  HEADER_BALANCE_SIGNATURE,
  HEADER_BALANCE_TIMESTAMP,
} from "../src/constants.js";
import { buildPrepaidBalanceReadMessage, buildPrepaidRefundsReadMessage } from "../src/prepaid.js";
import { buildTrialCallMessage } from "../src/trials.js";
import { encodeHeader } from "../src/protocol.js";
import { verifyMessage } from "../src/keys.js";
import { jsonResponse, PAYER_KEY, payer, requiredHeader, receiptHeader, utxo, futureExpiry, NONCE } from "./helpers.js";

const URL = "https://gateway.test/p/demo";
const MERCHANT_ID = "11111111-1111-4111-8111-111111111111";

function trialChallenge(overrides: Record<string, unknown> = {}) {
  const expiresAt = futureExpiry();
  const message = buildTrialCallMessage({
    domain: "gateway.test",
    address: payer.address,
    merchantId: MERCHANT_ID,
    slug: "demo",
    method: "GET",
    path: "/p/demo",
    bodyHash: "-",
    nonce: NONCE,
    expiresAt,
  });
  return {
    nonce: NONCE,
    message,
    slug: "demo",
    merchant_id: MERCHANT_ID,
    payer_address: payer.address,
    method: "GET",
    path: "/p/demo",
    body_hash: "-",
    free_trial_calls: 2,
    calls_used: 0,
    remaining: 2,
    expires_at: expiresAt,
    ...overrides,
  };
}

function trialReceiptHeader() {
  return encodeHeader({
    trialCallId: "22222222-2222-4222-8222-222222222222",
    nonce: NONCE,
    limit: 2,
    remaining: 1,
    status: "used",
  });
}

describe("trials", () => {
  it("answers a 402 trial offer with X-KasGate-Trial and reads X-KasGate-Trial-Receipt", async () => {
    const fetchImpl = vi.fn(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/trials/challenge") && init?.method === "POST") {
        return jsonResponse(201, trialChallenge());
      }
      const trial = new Headers(init?.headers).get("X-KasGate-Trial");
      if (trial !== null) {
        return jsonResponse(200, { ok: true }, { "X-KasGate-Trial-Receipt": trialReceiptHeader() });
      }
      return jsonResponse(
        402,
        { error: "payment_required" },
        {
          "PAYMENT-REQUIRED": requiredHeader(),
          "X-KasGate-Trial-Offer": encodeHeader({
            scheme: "kasgate-trial-v1",
            freeTrialCalls: 2,
            challengeUrl: "https://gateway.test/v1/trials/challenge",
            statusUrl: "https://gateway.test/v1/trials/status",
          }),
        },
      );
    }) as unknown as typeof fetch;
    const client = new KasGateClient(PAYER_KEY, {
      unavailableRetryDelayMs: 0,
      fetch: fetchImpl,
      utxoProvider: async () => [utxo(10n * 100_000_000n)],
    });
    const response = await client.get(URL);
    expect(response.status).toBe(200);
    const receipt = trialReceiptOf(response);
    expect(receipt?.status).toBe("used");
    expect(receipt?.remaining).toBe(1);
    expect(receipt?.nonce).toBe(NONCE);
    const trialCalls = vi.mocked(fetchImpl).mock.calls.filter((call) => String(call[0]).endsWith("/p/demo"));
    // unpaid 402, then the signed trial call. Nothing is paid.
    expect(trialCalls.length).toBe(2);
  });

  it("refuses to sign a trial challenge for another path", async () => {
    const fetchImpl = vi.fn(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/trials/challenge")) {
        return jsonResponse(201, trialChallenge({ path: "/p/other", message: "tampered" }));
      }
      return jsonResponse(200, {});
    }) as unknown as typeof fetch;
    const client = new KasGateClient(PAYER_KEY, { fetch: fetchImpl });
    await expect(client.trialRequest("GET", URL)).rejects.toBeInstanceOf(InvalidChallengeError);
  });
});

describe("prepaid signed reads", () => {
  it("signs a balance read with purpose kasgate:v1:prepaid-balance-read", async () => {
    const fetchImpl = vi.fn(async (input, init) => {
      const headers = new Headers(init?.headers);
      const timestamp = headers.get(HEADER_BALANCE_TIMESTAMP);
      const signature = headers.get(HEADER_BALANCE_SIGNATURE);
      expect(timestamp).toMatch(/^[0-9]+$/);
      expect(signature).toMatch(/^[0-9a-f]{128}$/);
      const message = buildPrepaidBalanceReadMessage({
        domain: "gateway.test",
        address: payer.address,
        slug: "demo",
        timestamp: Number(timestamp),
      });
      expect(message).toContain(PREPAID_BALANCE_READ_PURPOSE);
      expect(verifyMessage(message, signature ?? "", payer.publicKeyHex)).toBe(true);
      return jsonResponse(200, {
        merchant_id: MERCHANT_ID,
        payer_address: payer.address,
        balance_sompi: "100000000",
        deposited_sompi: "100000000",
        debited_sompi: "0",
        updated_at: futureExpiry(),
        refunded_sompi: "0",
        expired_sompi: "0",
        refund_hold_sompi: "0",
        spendable_sompi: "100000000",
        expires_at: futureExpiry(),
        credited_sompi: "0",
      });
    }) as unknown as typeof fetch;
    const client = new KasGateClient(PAYER_KEY, { fetch: fetchImpl });
    const balance = await client.prepaidBalance("https://gateway.test", "demo");
    expect(balance.spendable_sompi).toBe("100000000");
    expect(balance.payer_address).toBe(payer.address);
  });

  it("signs refunds status with purpose kasgate:v1:refunds-status-read, not the balance-read purpose", async () => {
    const fetchImpl = vi.fn(async (_input, init) => {
      const headers = new Headers(init?.headers);
      const timestamp = Number(headers.get(HEADER_BALANCE_TIMESTAMP));
      const signature = headers.get(HEADER_BALANCE_SIGNATURE) ?? "";
      const refunds = buildPrepaidRefundsReadMessage({
        domain: "gateway.test",
        address: payer.address,
        slug: "demo",
        timestamp,
      });
      const balance = buildPrepaidBalanceReadMessage({
        domain: "gateway.test",
        address: payer.address,
        slug: "demo",
        timestamp,
      });
      expect(refunds).toContain(PREPAID_REFUNDS_READ_PURPOSE);
      expect(refunds).not.toContain(PREPAID_BALANCE_READ_PURPOSE);
      expect(verifyMessage(refunds, signature, payer.publicKeyHex)).toBe(true);
      expect(verifyMessage(balance, signature, payer.publicKeyHex)).toBe(false);
      return jsonResponse(200, []);
    }) as unknown as typeof fetch;
    const client = new KasGateClient(PAYER_KEY, { fetch: fetchImpl });
    expect(await client.prepaidRefunds("https://gateway.test", "demo")).toEqual([]);
  });

  it("raises InvalidBalanceSignatureError on 401 invalid_balance_signature", async () => {
    const fetchImpl = vi.fn(async () =>
      jsonResponse(401, { error: "invalid_balance_signature", message: "bad purpose" }),
    ) as unknown as typeof fetch;
    const client = new KasGateClient(PAYER_KEY, { fetch: fetchImpl });
    await expect(client.prepaidBalance("https://gateway.test", "demo")).rejects.toBeInstanceOf(
      InvalidBalanceSignatureError,
    );
  });

  it("returns only public fields on an unsigned balance read", async () => {
    const fetchImpl = vi.fn(async (_input, init) => {
      expect(new Headers(init?.headers).get(HEADER_BALANCE_SIGNATURE)).toBeNull();
      return jsonResponse(200, { spendable_sompi: "0", expires_at: null });
    }) as unknown as typeof fetch;
    const client = new KasGateClient(PAYER_KEY, { fetch: fetchImpl });
    const balance = await client.prepaidBalance("https://gateway.test", "demo", { signed: false });
    expect(balance.spendable_sompi).toBe("0");
    expect(balance.balance_sompi).toBeNull();
  });
});

describe("credit status", () => {
  it("signs a credits challenge and returns one status page", async () => {
    const expiresAt = futureExpiry();
    const { buildPrepaidRefundMessage } = await import("../src/prepaid.js");
    const message = buildPrepaidRefundMessage({
      domain: "gateway.test",
      action: "credits",
      address: payer.address,
      merchantId: MERCHANT_ID,
      amountSompi: 0n,
      refundId: null,
      nonce: NONCE,
      expiresAt,
    });
    const fetchImpl = vi.fn(async (input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/prepaid/credits/challenge")) {
        return jsonResponse(201, {
          nonce: NONCE,
          message,
          action: "credits",
          slug: "demo",
          merchant_id: MERCHANT_ID,
          payer_address: payer.address,
          amount_sompi: "0",
          refund_id: null,
          expires_at: expiresAt,
        });
      }
      if (url.endsWith("/v1/prepaid/credits/status")) {
        const body = JSON.parse(String(init?.body)) as { nonce: string; signature: string };
        expect(body.nonce).toBe(NONCE);
        expect(body.signature).toMatch(/^[0-9a-f]{128}$/);
        return jsonResponse(200, {
          merchant_id: MERCHANT_ID,
          credited_sompi: "0",
          credit_balance_sompi: "0",
          refundable_sompi: "0",
          credit_count: 0,
          credits: [],
          next_cursor: null,
        });
      }
      return jsonResponse(500, { error: "unexpected" });
    }) as unknown as typeof fetch;
    const client = new KasGateClient(PAYER_KEY, { fetch: fetchImpl });
    const status = await client.creditStatus("https://gateway.test", "demo");
    expect(status.credit_count).toBe(0);
    expect(status.merchant_id).toBe(MERCHANT_ID);
  });
});

import { describe, expect, it, vi } from "vitest";
import { KasGateClient } from "../src/client.js";
import { ConfigurationError, PaymentReplayedError, PriceDriftExceededError } from "../src/errors.js";
import {
  HEADER_EXPECTED_PRICE_SOMPI,
  HEADER_MAX_DRIFT_BPS,
  HEADER_MAX_PRICE_SOMPI,
} from "../src/constants.js";
import { fakePaymentBuilder, jsonResponse, PAYER_KEY, requiredHeader, utxo } from "./helpers.js";

describe("js-client expected-price pinning", () => {
  it("forwards X-KasGate price-pin headers and throws PriceDriftExceededError on 409 without paying", async () => {
    const fetchMock = vi.fn(async (_input: string | URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      expect(headers.get(HEADER_EXPECTED_PRICE_SOMPI)).toBe("100000000");
      expect(headers.get(HEADER_MAX_DRIFT_BPS)).toBe("500");
      expect(headers.get(HEADER_MAX_PRICE_SOMPI)).toBe("120000000");
      return jsonResponse(409, {
        error: "price_drift_exceeded",
        code: "price_drift_exceeded",
        message: "quoted endpoint price exceeds buyer price pin",
        quoted_price_sompi: 200_000_000,
        expected_price_sompi: 100_000_000,
        max_allowed_price_sompi: 105_000_000,
      });
    });

    const client = new KasGateClient(PAYER_KEY, { fetch: fetchMock as typeof fetch });
    await expect(
      client.get("https://gateway.test/p/demo", {
        expectedPriceSompi: 100_000_000n,
        maxDriftBps: 500,
        maxPriceSompi: 120_000_000,
      }),
    ).rejects.toThrow(PriceDriftExceededError);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("rejects malformed, negative, NaN, Infinity, or orphan drift options fail-closed", async () => {
    const fetchMock = vi.fn(async () => jsonResponse(200, { ok: true }));
    const client = new KasGateClient(PAYER_KEY, { fetch: fetchMock as typeof fetch });

    await expect(client.get("https://gateway.test/p/demo", { expectedPriceSompi: 0 })).rejects.toThrow(ConfigurationError);
    await expect(client.get("https://gateway.test/p/demo", { expectedPriceSompi: -1 })).rejects.toThrow(ConfigurationError);
    await expect(client.get("https://gateway.test/p/demo", { expectedPriceSompi: Number.POSITIVE_INFINITY })).rejects.toThrow(ConfigurationError);
    await expect(client.get("https://gateway.test/p/demo", { expectedPriceSompi: Number.NaN })).rejects.toThrow(ConfigurationError);
    await expect(client.get("https://gateway.test/p/demo", { maxDriftBps: 100 })).rejects.toThrow(ConfigurationError);
    await expect(client.get("https://gateway.test/p/demo", { maxPriceSompi: 0n })).rejects.toThrow(ConfigurationError);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("js-client paid-retry 409 price_drift_exceeded", () => {
  for (const wrap of [false, true]) {
    it(`throws PriceDriftExceededError (not PaymentReplayedError) on paid retry 409 drift${wrap ? " wrapped in detail" : ""}`, async () => {
      const drift = {
        error: "price_drift_exceeded",
        code: "price_drift_exceeded",
        message: "quoted endpoint price exceeds buyer price pin",
        quoted_price_sompi: 200_000_000,
        expected_price_sompi: 100_000_000,
        max_allowed_price_sompi: 100_000_000,
      };
      let paid = 0;
      const fetchMock = vi.fn(async (_input: string | URL, init?: RequestInit) => {
        if (new Headers(init?.headers).get("PAYMENT-SIGNATURE") === null) {
          return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() });
        }
        paid += 1;
        return jsonResponse(409, wrap ? { detail: drift } : drift);
      });
      const client = new KasGateClient(PAYER_KEY, {
        fetch: fetchMock as typeof fetch,
        utxoProvider: async () => [utxo(10n * 100_000_000n)],
        paymentBuilder: fakePaymentBuilder,
      });
      const err = await client
        .get("https://gateway.test/p/demo", { expectedPriceSompi: 100_000_000n })
        .then(() => null, (e: unknown) => e);
      expect(err).toBeInstanceOf(PriceDriftExceededError);
      expect(err).not.toBeInstanceOf(PaymentReplayedError);
      expect((err as PriceDriftExceededError).quotedPriceSompi).toBe(200_000_000);
      expect(paid).toBe(1);
    });
  }
});

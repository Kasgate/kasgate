import { describe, expect, it, vi } from "vitest";
import { KasGateClient } from "../src/client.js";
import { ConfigurationError, PaymentStatusUnknownError } from "../src/errors.js";
import { DEFAULT_PAID_READ_TIMEOUT_MS } from "../src/constants.js";
import { PAYER_KEY, fakePaymentBuilder, jsonResponse, receiptHeader, requiredHeader, utxo } from "./helpers.js";

const URL = "https://gateway.test/p/demo";
const TX_ID = "ef".repeat(32);

function client(fetchImpl: typeof fetch, extras: ConstructorParameters<typeof KasGateClient>[1] = {}) {
  return new KasGateClient(PAYER_KEY, {
    network: "kaspa:testnet-10",
    useFreeTrials: false,
    fetch: fetchImpl,
    utxoProvider: async () => [utxo(10n * 100_000_000n)],
    paymentBuilder: fakePaymentBuilder,
    ...extras,
  });
}

describe("paid retry timeout", () => {
  it("defaults to a read timeout above the gateway settle+upstream caps", () => {
    const c = client(vi.fn(async () => jsonResponse(200, {})));
    expect(DEFAULT_PAID_READ_TIMEOUT_MS).toBe(60_000 + 120_000 + 30_000);
    expect(c.paidReadTimeoutMs).toBe(DEFAULT_PAID_READ_TIMEOUT_MS);
  });

  it("applies the paid read timeout only to the PAYMENT-SIGNATURE request", async () => {
    const signals: Array<AbortSignal | undefined> = [];
    const fetchImpl = vi.fn(async (input, init) => {
      signals.push(init?.signal);
      const signature = new Headers(init?.headers).get("PAYMENT-SIGNATURE");
      if (signature === null) {
        return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() });
      }
      return jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader(TX_ID) });
    });
    const response = await client(fetchImpl, { paidReadTimeoutMs: 210_000 }).get(URL);
    expect(response.status).toBe(200);
    const paidCalls = fetchImpl.mock.calls.filter((call) => new Headers(call[1]?.headers).get("PAYMENT-SIGNATURE") !== null);
    const probeCalls = fetchImpl.mock.calls.filter((call) => {
      const url = String(call[0]);
      const signature = new Headers(call[1]?.headers).get("PAYMENT-SIGNATURE");
      return signature === null && url.includes("/p/demo");
    });
    expect(probeCalls.length).toBeGreaterThan(0);
    expect(probeCalls.every((call) => call[1]?.signal === undefined)).toBe(true);
    expect(paidCalls.length).toBeGreaterThan(0);
    expect(paidCalls.every((call) => call[1]?.signal instanceof AbortSignal)).toBe(true);
  });

  it("raises PaymentStatusUnknownError with the txid when the paid retry times out, and does not repay", async () => {
    const fetchImpl = vi.fn(async (input, init) => {
      const signature = new Headers(init?.headers).get("PAYMENT-SIGNATURE");
      if (signature === null) {
        return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() });
      }
      await new Promise<never>((_, reject) => {
        const signal = init?.signal;
        if (signal === undefined) {
          reject(new Error("paid retry is missing a timeout signal"));
          return;
        }
        const abort = () => {
          const reason = signal.reason ?? new DOMException("The operation was aborted.", "AbortError");
          reject(reason);
        };
        if (signal.aborted) abort();
        else signal.addEventListener("abort", abort, { once: true });
      });
      return jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader(TX_ID) });
    });
    await expect(client(fetchImpl, { paidReadTimeoutMs: 50 }).get(URL)).rejects.toSatisfy((err: unknown) => {
      expect(err).toBeInstanceOf(PaymentStatusUnknownError);
      const unknown = err as PaymentStatusUnknownError;
      expect(unknown.txId).toBe(TX_ID);
      expect(unknown.message).toContain(TX_ID);
      expect(unknown.message).toContain("/v1/receipts/");
      expect(unknown.message).toContain("may have been sent");
      expect(unknown.message).not.toContain("was broadcast");
      return true;
    });
    const paidCalls = fetchImpl.mock.calls.filter((call) => new Headers(call[1]?.headers).get("PAYMENT-SIGNATURE") !== null);
    expect(paidCalls).toHaveLength(1);
  });

  it("rejects a non-positive paidReadTimeoutMs", () => {
    expect(() => client(vi.fn(async () => jsonResponse(200, {})), { paidReadTimeoutMs: 0 })).toThrow(ConfigurationError);
  });

  it("maps a fetch TypeError after the signed request starts to PaymentStatusUnknownError, and does not repay", async () => {
    const fetchImpl = vi.fn(async (input, init) => {
      const signature = new Headers(init?.headers).get("PAYMENT-SIGNATURE");
      if (signature === null) {
        return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() });
      }
      throw new TypeError("fetch failed");
    });
    await expect(client(fetchImpl).get(URL)).rejects.toSatisfy((err: unknown) => {
      expect(err).toBeInstanceOf(PaymentStatusUnknownError);
      const unknown = err as PaymentStatusUnknownError;
      expect(unknown.txId).toBe(TX_ID);
      expect(unknown.message).toContain("may have been sent");
      expect(unknown.message).toContain(`/v1/receipts/${TX_ID}`);
      expect(unknown.message).not.toContain("was broadcast");
      return true;
    });
    const paidCalls = fetchImpl.mock.calls.filter((call) => new Headers(call[1]?.headers).get("PAYMENT-SIGNATURE") !== null);
    expect(paidCalls).toHaveLength(1);
  });

  it("leaves a fetch TypeError before signing unchanged", async () => {
    const fetchImpl = vi.fn(async () => {
      throw new TypeError("fetch failed");
    });
    await expect(client(fetchImpl).get(URL)).rejects.toSatisfy((err: unknown) => {
      expect(err).toBeInstanceOf(TypeError);
      expect(err).not.toBeInstanceOf(PaymentStatusUnknownError);
      expect((err as TypeError).message).toBe("fetch failed");
      return true;
    });
  });

  it("honours the user abort signal when AbortSignal.any is unavailable, and does not repay", async () => {
    const originalDescriptor = Object.getOwnPropertyDescriptor(AbortSignal, "any");
    Object.defineProperty(AbortSignal, "any", { value: undefined, configurable: true, writable: true });
    try {
      let releasePaid: () => void = () => {};
      const paidStarted = new Promise<void>((resolve) => {
        releasePaid = resolve;
      });
      const fetchImpl = vi.fn(async (input, init) => {
        const signature = new Headers(init?.headers).get("PAYMENT-SIGNATURE");
        if (signature === null) {
          return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() });
        }
        releasePaid();
        await new Promise<never>((_, reject) => {
          const signal = init?.signal;
          if (signal === undefined) {
            reject(new Error("paid retry is missing a timeout signal"));
            return;
          }
          const abort = () => {
            const reason = signal.reason ?? new DOMException("The operation was aborted.", "AbortError");
            reject(reason);
          };
          if (signal.aborted) abort();
          else signal.addEventListener("abort", abort, { once: true });
        });
        return jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader(TX_ID) });
      });
      const user = new AbortController();
      const pending = client(fetchImpl, { paidReadTimeoutMs: 5_000 }).get(URL, { signal: user.signal });
      await paidStarted;
      user.abort();
      await expect(pending).rejects.toSatisfy((err: unknown) => {
        expect(err).toBeInstanceOf(PaymentStatusUnknownError);
        const unknown = err as PaymentStatusUnknownError;
        expect(unknown.txId).toBe(TX_ID);
        expect(unknown.message).toContain("may have been sent");
        return true;
      });
      const paidCalls = fetchImpl.mock.calls.filter((call) => new Headers(call[1]?.headers).get("PAYMENT-SIGNATURE") !== null);
      expect(paidCalls).toHaveLength(1);
    } finally {
      if (originalDescriptor === undefined) {
        Reflect.deleteProperty(AbortSignal, "any");
      } else {
        Object.defineProperty(AbortSignal, "any", originalDescriptor);
      }
    }
  });

  it("does not accumulate abort listeners on a reused user signal across paid requests", async () => {
    const originalDescriptor = Object.getOwnPropertyDescriptor(AbortSignal, "any");
    Object.defineProperty(AbortSignal, "any", { value: undefined, configurable: true, writable: true });
    try {
      const user = new AbortController();
      const add = vi.spyOn(user.signal, "addEventListener");
      const remove = vi.spyOn(user.signal, "removeEventListener");
      const fetchImpl = vi.fn(async (input, init) => {
        const signature = new Headers(init?.headers).get("PAYMENT-SIGNATURE");
        if (signature === null) {
          return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() });
        }
        return jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader(TX_ID) });
      });
      const c = client(fetchImpl, { paidReadTimeoutMs: 5_000 });
      const rounds = 5;
      for (let i = 0; i < rounds; i += 1) {
        const response = await c.get(URL, { signal: user.signal });
        expect(response.status).toBe(200);
      }
      const abortAdds = add.mock.calls.filter((call) => call[0] === "abort");
      const abortRemoves = remove.mock.calls.filter((call) => call[0] === "abort");
      expect(abortAdds).toHaveLength(rounds);
      expect(abortRemoves).toHaveLength(rounds);
      const addedListeners = abortAdds.map((call) => call[1]);
      const removedListeners = abortRemoves.map((call) => call[1]);
      expect(removedListeners).toEqual(addedListeners);
    } finally {
      if (originalDescriptor === undefined) {
        Reflect.deleteProperty(AbortSignal, "any");
      } else {
        Object.defineProperty(AbortSignal, "any", originalDescriptor);
      }
    }
  });
});

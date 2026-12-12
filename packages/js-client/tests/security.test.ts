import { afterEach, describe, expect, it, vi } from "vitest";
import {
  BudgetExceededError,
  ConfigurationError,
  FeeSplitMismatchError,
  InvalidChallengeError,
  NetworkMismatchError,
  PaymentReceiptError,
  PaymentReplayedError,
  PriceCapExceededError,
} from "../src/errors.js";
import { KasGateClient, receiptOf } from "../src/client.js";
import { computeFeeSplit, encodeHeader, paymentSignatureToHeader } from "../src/protocol.js";
import {
  FEE_SOMPI,
  MERCHANT_SOMPI,
  NONCE,
  PAYER_KEY,
  PRICE,
  TX_ID,
  challenge,
  envelopeHeader,
  fakePaymentBuilder,
  jsonResponse,
  merchant,
  payer,
  receiptHeader,
  requiredHeader,
  treasury,
  utxo,
} from "./helpers.js";

const URL = "https://gateway.test/p/demo";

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

function paidThen(after: (signature: string) => Response, firstHeaders: Record<string, string> = {}) {
  let calls = 0;
  const fetchImpl: typeof fetch = vi.fn(async (_input, init) => {
    calls += 1;
    const headers = new Headers(init?.headers);
    const signature = headers.get("PAYMENT-SIGNATURE");
    if (signature === null) {
      return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader(), ...firstHeaders });
    }
    return after(signature);
  }) as unknown as typeof fetch;
  return { fetchImpl, calls: () => calls };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("adversarial offer handling", () => {
  it("refuses a malformed PAYMENT-REQUIRED header before signing", async () => {
    const fetchImpl = vi.fn(async () =>
      jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": "%%%not-base64%%%" }),
    ) as unknown as typeof fetch;
    await expect(client(fetchImpl).get(URL)).rejects.toBeInstanceOf(InvalidChallengeError);
    expect(
      vi.mocked(fetchImpl).mock.calls.every(([, init]) => new Headers(init?.headers).get("PAYMENT-SIGNATURE") === null),
    ).toBe(true);
  });

  it("refuses a challenge on the wrong network before signing", async () => {
    const header = requiredHeader({
      network: "kaspa:mainnet",
      payTo: merchant.address.replace("kaspatest:", "kaspa:"),
      platformFee: { feeTo: treasury.address.replace("kaspatest:", "kaspa:"), feeAmount: FEE_SOMPI.toString() },
    });
    // The address rewrite may not be a valid kaspa: checksum; use the raw network mismatch with valid testnet addresses first.
    const fetchImpl = vi.fn(async () =>
      jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader({ network: "kaspa:mainnet" }) }),
    ) as unknown as typeof fetch;
    await expect(client(fetchImpl).get(URL)).rejects.toBeInstanceOf(NetworkMismatchError);
    expect(
      vi.mocked(fetchImpl).mock.calls.every(([, init]) => new Headers(init?.headers).get("PAYMENT-SIGNATURE") === null),
    ).toBe(true);
  });

  it("refuses construction for any network other than kaspa:testnet-10 or kaspa:mainnet", () => {
    expect(() => new KasGateClient(PAYER_KEY, { network: "kaspa:testnet-11" })).toThrow(NetworkMismatchError);
    expect(() => new KasGateClient(PAYER_KEY, { network: "mainnet" })).toThrow(NetworkMismatchError);
    const mainnet = new KasGateClient(PAYER_KEY, { network: "kaspa:mainnet", utxoProvider: { getUtxos: async () => [] } as never });
    expect(mainnet.address).toMatch(/^kaspa:q/);
  });

  it("refuses a 1-sompi underpayment (price below the 0.6 KAS floor) before signing", async () => {
    const amount = (PRICE - 1n).toString();
    const fetchImpl = vi.fn(async () =>
      jsonResponse(
        402,
        { error: "payment_required" },
        { "PAYMENT-REQUIRED": requiredHeader({ amount, platformFee: { feeTo: treasury.address, feeAmount: FEE_SOMPI.toString() } }) },
      ),
    ) as unknown as typeof fetch;
    await expect(client(fetchImpl).get(URL)).rejects.toBeInstanceOf(FeeSplitMismatchError);
    expect(
      vi.mocked(fetchImpl).mock.calls.every(([, init]) => new Headers(init?.headers).get("PAYMENT-SIGNATURE") === null),
    ).toBe(true);
  });

  it("refuses fee stripping (treasury output 1 sompi short) before signing", async () => {
    const fetchImpl = vi.fn(async () =>
      jsonResponse(
        402,
        { error: "payment_required" },
        {
          "PAYMENT-REQUIRED": requiredHeader({
            platformFee: { feeTo: treasury.address, feeAmount: (FEE_SOMPI - 1n).toString() },
          }),
        },
      ),
    ) as unknown as typeof fetch;
    await expect(client(fetchImpl).get(URL)).rejects.toBeInstanceOf(FeeSplitMismatchError);
    expect(
      vi.mocked(fetchImpl).mock.calls.every(([, init]) => new Headers(init?.headers).get("PAYMENT-SIGNATURE") === null),
    ).toBe(true);
  });

  it("enforces the per-call max_spend circuit breaker before signing", async () => {
    const fetchImpl = vi.fn(async () =>
      jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() }),
    ) as unknown as typeof fetch;
    await expect(client(fetchImpl).get(URL, { maxSpendKas: "0.5" })).rejects.toBeInstanceOf(PriceCapExceededError);
    expect(
      vi.mocked(fetchImpl).mock.calls.every(([, init]) => new Headers(init?.headers).get("PAYMENT-SIGNATURE") === null),
    ).toBe(true);
  });

  it("a per-call cap can only tighten the constructor cap, never raise it", async () => {
    const fetchImpl = vi.fn(async () =>
      jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() }),
    ) as unknown as typeof fetch;
    const tight = client(fetchImpl, { maxPriceSompi: 50_000_000n });
    await expect(tight.get(URL, { maxSpendKas: "20" })).rejects.toBeInstanceOf(PriceCapExceededError);
  });

  it("rejects a non-positive per-call cap as a configuration error", async () => {
    const fetchImpl = vi.fn(async () =>
      jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() }),
    ) as unknown as typeof fetch;
    await expect(client(fetchImpl).get(URL, { maxSpendKas: "0" })).rejects.toBeInstanceOf(ConfigurationError);
  });

  it("enforces the session budget cap before signing a second payment", async () => {
    const { fetchImpl } = paidThen(() => jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader("pending") }));
    // Use a stub builder with a stable tx id matching the receipt we will set dynamically.
    let lastTx = TX_ID;
    const builder = fakePaymentBuilder;
    const c = new KasGateClient(PAYER_KEY, {
      useFreeTrials: false,
      unavailableRetryDelayMs: 0,
      sessionBudgetSompi: PRICE,
      fetch: vi.fn(async (input, init) => {
        const headers = new Headers(init?.headers);
        const signature = headers.get("PAYMENT-SIGNATURE");
        if (signature === null) {
          return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() });
        }
        const payload = JSON.parse(Buffer.from(signature, "base64").toString("utf8")) as { txId: string };
        lastTx = payload.txId;
        return jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader(lastTx) });
      }) as unknown as typeof fetch,
      utxoProvider: async () => [utxo(10n * 100_000_000n)],
      paymentBuilder: builder,
    });
    const first = await c.get(URL);
    expect(first.status).toBe(200);
    expect(c.budgetSnapshot()?.spentSompi).toBe(PRICE);
    await expect(c.get(URL)).rejects.toBeInstanceOf(PriceCapExceededError);
    expect(c.budgetSnapshot()?.spentSompi).toBe(PRICE);
    expect(c.budgetSnapshot()?.reservedSompi).toBe(0n);
  });
});

describe("paid retry and receipts", () => {
  it("sends PAYMENT-SIGNATURE and reads PAYMENT-RESPONSE", async () => {
    const c = new KasGateClient(PAYER_KEY, {
      useFreeTrials: false,
      unavailableRetryDelayMs: 0,
      fetch: vi.fn(async (_input, init) => {
        const signature = new Headers(init?.headers).get("PAYMENT-SIGNATURE");
        if (signature === null) {
          return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": envelopeHeader() });
        }
        const payload = JSON.parse(Buffer.from(signature, "base64").toString("utf8")) as {
          txId: string;
          rawTx: string;
          nonce: string;
          payerAddress: string;
          payerProof: string;
        };
        expect(payload.nonce).toBe(NONCE);
        expect(payload.payerAddress).toBe(payer.address);
        expect(payload.payerProof).toMatch(/^[0-9a-f]{128}$/);
        const tx = JSON.parse(payload.rawTx) as { outputs: Array<{ value: string }> };
        expect(tx.outputs[0]?.value).toBe(MERCHANT_SOMPI.toString());
        expect(tx.outputs[1]?.value).toBe(FEE_SOMPI.toString());
        expect(computeFeeSplit(PRICE)).toEqual([MERCHANT_SOMPI, FEE_SOMPI]);
        return jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader(payload.txId) });
      }) as unknown as typeof fetch,
      utxoProvider: async () => [utxo(10n * 100_000_000n)],
      paymentBuilder: fakePaymentBuilder,
    });
    const response = await c.get(URL, { maxSpendKas: "1" });
    expect(response.status).toBe(200);
    const receipt = receiptOf(response);
    expect(receipt?.amountSompi).toBe(PRICE);
    expect(receipt?.merchantSompi).toBe(MERCHANT_SOMPI);
    expect(receipt?.feeSompi).toBe(FEE_SOMPI);
    expect(receipt?.usdValueAtSettlement).toBe("1.23456789");
  });

  it("falls back to the 402 body when PAYMENT-REQUIRED is absent", async () => {
    const body = challenge();
    const c = new KasGateClient(PAYER_KEY, {
      useFreeTrials: false,
      unavailableRetryDelayMs: 0,
      fetch: vi.fn(async (_input, init) => {
        const signature = new Headers(init?.headers).get("PAYMENT-SIGNATURE");
        if (signature === null) {
          return jsonResponse(402, { error: "payment_required", ...body, accepts: [body] });
        }
        const payload = JSON.parse(Buffer.from(signature, "base64").toString("utf8")) as { txId: string };
        return jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader(payload.txId) });
      }) as unknown as typeof fetch,
      utxoProvider: async () => [utxo(10n * 100_000_000n)],
      paymentBuilder: fakePaymentBuilder,
    });
    expect((await c.get(URL)).status).toBe(200);
  });

  it("raises PaymentReplayedError on a 409 txId replay and does not pay twice", async () => {
    let payments = 0;
    const c = new KasGateClient(PAYER_KEY, {
      useFreeTrials: false,
      unavailableRetryDelayMs: 0,
      fetch: vi.fn(async (_input, init) => {
        const signature = new Headers(init?.headers).get("PAYMENT-SIGNATURE");
        if (signature === null) {
          return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() });
        }
        payments += 1;
        return jsonResponse(409, { error: "payment_replayed", message: "tx already presented" });
      }) as unknown as typeof fetch,
      utxoProvider: async () => [utxo(10n * 100_000_000n)],
      paymentBuilder: fakePaymentBuilder,
    });
    await expect(c.get(URL)).rejects.toBeInstanceOf(PaymentReplayedError);
    expect(payments).toBe(1);
  });

  it("rejects a PAYMENT-RESPONSE for another txId", async () => {
    const c = new KasGateClient(PAYER_KEY, {
      useFreeTrials: false,
      unavailableRetryDelayMs: 0,
      fetch: vi.fn(async (_input, init) => {
        const signature = new Headers(init?.headers).get("PAYMENT-SIGNATURE");
        if (signature === null) {
          return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() });
        }
        return jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader("ff".repeat(32)) });
      }) as unknown as typeof fetch,
      utxoProvider: async () => [utxo(10n * 100_000_000n)],
      paymentBuilder: fakePaymentBuilder,
    });
    await expect(c.get(URL)).rejects.toBeInstanceOf(PaymentReceiptError);
  });

  it("does not leak the private key from the client representation", () => {
    const c = new KasGateClient(PAYER_KEY, { useFreeTrials: false });
    expect(c.toString()).toContain(payer.address);
    expect(c.toString()).not.toMatch(new RegExp(PAYER_KEY, "i"));
    expect(JSON.stringify(c)).not.toMatch(new RegExp(PAYER_KEY, "i"));
  });
});

describe("unused helpers stay type-checked", () => {
  it("round-trips a signature header", () => {
    const header = paymentSignatureToHeader({
      txId: TX_ID,
      rawTx: "{}",
      payerAddress: payer.address,
      nonce: NONCE,
      payerProof: "ab".repeat(64),
    });
    expect(header).toMatch(/^[A-Za-z0-9+/]+=*$/);
    expect(encodeHeader({ a: 1 })).toBeTruthy();
  });
});

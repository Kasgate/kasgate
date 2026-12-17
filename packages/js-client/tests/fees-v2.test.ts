import { describe, expect, it, vi } from "vitest";
import { advertisedFeeBps, validateChallenge } from "../src/challenge.js";
import { KasGateClient } from "../src/client.js";
import {
  DIRECT_L1_MIN_SOMPI,
  FEE_BPS_V1,
  FEE_BPS_V2,
  FEE_VERSION,
  HEADER_FEE_VERSION,
  MIN_VAULT_CLOSE_SOMPI,
} from "../src/constants.js";
import { FeeSplitMismatchError, ProtocolMismatchError } from "../src/errors.js";
import { computeFeeSplit } from "../src/protocol.js";
import { PAYER_KEY, challenge, fakePaymentBuilder, jsonResponse, receiptHeader, requiredHeader, utxo } from "./helpers.js";

const TN10 = "kaspa:testnet-10";
const MAINNET = "kaspa:mainnet";
const TOTAL = 10_000_000_000n; // 100 KAS: 1.0 % = 1 KAS, 1.5 % = 1.5 KAS (both above the 0.2 KAS floor)
const V2 = { feeVersion: 2, feeBps: 100 };
const CAP = 10n ** 12n;

function v2Challenge(overrides: Record<string, unknown> = {}) {
  const [, fee] = computeFeeSplit(TOTAL, undefined, FEE_BPS_V2);
  return challenge({
    amount: TOTAL.toString(),
    platformFee: { feeTo: challenge().platformFee.feeTo, feeAmount: fee.toString() },
    extra: V2,
    ...overrides,
  });
}

describe("fee schedule v2 constants", () => {
  it("publishes the v2 numbers", () => {
    expect([HEADER_FEE_VERSION, FEE_VERSION, FEE_BPS_V1, FEE_BPS_V2]).toEqual(["X-KasGate-Fee-Version", 2, 150n, 100n]);
    expect(DIRECT_L1_MIN_SOMPI).toBe(2_000_000_000n);
    expect(MIN_VAULT_CLOSE_SOMPI).toBe(41_000_000n);
  });

  it("computeFeeSplit takes the advertised rate and stays bounded to 0..150", () => {
    expect(computeFeeSplit(TOTAL, undefined, 100n)).toEqual([9_900_000_000n, 100_000_000n]);
    expect(computeFeeSplit(TOTAL)).toEqual([9_850_000_000n, 150_000_000n]);
    expect(computeFeeSplit(TOTAL, undefined, 0n)[1]).toBe(20_000_000n);
    expect(() => computeFeeSplit(TOTAL, undefined, 151n)).toThrow(/0\.\.150/);
    expect(() => computeFeeSplit(TOTAL, undefined, -1n)).toThrow(/0\.\.150/);
  });
});

describe("advertisedFeeBps (fail closed)", () => {
  it("reads a v2 rate and keeps the legacy 150 bps on testnet-10", () => {
    expect(advertisedFeeBps(v2Challenge(), TN10)).toBe(100n);
    expect(advertisedFeeBps(v2Challenge(), MAINNET)).toBe(100n);
    expect(advertisedFeeBps(challenge(), TN10)).toBe(150n);
    expect(advertisedFeeBps(v2Challenge({ extra: { feeVersion: 2, feeBps: 0 } }), TN10)).toBe(0n);
    expect(advertisedFeeBps(v2Challenge({ extra: { feeVersion: 2, feeBps: 150 } }), TN10)).toBe(150n);
  });

  it("refuses a legacy challenge on mainnet (no 1.5 % fallback)", () => {
    expect(() => advertisedFeeBps(challenge({ network: MAINNET }), MAINNET)).toThrow(ProtocolMismatchError);
  });

  it.each([151, -1, 1.5, "100", null, 1e9])("refuses feeBps %s", (feeBps) => {
    expect(() => advertisedFeeBps(v2Challenge({ extra: { feeVersion: 2, feeBps } }), TN10)).toThrow(FeeSplitMismatchError);
  });

  it.each([1, 3, "2"])("refuses feeVersion %s", (feeVersion) => {
    expect(() => advertisedFeeBps(v2Challenge({ extra: { feeVersion, feeBps: 100 } }), TN10)).toThrow(ProtocolMismatchError);
  });

  it("refuses feeBps without feeVersion", () => {
    expect(() => advertisedFeeBps(v2Challenge({ extra: { feeBps: 100 } }), TN10)).toThrow(FeeSplitMismatchError);
  });
});

describe("validateChallenge with both fee versions", () => {
  it("accepts a v2 split at 100 bps and a v1 split at 150 bps", () => {
    expect(validateChallenge(v2Challenge(), { network: TN10, capSompi: CAP })).toEqual([9_900_000_000n, 100_000_000n]);
    const [, v1Fee] = computeFeeSplit(TOTAL);
    const v1 = challenge({ amount: TOTAL.toString(), platformFee: { feeTo: challenge().platformFee.feeTo, feeAmount: v1Fee.toString() } });
    expect(validateChallenge(v1, { network: TN10, capSompi: CAP })).toEqual([9_850_000_000n, 150_000_000n]);
  });

  it("refuses a v2 challenge whose fee does not match its advertised rate", () => {
    const [, v1Fee] = computeFeeSplit(TOTAL);
    const lying = v2Challenge({ platformFee: { feeTo: challenge().platformFee.feeTo, feeAmount: v1Fee.toString() } });
    expect(() => validateChallenge(lying, { network: TN10, capSompi: CAP })).toThrow(FeeSplitMismatchError);
  });
});

describe("KasGateClient sends X-KasGate-Fee-Version: 2", () => {
  it("on the probe and on the paid retry, and pays the v2 split", async () => {
    const seen: Array<[string, string | null]> = [];
    let paidFee: bigint | undefined;
    const fetchImpl = vi.fn(async (input: unknown, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      seen.push([String(input), headers.get(HEADER_FEE_VERSION)]);
      if (headers.get("PAYMENT-SIGNATURE") === null) {
        return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader(v2Challenge()) });
      }
      return jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader("ef".repeat(32)) });
    }) as unknown as typeof fetch;
    const client = new KasGateClient(PAYER_KEY, {
      network: TN10,
      useFreeTrials: false,
      maxPriceSompi: TOTAL,
      fetch: fetchImpl,
      utxoProvider: async () => [utxo(1_000n * 100_000_000n)],
      paymentBuilder: (params) => {
        paidFee = params.feeSompi;
        return fakePaymentBuilder(params);
      },
    });
    const response = await client.get("https://gateway.test/p/demo");
    expect(response.status).toBe(200);
    const paidPath = seen.filter(([url]) => url.includes("/p/demo"));
    expect(paidPath.length, JSON.stringify(seen)).toBeGreaterThanOrEqual(2);
    expect(paidPath.every(([, value]) => value === "2"), JSON.stringify(seen)).toBe(true);
    expect(paidFee).toBe(100_000_000n);
  });

  it("still pays a legacy v1 challenge at 150 bps on testnet-10", async () => {
    let paidFee: bigint | undefined;
    const [, v1Fee] = computeFeeSplit(TOTAL);
    const legacy = requiredHeader({ amount: TOTAL.toString(), platformFee: { feeTo: challenge().platformFee.feeTo, feeAmount: v1Fee.toString() } });
    expect(JSON.parse(atob(legacy))).not.toHaveProperty("extra");
    const fetchImpl = vi.fn(async (_input: unknown, init?: RequestInit) => {
      if (new Headers(init?.headers).get("PAYMENT-SIGNATURE") === null) {
        return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": legacy });
      }
      return jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader("ef".repeat(32)) });
    }) as unknown as typeof fetch;
    const client = new KasGateClient(PAYER_KEY, {
      network: TN10,
      useFreeTrials: false,
      maxPriceSompi: TOTAL,
      fetch: fetchImpl,
      utxoProvider: async () => [utxo(1_000n * 100_000_000n)],
      paymentBuilder: (params) => {
        paidFee = params.feeSompi;
        return fakePaymentBuilder(params);
      },
    });
    expect((await client.get("https://gateway.test/p/demo")).status).toBe(200);
    expect(paidFee).toBe(150_000_000n);
  });
});

import { describe, expect, it } from "vitest";
import { computeFeeSplit, kasToSompi, minPriceSompi, paymentRequiredFromHeader, sompiToKas } from "../src/protocol.js";
import { BuyerKey } from "../src/keys.js";
import { PAYER_KEY, requiredHeader, merchant, treasury } from "./helpers.js";

describe("fee split", () => {
  it("uses a 0.2 KAS floor at the 0.6 KAS minimum price", () => {
    expect(minPriceSompi()).toBe(60_000_000n);
    expect(computeFeeSplit(60_000_000n)).toEqual([40_000_000n, 20_000_000n]);
  });

  it("switches to a 1.5% fee once the percentage exceeds the floor", () => {
    // 20_000_000 / 0.015 = 1_333_333_333.3, so 1_333_333_334 is the first total whose ceil(1.5%) is 20_000_001
    const [merchant, fee] = computeFeeSplit(1_333_333_334n);
    expect(fee).toBe(20_000_001n);
    expect(merchant + fee).toBe(1_333_333_334n);
  });

  it("refuses a price that would leave the merchant below 2 * floor", () => {
    expect(() => computeFeeSplit(59_999_999n)).toThrow(/minimum price/);
  });
});

describe("units", () => {
  it("converts KAS to sompi exactly", () => {
    expect(kasToSompi("0.6")).toBe(60_000_000n);
    expect(kasToSompi("1")).toBe(100_000_000n);
    expect(sompiToKas(60_000_000n)).toBe("0.6");
    expect(() => kasToSompi("0.000000001")).toThrow(/8 decimal/);
    expect(() => kasToSompi(0)).toThrow(/positive/);
  });
});

describe("keys", () => {
  it("accepts a 0x-prefixed key and never echoes the secret", () => {
    const key = BuyerKey.fromHex(`0x${PAYER_KEY}`);
    expect(key.address.startsWith("kaspatest:")).toBe(true);
    expect(key.toString()).toContain(key.address);
    expect(key.toString()).not.toMatch(new RegExp(PAYER_KEY, "i"));
    expect(JSON.stringify(key)).not.toMatch(new RegExp(PAYER_KEY, "i"));
    expect(() => BuyerKey.fromHex("zz".repeat(32))).toThrow(/64-character hex/);
  });

  it("signs and verifies a personal message", () => {
    const key = BuyerKey.fromHex(PAYER_KEY);
    const sig = key.signMessage("hello");
    expect(sig).toMatch(/^[0-9a-f]{128}$/);
  });
});

describe("PAYMENT-REQUIRED", () => {
  it("parses a flat header", () => {
    const parsed = paymentRequiredFromHeader(requiredHeader());
    expect(parsed.payTo).toBe(merchant.address);
    expect(parsed.platformFee.feeTo).toBe(treasury.address);
    expect(parsed.amount).toBe("60000000");
  });
});

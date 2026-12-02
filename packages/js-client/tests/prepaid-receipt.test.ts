import { describe, expect, it } from "vitest";
import { prepaidReceiptFromHeader, type PrepaidReceipt } from "../src/prepaid.js";
import { encodeHeader } from "../src/protocol.js";

const BASE = {
  debitId: "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
  nonce: "ab".repeat(16),
  amountSompi: "1000",
  balanceSompi: "0",
  status: "debited" as const,
};

function header(overrides: Record<string, unknown> = {}): string {
  return encodeHeader({ ...BASE, ...overrides });
}

function parse(overrides: Record<string, unknown> = {}): PrepaidReceipt {
  return prepaidReceiptFromHeader(header(overrides));
}

describe("prepaid receipt metered fields", () => {
  it("parses chargedSompi, units and unit when present", () => {
    const receipt = parse({ chargedSompi: "300", units: 3, unit: "response_kb" });
    expect(receipt.chargedSompi).toBe("300");
    expect(receipt.units).toBe(3);
    expect(receipt.unit).toBe("response_kb");
    expect(receipt.amountSompi).toBe("1000");
    expect(receipt.status).toBe("debited");
  });

  it("treats omitted chargedSompi, units and unit as null", () => {
    const receipt = prepaidReceiptFromHeader(header());
    expect(receipt.chargedSompi).toBeNull();
    expect(receipt.units).toBeNull();
    expect(receipt.unit).toBeNull();
  });

  it("treats explicit null chargedSompi, units and unit as null", () => {
    const receipt = parse({ chargedSompi: null, units: null, unit: null });
    expect(receipt.chargedSompi).toBeNull();
    expect(receipt.units).toBeNull();
    expect(receipt.unit).toBeNull();
  });

  it("rejects invalid chargedSompi, units and unit", () => {
    expect(() => parse({ chargedSompi: "0" })).toThrow(/chargedSompi/);
    expect(() => parse({ chargedSompi: "01" })).toThrow(/chargedSompi/);
    expect(() => parse({ chargedSompi: "not-sompi" })).toThrow(/chargedSompi/);
    expect(() => parse({ units: 1.5 })).toThrow(/units/);
    expect(() => parse({ units: "nope" })).toThrow(/units/);
    expect(() => parse({ unit: 1 })).toThrow(/unit/);
  });
});

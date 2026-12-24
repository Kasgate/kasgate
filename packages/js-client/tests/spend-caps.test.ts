import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ConfigurationError,
  HEADER_AGENT_BUDGET_KEY,
  KasGateClient,
  LocalSpendCapError,
  UtcDailySpendLedger,
  parseKasCapToSompi,
  validateAgentBudgetKey,
} from "../src/index.js";
import { computeFeeSplit } from "../src/protocol.js";
import {
  PAYER_KEY,
  fakePaymentBuilder,
  jsonResponse,
  merchant,
  receiptHeader,
  requiredHeader,
  treasury,
  utxo,
} from "./helpers.js";

const tmpDirs: string[] = [];
const savedEnv = {
  KASGATE_MAX_PER_CALL_KAS: process.env.KASGATE_MAX_PER_CALL_KAS,
  KASGATE_DAILY_LIMIT_KAS: process.env.KASGATE_DAILY_LIMIT_KAS,
  KASGATE_AGENT_BUDGET_KEY: process.env.KASGATE_AGENT_BUDGET_KEY,
};

function makeTmpDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-js-caps-"));
  tmpDirs.push(dir);
  return dir;
}

afterEach(() => {
  for (const [k, v] of Object.entries(savedEnv)) {
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
  while (tmpDirs.length > 0) {
    const dir = tmpDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

function make402Fetch(amountSompi: bigint, seenAgentKeys?: Array<{ url: string; key: string | null }>) {
  const [, fee] = computeFeeSplit(amountSompi);
  return vi.fn(async (url: string, init?: RequestInit) => {
    const headers = new Headers(init?.headers);
    if (seenAgentKeys) {
      seenAgentKeys.push({ url, key: headers.get(HEADER_AGENT_BUDGET_KEY) });
    }
    if (headers.has("PAYMENT-SIGNATURE")) {
      return jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader("ef".repeat(32)) });
    }
    if (url.includes("/v1/directory")) {
      return jsonResponse(200, { endpoints: [] });
    }
    return jsonResponse(
      402,
      { error: "payment_required" },
      {
        "PAYMENT-REQUIRED": requiredHeader({
          amount: amountSompi.toString(),
          platformFee: { feeTo: treasury.address, feeAmount: fee.toString() },
        }),
      },
    );
  });
}

describe("JS Buyer SDK local spend caps", () => {
  it("enforces maxPerCallKas at exact boundary and blocks +1 sompi before signing", async () => {
    const builderSpy = vi.fn(fakePaymentBuilder);
    const client = new KasGateClient(PAYER_KEY, {
      maxPerCallKas: "0.6",
      minOutputSompi: 20_000_000n,
      utxoProvider: async () => [utxo(500_000_000n)],
      paymentBuilder: builderSpy,
      fetch: make402Fetch(60_000_000n), // exactly 0.6 KAS
    });

    const ok = await client.get("https://gateway.test/p/demo");
    expect(ok.status).toBe(200);
    expect(builderSpy).toHaveBeenCalledTimes(1);

    // 0.6 KAS + 1 sompi -> MUST fail closed BEFORE signing
    const builderSpy2 = vi.fn(fakePaymentBuilder);
    const clientOver = new KasGateClient(PAYER_KEY, {
      maxPerCallKas: "0.6",
      minOutputSompi: 20_000_000n,
      utxoProvider: async () => [utxo(500_000_000n)],
      paymentBuilder: builderSpy2,
      fetch: make402Fetch(60_000_001n),
    });

    await expect(clientOver.get("https://gateway.test/p/demo")).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof LocalSpendCapError &&
        err.code === "max_per_call" &&
        err.message.includes("0.60000001 KAS") &&
        err.message.includes("0.6 KAS"),
    );
    expect(builderSpy2).not.toHaveBeenCalled();
  });

  it("enforces maxPerCallKas and dailyLimitKas on payAtomicTwoOutput before UTXO fetch", async () => {
    const dir = makeTmpDir();
    const ledgerPath = path.join(dir, ".kasgate", "spend-ledger.json");
    const utxoSpy = vi.fn(async () => [utxo(500_000_000n)]);
    const client = new KasGateClient(PAYER_KEY, {
      maxPerCallKas: "1",
      dailyLimitKas: "2",
      spendLedgerPath: ledgerPath,
      minOutputSompi: 20_000_000n,
      utxoProvider: utxoSpy,
      fetch: make402Fetch(60_000_000n),
    });

    await expect(
      client.payAtomicTwoOutput({
        depositAddress: merchant.address,
        swapInputSompi: 90_000_000n,
        treasuryAddress: treasury.address,
        protocolFeeSompi: 20_000_000n, // total = 1.1 KAS > 1 KAS
        submit: async () => "txid",
      }),
    ).rejects.toThrow(LocalSpendCapError);
    expect(utxoSpy).not.toHaveBeenCalled();
  });

  it("tracks cumulative UTC daily spend, enforces 0700/0600 permissions, and rolls over at UTC midnight", async () => {
    const dir = makeTmpDir();
    const kasgateDir = path.join(dir, ".kasgate");
    const ledgerPath = path.join(kasgateDir, "spend-ledger.json");
    let now = new Date("2026-12-25T23:58:00.000Z");

    const builderSpy = vi.fn(fakePaymentBuilder);
    const client = new KasGateClient(PAYER_KEY, {
      maxPerCallKas: "1",
      dailyLimitKas: "1.5",
      spendLedgerPath: ledgerPath,
      now: () => now,
      minOutputSompi: 20_000_000n,
      utxoProvider: async () => [utxo(500_000_000n)],
      paymentBuilder: builderSpy,
      fetch: make402Fetch(100_000_000n), // 1 KAS
    });

    // Call 1: 1 KAS -> succeeds
    const r1 = await client.get("https://gateway.test/p/demo");
    expect(r1.status).toBe(200);
    expect(builderSpy).toHaveBeenCalledTimes(1);

    if (process.platform !== "win32") {
      expect(fs.statSync(kasgateDir).mode & 0o777).toBe(0o700);
      expect(fs.statSync(ledgerPath).mode & 0o777).toBe(0o600);
    }

    // Call 2 (same UTC day 23:59Z): 1 + 1 = 2 > 1.5 -> blocked before signing
    now = new Date("2026-12-25T23:59:00.000Z");
    await expect(client.get("https://gateway.test/p/demo")).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof LocalSpendCapError &&
        err.code === "daily_limit" &&
        err.spentTodaySompi === 100_000_000n,
    );
    expect(builderSpy).toHaveBeenCalledTimes(1);

    // Roll over UTC midnight -> 2026-12-26T00:01:00Z -> succeeds!
    now = new Date("2026-12-26T00:01:00.000Z");
    const r3 = await client.get("https://gateway.test/p/demo");
    expect(r3.status).toBe(200);
    expect(builderSpy).toHaveBeenCalledTimes(2);
  });

  it("fails closed on corrupted spend-ledger.json and invalid env/option caps", async () => {
    const dir = makeTmpDir();
    const ledgerPath = path.join(dir, "spend-ledger.json");
    fs.writeFileSync(ledgerPath, "{corrupt", { mode: 0o600 });
    const ledger = new UtcDailySpendLedger(ledgerPath);
    expect(() => ledger.spentTodaySompi()).toThrow(ConfigurationError);

    const badValues: unknown[] = [
      "",
      "   ",
      "NaN",
      "Infinity",
      "-Infinity",
      "-1",
      "0",
      "0.0",
      "abc",
      "1e-5",
      "0.000000001",
      Number.NaN,
      Number.POSITIVE_INFINITY,
      -0.5,
      0,
      1e-9,
      true,
      false,
    ];
    for (const bad of badValues) {
      expect(() => parseKasCapToSompi(bad, "KASGATE_MAX_PER_CALL_KAS")).toThrow(ConfigurationError);
    }

    process.env.KASGATE_MAX_PER_CALL_KAS = "NaN";
    expect(() => new KasGateClient(PAYER_KEY)).toThrow(ConfigurationError);
    delete process.env.KASGATE_MAX_PER_CALL_KAS;

    process.env.KASGATE_DAILY_LIMIT_KAS = "-5";
    expect(() => new KasGateClient(PAYER_KEY)).toThrow(ConfigurationError);
  });
});

describe("JS Buyer SDK scoped agent budget key forwarding", () => {
  it("forwards X-KasGate-Agent-Key on /p/{slug} calls and omits it on non-/p/ calls", async () => {
    const seen: Array<{ url: string; key: string | null }> = [];
    const budgetKey = "kgb_js_sdk_scoped_key_42";
    const client = new KasGateClient(PAYER_KEY, {
      agentBudgetKey: budgetKey,
      minOutputSompi: 20_000_000n,
      utxoProvider: async () => [utxo(500_000_000n)],
      paymentBuilder: fakePaymentBuilder,
      fetch: make402Fetch(60_000_000n, seen),
    });

    await client.get("https://gateway.test/v1/directory");
    await client.get("https://gateway.test/p/demo");

    expect(seen.find((e) => e.url.includes("/v1/directory"))?.key).toBeNull();
    const paidCalls = seen.filter((e) => e.url.includes("/p/demo"));
    expect(paidCalls.length).toBeGreaterThanOrEqual(2);
    for (const call of paidCalls) {
      expect(call.key).toBe(budgetKey);
    }
  });

  it("reads KASGATE_AGENT_BUDGET_KEY from env and rejects invalid/CRLF keys without echoing", () => {
    const secretBad = "kgb_secret_js_token\r\nX-Evil: 1";
    expect(() => validateAgentBudgetKey(secretBad)).toThrow(ConfigurationError);
    try {
      validateAgentBudgetKey(secretBad);
    } catch (err) {
      expect(String(err)).not.toContain("secret_js_token");
    }

    process.env.KASGATE_AGENT_BUDGET_KEY = "invalid_prefix";
    expect(() => new KasGateClient(PAYER_KEY)).toThrow(ConfigurationError);
  });
});

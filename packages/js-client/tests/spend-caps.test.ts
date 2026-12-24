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
      gatewayUrl: "https://gateway.test",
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

describe("Round 2: agent budget key origin and redirect binding", () => {
  it("does not attach X-KasGate-Agent-Key to /p/ on a non-gateway origin, and never without a configured gateway", async () => {
    const budgetKey = "kgb_js_origin_binding_key";
    const seen: Array<{ url: string; key: string | null }> = [];
    const bound = new KasGateClient(PAYER_KEY, {
      agentBudgetKey: budgetKey,
      gatewayUrl: "https://gateway.test",
      minOutputSompi: 20_000_000n,
      utxoProvider: async () => [utxo(500_000_000n)],
      paymentBuilder: fakePaymentBuilder,
      fetch: make402Fetch(60_000_000n, seen),
    });
    await bound.get("https://evil.test/p/demo");
    await bound.get("https://gateway.test.evil.test/p/demo");
    await bound.get("http://gateway.test/p/demo");
    expect(seen.length).toBeGreaterThanOrEqual(3);
    for (const call of seen) expect(call.key).toBeNull();

    const unboundSeen: Array<{ url: string; key: string | null }> = [];
    const unbound = new KasGateClient(PAYER_KEY, {
      agentBudgetKey: budgetKey,
      minOutputSompi: 20_000_000n,
      utxoProvider: async () => [utxo(500_000_000n)],
      paymentBuilder: fakePaymentBuilder,
      fetch: make402Fetch(60_000_000n, unboundSeen),
    });
    await unbound.get("https://gateway.test/p/demo");
    expect(unboundSeen.length).toBeGreaterThanOrEqual(1);
    for (const call of unboundSeen) expect(call.key).toBeNull();
  });

  it("does not follow 302/307 redirects while carrying X-KasGate-Agent-Key", async () => {
    for (const status of [302, 307]) {
      const calls: Array<{ url: string; key: string | null; redirect: string | undefined }> = [];
      const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
        const headers = new Headers(init?.headers);
        calls.push({ url, key: headers.get(HEADER_AGENT_BUDGET_KEY), redirect: init?.redirect });
        if (url.startsWith("https://evil.test")) throw new Error("followed redirect off origin");
        return new Response("", { status, headers: { location: "https://evil.test/p/demo" } });
      });
      const client = new KasGateClient(PAYER_KEY, {
        agentBudgetKey: "kgb_js_redirect_key",
        gatewayUrl: "https://gateway.test",
        minOutputSompi: 20_000_000n,
        utxoProvider: async () => [utxo(500_000_000n)],
        paymentBuilder: fakePaymentBuilder,
        fetch: fetchMock as unknown as typeof fetch,
      });
      const res = await client.get("https://gateway.test/p/demo");
      expect(res.status).toBe(status);
      expect(calls).toHaveLength(1);
      expect(calls[0]!.key).toBe("kgb_js_redirect_key");
      expect(calls[0]!.redirect).toBe("manual");
    }
  });
});

describe("Round 2: ledger reservations, locking, and filesystem hardening", () => {
  it("reserves before signing, keeps the reservation when a signed payment is in flight, and releases on local build failure", async () => {
    const dir = makeTmpDir();
    const ledgerPath = path.join(dir, ".kasgate", "spend-ledger.json");
    const failingBuilder = vi.fn(async () => {
      throw new Error("local build failure");
    });
    const client = new KasGateClient(PAYER_KEY, {
      dailyLimitKas: "1.5",
      spendLedgerPath: ledgerPath,
      minOutputSompi: 20_000_000n,
      utxoProvider: async () => [utxo(500_000_000n)],
      paymentBuilder: failingBuilder as unknown as typeof fakePaymentBuilder,
      fetch: make402Fetch(100_000_000n),
    });
    await expect(client.get("https://gateway.test/p/demo")).rejects.toThrow();
    expect(new UtcDailySpendLedger(ledgerPath).spentTodaySompi()).toBe(0n);

    const inFlightFetch = vi.fn(async (url: string, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      if (headers.has("PAYMENT-SIGNATURE")) throw new TypeError("fetch failed after send");
      return make402Fetch(100_000_000n)(url, init);
    });
    const client2 = new KasGateClient(PAYER_KEY, {
      dailyLimitKas: "1.5",
      spendLedgerPath: ledgerPath,
      minOutputSompi: 20_000_000n,
      utxoProvider: async () => [utxo(500_000_000n)],
      paymentBuilder: fakePaymentBuilder,
      fetch: inFlightFetch as unknown as typeof fetch,
    });
    await expect(client2.get("https://gateway.test/p/demo")).rejects.toThrow();
    expect(new UtcDailySpendLedger(ledgerPath).spentTodaySompi()).toBe(100_000_000n);

    const client3 = new KasGateClient(PAYER_KEY, {
      dailyLimitKas: "1.5",
      spendLedgerPath: ledgerPath,
      minOutputSompi: 20_000_000n,
      utxoProvider: async () => [utxo(500_000_000n)],
      paymentBuilder: fakePaymentBuilder,
      fetch: make402Fetch(100_000_000n),
    });
    await expect(client3.get("https://gateway.test/p/demo")).rejects.toSatisfy(
      (err: unknown) => err instanceof LocalSpendCapError && err.code === "daily_limit",
    );
  });

  it("concurrent processes cannot exceed KASGATE_DAILY_LIMIT_KAS and lose no writes", async () => {
    const dir = makeTmpDir();
    const ledgerPath = path.join(dir, ".kasgate", "spend-ledger.json");
    const worker = path.join(dir, "worker.mjs");
    const moduleUrl = new URL("../src/spend-caps.ts", import.meta.url).href;
    fs.writeFileSync(
      worker,
      [
        "const [moduleUrl, ledgerPath, attempts] = process.argv.slice(2);",
        "const { UtcDailySpendLedger } = await import(moduleUrl);",
        "const ledger = new UtcDailySpendLedger(ledgerPath);",
        "let ok = 0;",
        "for (let i = 0; i < Number(attempts); i += 1) {",
        "  try { ledger.reserveSpend({ amountSompi: 100000000n, dailyLimitSompi: 500000000n, slug: 'w', rail: 'x402' }); ok += 1; } catch {}",
        "}",
        "process.stdout.write(String(ok));",
      ].join("\n"),
    );
    const { spawn } = await import("node:child_process");
    const run = () =>
      new Promise<number>((resolve, reject) => {
        const child = spawn(
          process.execPath,
          [path.join(process.cwd(), "node_modules", "vite-node", "vite-node.mjs"), worker, moduleUrl, ledgerPath, "4"],
          { stdio: ["ignore", "pipe", "pipe"] },
        );
        let out = "";
        let err = "";
        child.stdout.on("data", (d) => (out += String(d)));
        child.stderr.on("data", (d) => (err += String(d)));
        child.on("exit", (code) => (code === 0 ? resolve(Number(out)) : reject(new Error(err))));
      });
    const results = await Promise.all([run(), run(), run(), run()]);
    const total = results.reduce((a, b) => a + b, 0);
    expect(total).toBe(5);
    expect(new UtcDailySpendLedger(ledgerPath).spentTodaySompi()).toBe(500_000_000n);
  }, 60_000);

  it("rejects symlinked ledger directory or file and a group/world readable (0644) ledger", () => {
    if (process.platform === "win32") return;
    const dir = makeTmpDir();
    const realDir = path.join(dir, "real");
    fs.mkdirSync(realDir, { mode: 0o700 });
    const linkDir = path.join(dir, ".kasgate");
    fs.symlinkSync(realDir, linkDir);
    expect(() => new UtcDailySpendLedger(path.join(linkDir, "spend-ledger.json")).spentTodaySompi()).toThrow(
      ConfigurationError,
    );

    const dir2 = makeTmpDir();
    const kg = path.join(dir2, ".kasgate");
    fs.mkdirSync(kg, { mode: 0o700 });
    const target = path.join(dir2, "elsewhere.json");
    fs.writeFileSync(target, JSON.stringify({ version: 1, entries: [] }), { mode: 0o600 });
    const ledgerLink = path.join(kg, "spend-ledger.json");
    fs.symlinkSync(target, ledgerLink);
    expect(() => new UtcDailySpendLedger(ledgerLink).spentTodaySompi()).toThrow(ConfigurationError);

    const dir3 = makeTmpDir();
    const ledgerPath = path.join(dir3, ".kasgate", "spend-ledger.json");
    const ledger = new UtcDailySpendLedger(ledgerPath);
    ledger.recordSpend({ amountSompi: 1n, slug: "a", rail: "x402" });
    fs.chmodSync(ledgerPath, 0o644);
    expect(() => ledger.spentTodaySompi()).toThrow(ConfigurationError);
  });
});

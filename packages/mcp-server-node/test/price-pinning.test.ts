import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import { compilePolicy, createWallet, KasGateAgentClient, PolicyError, SpendLedger } from "../src/index.js";

const tmpDirs: string[] = [];

function makeTmpDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-mcp-pin-"));
  tmpDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tmpDirs.length > 0) {
    fs.rmSync(tmpDirs.pop()!, { recursive: true, force: true });
  }
});

describe("mcp-server-node expected-price pinning", () => {
  it("forwards price-pin headers and fails closed on 409 price_drift_exceeded without paying", async () => {
    const dir = makeTmpDir();
    const { key } = createWallet({ walletPath: path.join(dir, "wallet.json"), network: "testnet-10" });
    const policy = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));

    const fetchMock = vi.fn(async (_input: string | URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      expect(headers.get("X-KasGate-Expected-Price-Sompi")).toBe("100000000");
      expect(headers.get("X-KasGate-Max-Drift-Bps")).toBe("250");
      expect(headers.get("X-KasGate-Max-Price-Sompi")).toBe("110000000");
      return new Response(
        JSON.stringify({
          error: "price_drift_exceeded",
          code: "price_drift_exceeded",
          quoted_price_sompi: 200_000_000,
          expected_price_sompi: 100_000_000,
          max_allowed_price_sompi: 102_500_000,
        }),
        { status: 409, headers: { "Content-Type": "application/json" } },
      );
    });

    const client = new KasGateAgentClient({
      key,
      policy,
      ledger,
      gatewayUrl: "https://gateway.test",
      fetch: fetchMock as typeof fetch,
    });

    await expect(
      client.callPaidEndpoint({
        slug: "demo",
        expectedPriceSompi: 100_000_000n,
        maxDriftBps: 250,
        maxPriceSompi: 110_000_000,
      }),
    ).rejects.toThrow(PolicyError);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("rejects Infinity, NaN, negative, zero, and orphan drift options fail-closed", async () => {
    const dir = makeTmpDir();
    const { key } = createWallet({ walletPath: path.join(dir, "wallet.json"), network: "testnet-10" });
    const policy = compilePolicy({
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      allowlistMode: "open",
      allowedSlugs: [],
    });
    const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }));
    const client = new KasGateAgentClient({
      key,
      policy,
      ledger,
      gatewayUrl: "https://gateway.test",
      fetch: fetchMock as typeof fetch,
    });

    await expect(client.callPaidEndpoint({ slug: "demo", expectedPriceSompi: Number.POSITIVE_INFINITY })).rejects.toThrow(PolicyError);
    await expect(client.callPaidEndpoint({ slug: "demo", expectedPriceSompi: Number.NaN })).rejects.toThrow(PolicyError);
    await expect(client.callPaidEndpoint({ slug: "demo", expectedPriceSompi: 0 })).rejects.toThrow(PolicyError);
    await expect(client.callPaidEndpoint({ slug: "demo", maxDriftBps: 50 })).rejects.toThrow(PolicyError);
    await expect(client.callPaidEndpoint({ slug: "demo", maxPriceSompi: -10n })).rejects.toThrow(PolicyError);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

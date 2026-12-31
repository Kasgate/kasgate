import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  HEADER_AGENT_BUDGET_KEY,
  KasGateAgentClient,
  KaspaAgentKey,
  SpendLedger,
  StorageSecurityError,
  defaultPolicy,
  initializeServeClient,
  loadWallet,
  resolveEffectivePolicy,
} from "../src/index.js";

const tmpDirs: string[] = [];
function makeTmpDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-mcp-r2-"));
  tmpDirs.push(dir);
  return dir;
}
afterEach(() => {
  while (tmpDirs.length > 0) fs.rmSync(tmpDirs.pop()!, { recursive: true, force: true });
});

describe("Round 2: MCP agent budget key origin binding and symlink rejection", () => {
  it("attaches X-KasGate-Agent-Key only to /p/ on the configured gateway origin", async () => {
    const dir = makeTmpDir();
    const seen: Array<{ url: string; key: string | null }> = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      seen.push({ url, key: new Headers(init?.headers).get(HEADER_AGENT_BUDGET_KEY) });
      return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { "Content-Type": "application/json" } });
    });
    const client = new KasGateAgentClient({
      key: KaspaAgentKey.fromHex("44".repeat(32), "testnet-10"),
      policy: resolveEffectivePolicy(defaultPolicy(), {}),
      ledger: new SpendLedger(path.join(dir, "spend-ledger.json")),
      agentBudgetKey: "kgb_mcp_origin_key",
      gatewayUrl: "https://gw-testnet.kasgate.app",
      fetch: fetchMock,
    });
    await client.callPaidEndpoint({ slug: "echo-api" });
    // Free endpoint: the unpaid probe carries no agent budget key.
    expect(seen.at(-1)?.key).toBeNull();

    const internals = client as unknown as { safeFetch(url: string, init?: RequestInit): Promise<Response> };
    await internals.safeFetch("https://evil.test/p/echo-api");
    expect(seen.at(-1)?.key).toBeNull();
    await internals.safeFetch("https://gw-testnet.kasgate.app/p/echo-api");
    expect(seen.at(-1)?.key).toBe("kgb_mcp_origin_key");
  });

  it("refuses a symlinked ~/.kasgate directory on load and on first-run creation", () => {
    if (process.platform === "win32") return;
    const dir = makeTmpDir();
    const real = path.join(dir, "real");
    fs.mkdirSync(real, { mode: 0o700 });
    const walletReal = path.join(real, "wallet.json");
    initializeServeClient({ walletPath: walletReal, env: { KASGATE_NETWORK: "testnet-10" }, io: { stdout: () => {}, stderr: () => {} } });
    const link = path.join(dir, ".kasgate");
    fs.symlinkSync(real, link);
    const linkedWallet = path.join(link, "wallet.json");
    expect(() => loadWallet(linkedWallet)).toThrow(StorageSecurityError);
    expect(() =>
      initializeServeClient({ walletPath: linkedWallet, env: { KASGATE_NETWORK: "testnet-10" }, io: { stdout: () => {}, stderr: () => {} } }),
    ).toThrow(StorageSecurityError);

    const missingReal = path.join(dir, "missing-target");
    const dangling = path.join(dir, ".kasgate-dangling");
    fs.symlinkSync(missingReal, dangling);
    expect(() =>
      initializeServeClient({
        walletPath: path.join(dangling, "wallet.json"),
        env: { KASGATE_NETWORK: "testnet-10" },
        io: { stdout: () => {}, stderr: () => {} },
      }),
    ).toThrow(StorageSecurityError);
    expect(fs.existsSync(missingReal)).toBe(false);
  });
});

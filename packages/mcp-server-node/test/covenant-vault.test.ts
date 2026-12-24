import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { createAgentSubKey, revokeAgentKey } from "../src/agent-keys.js";
import {
  CovenantVaultError,
  CovenantVaultStore,
  MIN_VAULT_CLOSE_SOMPI,
  ZERO_COVENANT_ID,
  coopCloseDigest,
  refundDigest,
  streamingStateDigest,
  verifyDigestBip340,
} from "../src/covenant-vault.js";
import { KaspaAgentKey } from "../src/crypto.js";
import { KasGateAgentClient } from "../src/gateway.js";
import { McpStdioServer } from "../src/mcp.js";
import { compilePolicy } from "../src/policy.js";
import { SpendLedger } from "../src/storage.js";

const tmpDirs: string[] = [];

function makeTmpDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-covenant-vault-"));
  tmpDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tmpDirs.length > 0) {
    fs.rmSync(tmpDirs.pop()!, { recursive: true, force: true });
  }
});

const OWNER_PRIV = "11".repeat(32);
const SELLER_PRIV = "22".repeat(32);
const SUB_B_PRIV = "33".repeat(32);
const COV_ID = "aa".repeat(32);
const UTXO_TXID = "cc".repeat(32);

function makeOwnerClient(dir: string, network: "testnet-10" | "mainnet" = "testnet-10") {
  const key = KaspaAgentKey.fromHex(OWNER_PRIV, network);
  const policy = compilePolicy({
    maxPerPaymentKas: "5",
    dailyCapKas: "25",
    allowlistMode: "open",
    allowedSlugs: [],
  });
  const ledger = new SpendLedger(path.join(dir, "spend-ledger.json"));
  const vaultStore = new CovenantVaultStore(path.join(dir, "covenant-vaults.json"));
  const client = new KasGateAgentClient({ key, policy, ledger, vaultStore });
  return { key, policy, ledger, vaultStore, client };
}

describe("Wave 5.2 MCP Covenant Vault Tools & Guardrails", () => {
  it("opens, signs 50 consecutive streaming vouchers, checks, and coop-closes via MCP tools with zero secret leaks", async () => {
    const dir = makeTmpDir();
    const { key, client } = makeOwnerClient(dir);
    const sellerKey = KaspaAgentKey.fromHex(SELLER_PRIV, "testnet-10");
    const server = new McpStdioServer(client);

    // 1. vault_open via MCP JSON-RPC
    const openResp = await server.handleRequest({
      jsonrpc: "2.0",
      id: 1,
      method: "tools/call",
      params: {
        name: "vault_open",
        arguments: {
          vaultId: "mcp-vault-50",
          covenantId: COV_ID,
          utxoTxid: UTXO_TXID,
          utxoVout: 0,
          sellerPubkey: sellerKey.publicKeyHex,
          capacitySompi: "1000000000", // 10 KAS
          expiryDaa: "964000",
          closeBufferDaa: "36000",
        },
      },
    });
    expect(openResp?.error).toBeUndefined();
    const openResult = openResp?.result as { isError?: boolean; content: Array<{ text: string }> };
    expect(openResult.isError).toBeUndefined();
    expect(openResult.content[0]!.text).not.toContain(OWNER_PRIV);
    const opened = JSON.parse(openResult.content[0]!.text) as { status: string; remainingSompi: string };
    expect(opened.status).toBe("open");
    expect(opened.remainingSompi).toBe("1000000000");

    // Verify 0600 permissions on vault store
    if (process.platform !== "win32") {
      const mode = fs.statSync(path.join(dir, "covenant-vaults.json")).mode & 0o777;
      expect(mode).toBe(0o600);
    }

    // 2. Sign 50 consecutive streaming vouchers (0.01 KAS each = 0.50 KAS total)
    for (let i = 1; i <= 50; i += 1) {
      const body = JSON.stringify({ call: i });
      const respSha = createHash("sha256").update(body).digest("hex");
      const signed = await client.vaultSignVoucher({
        vaultId: "mcp-vault-50",
        priceSompi: 1_000_000n,
        responseSha256: respSha,
        currentDaa: 100_000n,
      });
      expect(signed.sequence).toBe(i);
      expect(signed.cumulativeSettledSompi).toBe(String(i * 1_000_000));
      const dig = streamingStateDigest({
        covenantId: COV_ID,
        sequence: i,
        cumulativeSettledSompi: BigInt(i * 1_000_000),
        responseSha256: respSha,
      });
      expect(verifyDigestBip340(dig, key.publicKeyHex, signed.buyerSig)).toBe(true);
    }

    // 3. vault_check via MCP JSON-RPC
    const checkResp = await server.handleRequest({
      jsonrpc: "2.0",
      id: 2,
      method: "tools/call",
      params: { name: "vault_check", arguments: { vaultId: "mcp-vault-50" } },
    });
    const checkText = (checkResp?.result as { content: Array<{ text: string }> }).content[0]!.text;
    const checked = JSON.parse(checkText) as { sequence: number; cumulativeSettledSompi: string; remainingSompi: string };
    expect(checked.sequence).toBe(50);
    expect(checked.cumulativeSettledSompi).toBe("50000000");
    expect(checked.remainingSompi).toBe("950000000");

    // 4. vault_close (coop_close) via MCP JSON-RPC
    const closeResp = await server.handleRequest({
      jsonrpc: "2.0",
      id: 3,
      method: "tools/call",
      params: {
        name: "vault_close",
        arguments: { vaultId: "mcp-vault-50", closePath: "coop_close" },
      },
    });
    const closeResult = closeResp?.result as { isError?: boolean; content: Array<{ text: string }> };
    expect(closeResult.isError).toBeUndefined();
    expect(closeResult.content[0]!.text).not.toContain(OWNER_PRIV);
    const closed = JSON.parse(closeResult.content[0]!.text) as {
      status: string;
      buyerSignature: string;
      figures: { settledSompi: string; sellerSompi: string; treasuryFeeSompi: string };
    };
    expect(closed.status).toBe("closed_coop");
    expect(closed.figures.settledSompi).toBe("50000000");
    expect(closed.figures.treasuryFeeSompi).toBe("20000000");
    expect(closed.figures.sellerSompi).toBe("30000000");
    const closeDig = coopCloseDigest({ covenantId: COV_ID, finalSequence: 50, settledSompi: 50_000_000n });
    expect(verifyDigestBip340(closeDig, key.publicKeyHex, closed.buyerSignature)).toBe(true);
  });

  it("enforces guardrails: mainnet rejection, 0.41 KAS min close, caps, zero covenantId, and negative sompi", async () => {
    const dir = makeTmpDir();
    const sellerKey = KaspaAgentKey.fromHex(SELLER_PRIV, "testnet-10");

    // Mainnet rejected fail-closed
    const { client: mainnetClient } = makeOwnerClient(makeTmpDir(), "mainnet");
    await expect(
      mainnetClient.vaultOpen({
        vaultId: "v-main",
        covenantId: COV_ID,
        utxoTxid: UTXO_TXID,
        utxoVout: 0,
        sellerPubkey: sellerKey.publicKeyHex,
        capacitySompi: "100000000",
        expiryDaa: "500000",
      }),
    ).rejects.toThrow(/wrong_network/);

    const { client } = makeOwnerClient(dir, "testnet-10");

    // Below 0.41 KAS capacity rejected
    await expect(
      client.vaultOpen({
        vaultId: "v-tiny",
        covenantId: COV_ID,
        utxoTxid: UTXO_TXID,
        utxoVout: 0,
        sellerPubkey: sellerKey.publicKeyHex,
        capacitySompi: String(MIN_VAULT_CLOSE_SOMPI - 1n),
        expiryDaa: "500000",
      }),
    ).rejects.toThrow(/below_min_vault_close/);

    // Negative sompi rejected
    await expect(
      client.vaultOpen({
        vaultId: "v-neg",
        covenantId: COV_ID,
        utxoTxid: UTXO_TXID,
        utxoVout: 0,
        sellerPubkey: sellerKey.publicKeyHex,
        capacitySompi: "-100",
        expiryDaa: "500000",
      }),
    ).rejects.toThrow(/invalid_amount/);

    // Zero covenantId rejected
    await expect(
      client.vaultOpen({
        vaultId: "v-zero",
        covenantId: ZERO_COVENANT_ID,
        utxoTxid: UTXO_TXID,
        utxoVout: 0,
        sellerPubkey: sellerKey.publicKeyHex,
        capacitySompi: "100000000",
        expiryDaa: "500000",
      }),
    ).rejects.toThrow(/zero_covenant_id/);

    // Over daily cap (25 KAS) rejected
    await expect(
      client.vaultOpen({
        vaultId: "v-over",
        covenantId: COV_ID,
        utxoTxid: UTXO_TXID,
        utxoVout: 0,
        sellerPubkey: sellerKey.publicKeyHex,
        capacitySompi: "3000000000",
        expiryDaa: "500000",
      }),
    ).rejects.toThrow(/over_daily_cap/);

    // Open valid vault and check 0.41 KAS min close + early refund rejection + valid refund after expiry
    await client.vaultOpen({
      vaultId: "v-ok",
      covenantId: COV_ID,
      utxoTxid: UTXO_TXID,
      utxoVout: 0,
      sellerPubkey: sellerKey.publicKeyHex,
      capacitySompi: "100000000",
      expiryDaa: "200000",
      closeBufferDaa: "36000",
    });

    await expect(
      client.vaultClose({ vaultId: "v-ok", closePath: "coop_close", settledSompi: "40999999" }),
    ).rejects.toThrow(/below_min_vault_close/);

    await expect(
      client.vaultClose({ vaultId: "v-ok", closePath: "refund", currentDaa: "199999" }),
    ).rejects.toThrow(/vault_not_expired/);

    const refOut = await client.vaultClose({ vaultId: "v-ok", closePath: "refund", currentDaa: "200000" });
    expect(refOut.status).toBe("refunded");
    expect(refOut.figures.buyerChangeSompi).toBe("98000000");
    const rDig = refundDigest({ covenantId: COV_ID, refundSompi: 98_000_000n });
    expect(verifyDigestBip340(rDig, client.key.publicKeyHex, refOut.buyerSignature)).toBe(true);
  });

  it("enforces strict sub-key vs owner treasury isolation and revocation fail-closed", async () => {
    const dir = makeTmpDir();
    const { key: ownerKey, client: ownerClient, vaultStore, ledger } = makeOwnerClient(dir);
    const sellerKey = KaspaAgentKey.fromHex(SELLER_PRIV, "testnet-10");
    const agentKeysDir = path.join(dir, "agent-keys");
    const revocationPath = path.join(dir, "revoked.json");

    // Owner opens a treasury vault
    await ownerClient.vaultOpen({
      vaultId: "treasury-vault",
      covenantId: COV_ID,
      utxoTxid: UTXO_TXID,
      utxoVout: 0,
      sellerPubkey: sellerKey.publicKeyHex,
      capacitySompi: "100000000",
      expiryDaa: "500000",
    });

    // Create scoped agent sub-key A
    const subA = createAgentSubKey({
      ownerKey,
      agentKeysDir,
      label: "agent-a",
      maxPerPaymentKas: "1",
      dailyCapKas: "5",
      expiresAt: "2099-01-01T00:00:00.000Z",
    });
    const subAClient = new KasGateAgentClient({
      key: subA.key,
      policy: compilePolicy({ maxPerPaymentKas: "1", dailyCapKas: "5", allowlistMode: "open", allowedSlugs: [] }),
      ledger,
      vaultStore,
      agentKey: {
        agentKeyId: subA.agentKeyFile.agentKeyId,
        label: subA.agentKeyFile.label,
        attestation: subA.attestation,
        revocationListPath: revocationPath,
      },
    });

    // Sub-key A CANNOT read or close owner's treasury vault
    await expect(subAClient.vaultCheck("treasury-vault")).rejects.toThrow(/vault_scope_denied/);
    await expect(
      subAClient.vaultClose({ vaultId: "treasury-vault", closePath: "coop_close", settledSompi: "50000000" }),
    ).rejects.toThrow(/vault_scope_denied/);

    // Sub-key A can open its own vault within its 5 KAS cap
    const subAVault = await subAClient.vaultOpen({
      vaultId: "sub-a-vault",
      covenantId: "bb".repeat(32),
      utxoTxid: UTXO_TXID,
      utxoVout: 1,
      sellerPubkey: sellerKey.publicKeyHex,
      capacitySompi: "100000000",
      expiryDaa: "500000",
    });
    expect(subAVault.ownerScope).toBe(`agent:${subA.agentKeyFile.agentKeyId}`);

    // Owner cannot read sub-key A's vault under treasury scope (strict scope isolation)
    await expect(ownerClient.vaultCheck("sub-a-vault")).rejects.toThrow(/vault_scope_denied/);

    // Revoking sub-key A immediately blocks vault_check and vault_close
    await revokeAgentKey(revocationPath, subA.agentKeyFile.agentKeyId, "test_revocation");
    await expect(subAClient.vaultCheck("sub-a-vault")).rejects.toThrow(/revoked/);
  });

  it("serializes concurrent close-vs-refund races and rejects symlinked vault store files (O_NOFOLLOW)", async () => {
    const dir = makeTmpDir();
    const { client } = makeOwnerClient(dir);
    const sellerKey = KaspaAgentKey.fromHex(SELLER_PRIV, "testnet-10");
    await client.vaultOpen({
      vaultId: "race-vault",
      covenantId: COV_ID,
      utxoTxid: UTXO_TXID,
      utxoVout: 0,
      sellerPubkey: sellerKey.publicKeyHex,
      capacitySompi: "100000000",
      expiryDaa: "200000",
    });

    const settled = await Promise.allSettled([
      client.vaultClose({ vaultId: "race-vault", closePath: "coop_close", settledSompi: "50000000" }),
      client.vaultClose({ vaultId: "race-vault", closePath: "refund", currentDaa: "200000" }),
    ]);
    const ok = settled.filter((s) => s.status === "fulfilled");
    const err = settled.filter((s) => s.status === "rejected");
    expect(ok).toHaveLength(1);
    expect(err).toHaveLength(1);
    expect((err[0] as PromiseRejectedResult).reason).toBeInstanceOf(CovenantVaultError);

    // Symlink rejection via O_NOFOLLOW
    const symDir = makeTmpDir();
    const realFile = path.join(symDir, "real.json");
    fs.writeFileSync(realFile, '{"version":1,"vaults":{}}', { mode: 0o600 });
    const linkPath = path.join(symDir, "link.json");
    fs.symlinkSync(realFile, linkPath);
    const symStore = new CovenantVaultStore(linkPath);
    await expect(symStore.checkVault("x", "treasury")).rejects.toThrow();
    expect(SUB_B_PRIV.length).toBe(64);
  });
});

describe("Round 2 regressions", () => {
  const baseOpen = (vaultId: string, covenantId = COV_ID, utxoVout = 0, utxoTxid = UTXO_TXID) => ({
    vaultId,
    covenantId,
    utxoTxid,
    utxoVout,
    sellerPubkey: KaspaAgentKey.fromHex(SELLER_PRIV, "testnet-10").publicKeyHex,
    capacitySompi: "100000000",
    expiryDaa: "964000",
  });

  it("HIGH-1: rejects a second vaultId aliasing the same covenantId or funding outpoint", async () => {
    const dir = makeTmpDir();
    const { client } = makeOwnerClient(dir);
    await client.vaultOpen(baseOpen("dup-a"));

    await expect(client.vaultOpen(baseOpen("dup-b"))).rejects.toThrow(/duplicate_covenant_id/);
    await expect(client.vaultOpen(baseOpen("dup-c", COV_ID, 3, "ee".repeat(32)))).rejects.toThrow(
      /duplicate_covenant_id/,
    );
    await expect(client.vaultOpen(baseOpen("dup-d", "bb".repeat(32), 0))).rejects.toThrow(/duplicate_vault_utxo/);

    // Distinct covenantId and distinct outpoint is fine
    const ok = await client.vaultOpen(baseOpen("dup-e", "bb".repeat(32), 1));
    expect(ok.sequence).toBe(0);
    await expect(client.vaultCheck("dup-b")).rejects.toThrow(/vault_not_found/);

    // Finalized vaults keep their claim
    await client.vaultClose({ vaultId: "dup-a", closePath: "coop_close", settledSompi: "50000000" });
    await expect(client.vaultOpen(baseOpen("dup-f"))).rejects.toThrow(/duplicate_covenant_id/);
  });

  it("MEDIUM-2: daily cap covers existing 24h ledger spend plus open vaults remaining capacity", async () => {
    // (a) existing 24h spend + new vault > daily cap (25 KAS) is rejected
    const dirA = makeTmpDir();
    const a = makeOwnerClient(dirA);
    a.ledger.recordSpend({ slug: "kas-price", amountSompi: 2_000_000_000n, rail: "x402", reference: null });
    await expect(a.client.vaultOpen({ ...baseOpen("cap-a"), capacitySompi: "1000000000" })).rejects.toThrow(
      /over_daily_cap/,
    );
    const fits = await a.client.vaultOpen({ ...baseOpen("cap-a"), capacitySompi: "500000000" });
    expect(fits.capacitySompi).toBe("500000000");

    // (b) multiple open vaults summing past the daily cap are rejected
    const dirB = makeTmpDir();
    const b = makeOwnerClient(dirB);
    await b.client.vaultOpen({ ...baseOpen("multi-1"), capacitySompi: "1000000000" });
    await b.client.vaultOpen({ ...baseOpen("multi-2", "bb".repeat(32), 1), capacitySompi: "1000000000" });
    await expect(
      b.client.vaultOpen({ ...baseOpen("multi-3", "dd".repeat(32), 2), capacitySompi: "600000000" }),
    ).rejects.toThrow(/over_daily_cap/);
    const third = await b.client.vaultOpen({ ...baseOpen("multi-3", "dd".repeat(32), 2), capacitySompi: "500000000" });
    expect(third.vaultId).toBe("multi-3");

    // Concurrent opens cannot both slip past the cap
    const dirC = makeTmpDir();
    const c = makeOwnerClient(dirC);
    const settled = await Promise.allSettled([
      c.client.vaultOpen({ ...baseOpen("race-1"), capacitySompi: "1500000000" }),
      c.client.vaultOpen({ ...baseOpen("race-2", "bb".repeat(32), 1), capacitySompi: "1500000000" }),
    ]);
    expect(settled.filter((s) => s.status === "fulfilled")).toHaveLength(1);
  });

  it("MEDIUM-3: dangling symlinks at the vault store or lock path are rejected", async () => {
    const dir = makeTmpDir();
    const sellerPubkey = KaspaAgentKey.fromHex(SELLER_PRIV, "testnet-10").publicKeyHex;
    const openArgs = {
      vaultId: "sym-vault",
      ownerScope: "treasury",
      covenantId: COV_ID,
      network: "testnet-10" as const,
      utxoTxid: UTXO_TXID,
      utxoVout: 0,
      buyerPubkey: KaspaAgentKey.fromHex(OWNER_PRIV, "testnet-10").publicKeyHex,
      sellerPubkey,
      capacitySompi: 100_000_000n,
      expiryDaa: 964_000n,
      maxDailyCapSompi: 2_500_000_000n,
    };

    const danglingStore = path.join(dir, "dangling-vaults.json");
    fs.symlinkSync(path.join(dir, "missing-target.json"), danglingStore);
    const store = new CovenantVaultStore(danglingStore);
    await expect(store.checkVault("x", "treasury")).rejects.toThrow(/symlink/);
    await expect(store.openVault(openArgs)).rejects.toThrow(/symlink/);
    expect(fs.lstatSync(danglingStore).isSymbolicLink()).toBe(true);
    expect(fs.existsSync(path.join(dir, "missing-target.json"))).toBe(false);

    const realStore = path.join(dir, "real-vaults.json");
    fs.symlinkSync(path.join(dir, "missing-lock-target"), `${realStore}.lock`);
    const locked = new CovenantVaultStore(realStore);
    await expect(locked.checkVault("x", "treasury")).rejects.toThrow(/symlink/);

    // A missing (non-symlink) store still loads as empty
    const fresh = new CovenantVaultStore(path.join(dir, "fresh-vaults.json"));
    await expect(fresh.checkVault("x", "treasury")).rejects.toThrow(/vault_not_found/);
  });

  it("LOW-1: vault_open rejects non-number or invalid utxoVout without coercion", async () => {
    const dir = makeTmpDir();
    const { client } = makeOwnerClient(dir);
    const server = new McpStdioServer(client);
    const bad: unknown[] = [false, true, "", "0", null, -1, 1.5];
    let id = 10;
    for (const utxoVout of bad) {
      const resp = await server.handleRequest({
        jsonrpc: "2.0",
        id: id++,
        method: "tools/call",
        params: { name: "vault_open", arguments: { ...baseOpen("low1"), utxoVout } },
      });
      const result = resp?.result as { isError?: boolean; content: Array<{ text: string }> };
      expect(result.isError).toBe(true);
      expect(result.content[0]!.text).toMatch(/utxoVout/);
    }
    await expect(client.vaultCheck("low1")).rejects.toThrow(/vault_not_found/);
    const good = await server.handleRequest({
      jsonrpc: "2.0",
      id: 99,
      method: "tools/call",
      params: { name: "vault_open", arguments: { ...baseOpen("low1"), utxoVout: 0 } },
    });
    expect((good?.result as { isError?: boolean }).isError).toBeUndefined();
  });
});

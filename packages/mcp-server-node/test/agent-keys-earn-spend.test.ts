import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import {
  agentKeyFilePath,
  AgentKeyExpiredError,
  AgentKeyRevokedError,
  createAgentSubKey,
  HEADER_AGENT_ATTESTATION,
  HEADER_AGENT_SIG,
  listAgentSubKeys,
  loadAgentSubKey,
  loadRevocationList,
  resolveAgentSubKeyPolicy,
  revokeAgentKey,
  signAgentProvenance,
  verifyAgentAttestation,
  verifyAgentProvenance,
} from "../src/agent-keys.js";
import { runCli } from "../src/cli.js";
import { generatePrivateKeyHex, KaspaAgentKey, sha256Hex } from "../src/crypto.js";
import {
  buildAgentLedgerSummary,
  EarnLedger,
  EarnLedgerError,
  EarnReceiptError,
  exportUnifiedLedger,
  RECEIPT_SCHEME_V1,
  RECEIPT_SCHEME_V2,
  signKasGateReceipt,
  verifyAndRecordEarnedReceipt,
} from "../src/earn-ledger.js";
import { KasGateAgentClient, type FetchLike, type PaymentSettlementProvider } from "../src/gateway.js";
import { McpStdioServer } from "../src/mcp.js";
import { PolicyError } from "../src/policy.js";
import {
  createWallet,
  loadOrCreateWallet,
  SpendLedger,
  SpendLedgerError,
  StorageSecurityError,
  withFileLock,
} from "../src/storage.js";
import { ValidationError } from "../src/validation.js";

const tmpDirs: string[] = [];

function makeTmpDir(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-w3-test-"));
  tmpDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tmpDirs.length > 0) {
    const dir = tmpDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

function makeMpp402Response(amountSompi: string, network = "kaspa:testnet-10"): Response {
  const reqObj = {
    amount: amountSompi,
    currency: "KAS",
    recipient: "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqhqrxplya",
    methodDetails: {
      network,
      sessionType: "prepaid",
      nonce: "nonce-test-123456",
      depositUrl: null,
    },
  };
  const requestB64 = Buffer.from(JSON.stringify(reqObj), "utf8").toString("base64url");
  const header = `Payment id="ch-1", realm="kasgate", method="kaspa", intent="session", expires="2099-01-01T00:00:00Z", request="${requestB64}"`;
  return new Response(JSON.stringify({ detail: "Payment required" }), {
    status: 402,
    headers: {
      "Content-Type": "application/json",
      "WWW-Authenticate": header,
    },
  });
}

function makeMockProvider(onSign?: () => void): PaymentSettlementProvider {
  return async (input) => {
    onSign?.();
    return {
      rail: input.selectedRail,
      headers: { Authorization: "Payment mock-signed-cred" },
      txid: null,
      reference: "prepaid-ref-1",
      totalSpentSompi: input.challenges.mppSession?.amountSompi ?? input.challenges.quotedAmountSompi,
    };
  };
}

describe("Phase 1: Scoped, Revocable Agent Sub-Keys & Provenance", () => {
  it("creates a distinct agent sub-key with valid BIP-340 owner attestation and 0600/0700 perms", () => {
    const dir = makeTmpDir();
    const ownerKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const agentKeysDir = path.join(dir, "agent-keys");

    const created = createAgentSubKey({
      ownerKey,
      agentKeysDir,
      label: "research-bot",
      maxPerPaymentKas: "2",
      dailyCapKas: "5",
      expiresIn: "24h",
      allowedSlugs: ["kas-price", "kas-news"],
      tags: ["research", "market-data"],
    });

    expect(created.key.publicKeyHex).not.toBe(ownerKey.publicKeyHex);
    expect(created.agentKeyFile.privateKeyHex).not.toBe(ownerKey.redactionTokens()[0]);

    if (process.platform !== "win32") {
      expect(fs.statSync(agentKeysDir).mode & 0o777).toBe(0o700);
      expect(fs.statSync(created.filePath).mode & 0o777).toBe(0o600);
    }

    const verified = verifyAgentAttestation(created.attestation, {
      expectedOwnerPubkey: ownerKey.publicKeyHex,
      expectedNetwork: "testnet-10",
    });
    expect(verified.valid).toBe(true);

    const listed = listAgentSubKeys({ agentKeysDir });
    expect(listed).toHaveLength(1);
    expect(listed[0]?.agentKeyId).toBe(created.agentKeyFile.agentKeyId);
    expect(listed[0]?.allowedSlugs).toEqual(["kas-news", "kas-price"]);
    expect(listed[0]?.tags).toEqual(["market-data", "research"]);
    expect(JSON.stringify(listed)).not.toContain(created.agentKeyFile.privateKeyHex);
  });

  it("enforces allowlist, per-call ceiling, rolling 24h cap, and expiry fail-closed BEFORE signing", async () => {
    const dir = makeTmpDir();
    const ownerKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const agentKeysDir = path.join(dir, "agent-keys");
    const revPath = path.join(dir, "revoked-agent-keys.json");
    const ledgerPath = path.join(dir, "spend-ledger.json");

    let currentNowMs = Date.UTC(2026, 11, 24, 12, 0, 0);
    const created = createAgentSubKey({
      ownerKey,
      agentKeysDir,
      label: "scoped-buyer",
      maxPerPaymentKas: "2",
      dailyCapKas: "3",
      expiresIn: "1h",
      allowedSlugs: ["kas-price"],
      nowMs: currentNowMs,
    });

    // Env vars trying to widen caps & open allowlist MUST NOT widen attested policy
    const effectivePolicy = resolveAgentSubKeyPolicy(created.attestation, {
      KASGATE_MAX_PER_PAYMENT_KAS: "50",
      KASGATE_DAILY_CAP_KAS: "500",
      KASGATE_ALLOWLIST_MODE: "open",
      KASGATE_ALLOWED_SLUGS: "evil-slug,kas-price",
    });
    expect(effectivePolicy.raw.maxPerPaymentKas).toBe("2");
    expect(effectivePolicy.raw.dailyCapKas).toBe("3");
    expect(effectivePolicy.raw.allowlistMode).toBe("strict");
    expect(effectivePolicy.raw.allowedSlugs).toEqual(["kas-price"]);

    let signCount = 0;
    let nextPriceSompi = "150000000"; // 1.5 KAS
    const mockFetch: FetchLike = async (_url, init) => {
      const headers = new Headers(init?.headers);
      if (!headers.get("authorization")) {
        return makeMpp402Response(nextPriceSompi);
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    };

    const client = new KasGateAgentClient({
      key: created.key,
      policy: effectivePolicy,
      ledger: new SpendLedger(ledgerPath, () => currentNowMs),
      agentKey: {
        agentKeyId: created.agentKeyFile.agentKeyId,
        label: created.agentKeyFile.label,
        attestation: created.attestation,
        revocationListPath: revPath,
        now: () => currentNowMs,
      },
      gatewayUrl: "https://gw-testnet.kasgate.app",
      fetch: mockFetch,
      paymentProvider: makeMockProvider(() => {
        signCount += 1;
      }),
    });

    // 1. Disallowed slug fails closed before signing
    await expect(client.callPaidEndpoint({ slug: "evil-slug" })).rejects.toThrow(PolicyError);
    expect(signCount).toBe(0);

    // 2. Price above per-payment cap (2.5 KAS > 2 KAS) fails closed before signing
    nextPriceSompi = "250000000";
    await expect(client.callPaidEndpoint({ slug: "kas-price" })).rejects.toThrow(PolicyError);
    expect(signCount).toBe(0);

    // 3. Valid 1.5 KAS call succeeds
    nextPriceSompi = "150000000";
    const ok1 = await client.callPaidEndpoint({ slug: "kas-price" });
    expect(ok1.status).toBe(200);
    expect(signCount).toBe(1);

    // 4. Second 1.5 KAS call succeeds (total 3.0 KAS == daily cap)
    const ok2 = await client.callPaidEndpoint({ slug: "kas-price" });
    expect(ok2.status).toBe(200);
    expect(signCount).toBe(2);

    // 5. Third 1.5 KAS call exceeds rolling 24h cap (4.5 > 3.0 KAS) -> blocked before signing
    await expect(client.callPaidEndpoint({ slug: "kas-price" })).rejects.toThrow(PolicyError);
    expect(signCount).toBe(2);

    // 6. Advance clock past expiry (2h later) -> fails closed with AgentKeyExpiredError before signing
    currentNowMs += 2 * 3_600_000;
    await expect(client.callPaidEndpoint({ slug: "kas-price" })).rejects.toThrow(AgentKeyExpiredError);
    expect(signCount).toBe(2);
  });

  it("immediately enforces cross-process revocation on an already-running client before signing", async () => {
    const dir = makeTmpDir();
    const ownerKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const agentKeysDir = path.join(dir, "agent-keys");
    const revPath = path.join(dir, "revoked-agent-keys.json");
    const ledgerPath = path.join(dir, "spend-ledger.json");

    const created = createAgentSubKey({
      ownerKey,
      agentKeysDir,
      label: "revocable-bot",
      maxPerPaymentKas: "2",
      dailyCapKas: "10",
      expiresIn: "24h",
    });

    let signCount = 0;
    const mockFetch: FetchLike = async (_url, init) => {
      const headers = new Headers(init?.headers);
      if (!headers.get("authorization")) {
        return makeMpp402Response("100000000");
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    };

    const client = new KasGateAgentClient({
      key: created.key,
      policy: resolveAgentSubKeyPolicy(created.attestation, {}),
      ledger: new SpendLedger(ledgerPath),
      agentKey: {
        agentKeyId: created.agentKeyFile.agentKeyId,
        label: created.agentKeyFile.label,
        attestation: created.attestation,
        revocationListPath: revPath,
      },
      gatewayUrl: "https://gw-testnet.kasgate.app",
      fetch: mockFetch,
      paymentProvider: makeMockProvider(() => {
        signCount += 1;
      }),
    });

    // Works before revocation
    const first = await client.callPaidEndpoint({ slug: "kas-price" });
    expect(first.status).toBe(200);
    expect(signCount).toBe(1);

    // Another process revokes the key on disk
    await revokeAgentKey(revPath, created.agentKeyFile.agentKeyId, "compromised");
    if (process.platform !== "win32") {
      expect(fs.statSync(revPath).mode & 0o777).toBe(0o600);
    }

    // Already-running client MUST fail closed immediately BEFORE signing
    await expect(client.callPaidEndpoint({ slug: "kas-price" })).rejects.toThrow(AgentKeyRevokedError);
    expect(signCount).toBe(1);

    // Fresh load also fails closed
    expect(() =>
      loadAgentSubKey({ filePath: created.filePath, revocationListPath: revPath }),
    ).toThrow(AgentKeyRevokedError);
  });

  it("isolates treasury key completely: agent sub-key works when wallet.json is missing or poisoned", async () => {
    const dir = makeTmpDir();
    const walletPath = path.join(dir, "wallet.json");
    const agentKeysDir = path.join(dir, "agent-keys");
    const revPath = path.join(dir, "revoked-agent-keys.json");

    const { key: ownerKey } = createWallet({ walletPath, network: "testnet-10" });
    const created = createAgentSubKey({
      ownerKey,
      agentKeysDir,
      label: "isolated-worker",
      maxPerPaymentKas: "1",
      dailyCapKas: "5",
      expiresIn: "24h",
    });

    // Poison treasury wallet.json with invalid JSON & insecure perms (0644) — must NEVER be touched!
    fs.writeFileSync(walletPath, "NOT_VALID_JSON_POISON", { mode: 0o644 });

    let stdout = "";
    let stderr = "";
    const code = await runCli(
      ["status", "--agent-key", created.agentKeyFile.agentKeyId, "--wallet", walletPath],
      {
        KASGATE_AGENT_KEYS_DIR: agentKeysDir,
        KASGATE_REVOCATION_LIST_PATH: revPath,
      },
      {
        stdout: (t) => {
          stdout += t;
        },
        stderr: (t) => {
          stderr += t;
        },
      },
    );

    expect(code).toBe(0);
    expect(stderr).toBe("");
    const parsed = JSON.parse(stdout) as { mode: string; address: string; agentKey: { agentKeyId: string } };
    expect(parsed.mode).toBe("agent-sub-key");
    expect(parsed.address).toBe(created.key.address);
    expect(parsed.agentKey.agentKeyId).toBe(created.agentKeyFile.agentKeyId);
    expect(stdout).not.toContain(created.agentKeyFile.privateKeyHex);
    expect(stdout).not.toContain(ownerKey.redactionTokens()[0]);
  });

  it("attaches valid X-KasGate-Agent-Sig + X-KasGate-Agent-Attestation and rejects tampered/mismatched/revoked provenance", async () => {
    const dir = makeTmpDir();
    const ownerKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const otherKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const agentKeysDir = path.join(dir, "agent-keys");
    const ledgerPath = path.join(dir, "spend-ledger.json");

    const nowMs = Date.UTC(2026, 11, 24, 15, 0, 0);
    const created = createAgentSubKey({
      ownerKey,
      agentKeysDir,
      label: "prov-bot",
      maxPerPaymentKas: "2",
      dailyCapKas: "10",
      expiresIn: "2h",
      nowMs,
    });

    let capturedSig = "";
    let capturedAtt = "";
    const mockFetch: FetchLike = async (_url, init) => {
      const headers = new Headers(init?.headers);
      if (!headers.get("authorization")) {
        return makeMpp402Response("100000000");
      }
      capturedSig = headers.get(HEADER_AGENT_SIG) ?? "";
      capturedAtt = headers.get(HEADER_AGENT_ATTESTATION) ?? "";
      return new Response(JSON.stringify({ price: 0.15 }), { status: 200 });
    };

    const client = new KasGateAgentClient({
      key: created.key,
      policy: resolveAgentSubKeyPolicy(created.attestation, {}),
      ledger: new SpendLedger(ledgerPath, () => nowMs),
      agentKey: {
        agentKeyId: created.agentKeyFile.agentKeyId,
        label: created.agentKeyFile.label,
        attestation: created.attestation,
        now: () => nowMs,
      },
      gatewayUrl: "https://gw-testnet.kasgate.app",
      fetch: mockFetch,
      paymentProvider: makeMockProvider(),
    });

    // LLM cannot spoof provenance headers via custom headers
    await expect(
      client.callPaidEndpoint({
        slug: "kas-price",
        headers: { "X-KasGate-Agent-Sig": "t=1,sig=" + "00".repeat(64) },
      }),
    ).rejects.toThrow(ValidationError);

    const res = await client.callPaidEndpoint({ slug: "kas-price" });
    expect(res.status).toBe(200);
    expect(capturedSig).toMatch(/^t=[0-9]+,sig=[0-9a-f]{128}$/);
    expect(capturedAtt.length).toBeGreaterThan(20);

    // Valid provenance verifies
    const ok = verifyAgentProvenance({
      sigHeader: capturedSig,
      attestationHeader: capturedAtt,
      method: "GET",
      path: "/p/kas-price",
      nowMs,
      expectedOwnerPubkey: ownerKey.publicKeyHex,
      expectedNetwork: "testnet-10",
    });
    expect(ok.valid).toBe(true);

    // Tampered path rejected
    expect(
      verifyAgentProvenance({
        sigHeader: capturedSig,
        attestationHeader: capturedAtt,
        method: "GET",
        path: "/p/other-slug",
        nowMs,
      }).valid,
    ).toBe(false);

    // Tampered method rejected
    expect(
      verifyAgentProvenance({
        sigHeader: capturedSig,
        attestationHeader: capturedAtt,
        method: "POST",
        path: "/p/kas-price",
        nowMs,
      }).valid,
    ).toBe(false);

    // Stale timestamp (>300s skew) rejected
    expect(
      verifyAgentProvenance({
        sigHeader: capturedSig,
        attestationHeader: capturedAtt,
        method: "GET",
        path: "/p/kas-price",
        nowMs: nowMs + 600_000,
      }).valid,
    ).toBe(false);

    // Revoked key rejected
    expect(
      verifyAgentProvenance({
        sigHeader: capturedSig,
        attestationHeader: capturedAtt,
        method: "GET",
        path: "/p/kas-price",
        nowMs,
        revokedIds: [created.agentKeyFile.agentKeyId],
      }).valid,
    ).toBe(false);

    // Tampered attestation (raised cap) rejected
    const tamperedAtt = { ...created.attestation, dailyCapSompi: "999999999999" };
    expect(
      verifyAgentProvenance({
        sigHeader: capturedSig,
        attestationHeader: tamperedAtt,
        method: "GET",
        path: "/p/kas-price",
        nowMs,
      }).valid,
    ).toBe(false);

    // Wrong agent signature (signed by otherKey) rejected
    const forgedSig = signAgentProvenance({
      agentKey: otherKey,
      attestation: { ...created.attestation, agentPubkey: otherKey.publicKeyHex },
      method: "GET",
      path: "/p/kas-price",
      timestampSec: Math.floor(nowMs / 1000),
    })[HEADER_AGENT_SIG];
    expect(
      verifyAgentProvenance({
        sigHeader: forgedSig,
        attestationHeader: capturedAtt,
        method: "GET",
        path: "/p/kas-price",
        nowMs,
      }).valid,
    ).toBe(false);
  });
});

describe("Phase 2: Receipt-Bound Earn Hooks, Unified Ledger, Concurrency & Security", () => {
  it("verifies kasgate-receipt-v1 and v2 signatures, enforces response_sha256, destination, and replay protection", async () => {
    const dir = makeTmpDir();
    const earnPath = path.join(dir, "earn-ledger.json");
    const earnLedger = new EarnLedger(earnPath);

    const gatewayKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const rogueKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const ownerDest = "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqhqrxplya";
    const responseBody = JSON.stringify({ answer: 42, model: "agent-worker" });

    const v1Receipt = signKasGateReceipt(
      {
        scheme: RECEIPT_SCHEME_V1,
        endpoint_slug: "my-agent-api",
        key_id: gatewayKey.publicKeyHex,
        request_sha256: sha256Hex("GET /p/my-agent-api"),
        response_sha256: sha256Hex(responseBody),
        response_status: 200,
        settled_at: "2026-12-24T12:00:00.000Z",
        txid: "a".repeat(64),
        payout_destination: ownerDest,
        amount_sompi: "200000000",
      },
      gatewayKey,
    );

    // 1. Valid v1 receipt is recorded with 0600 perms
    const recorded = await verifyAndRecordEarnedReceipt(
      v1Receipt,
      responseBody,
      ownerDest,
      gatewayKey.publicKeyHex,
      { earnLedger, agentKeyId: "ak_worker01" },
    );
    expect(recorded.receiptId).toBe("a".repeat(64));
    expect(recorded.amountSompi).toBe("200000000");
    expect(recorded.agentKeyId).toBe("ak_worker01");
    if (process.platform !== "win32") {
      expect(fs.statSync(earnPath).mode & 0o777).toBe(0o600);
    }

    // 2. Replayed receipt_id is refused
    await expect(
      verifyAndRecordEarnedReceipt(v1Receipt, responseBody, ownerDest, gatewayKey.publicKeyHex, {
        earnLedger,
      }),
    ).rejects.toThrow(EarnReceiptError);

    // 3. response_sha256 mismatch is refused
    const v1Receipt2 = signKasGateReceipt(
      {
        ...v1Receipt,
        txid: "b".repeat(64),
      },
      gatewayKey,
    );
    await expect(
      verifyAndRecordEarnedReceipt(v1Receipt2, '{"answer":999}', ownerDest, gatewayKey.publicKeyHex, {
        earnLedger,
      }),
    ).rejects.toThrow(EarnReceiptError);

    // 4. Wrong payout destination is refused
    await expect(
      verifyAndRecordEarnedReceipt(
        v1Receipt2,
        responseBody,
        "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqother",
        gatewayKey.publicKeyHex,
        { earnLedger },
      ),
    ).rejects.toThrow(EarnReceiptError);

    // 5. Invalid BIP-340 signature (tampered amount) is refused
    await expect(
      verifyAndRecordEarnedReceipt(
        { ...v1Receipt2, amount_sompi: "999999999" },
        responseBody,
        ownerDest,
        gatewayKey.publicKeyHex,
        { earnLedger },
      ),
    ).rejects.toThrow(EarnReceiptError);

    // 6. Untrusted gateway key is refused
    const rogueReceipt = signKasGateReceipt(
      {
        ...v1Receipt,
        key_id: rogueKey.publicKeyHex,
        txid: "c".repeat(64),
      },
      rogueKey,
    );
    await expect(
      verifyAndRecordEarnedReceipt(rogueReceipt, responseBody, ownerDest, gatewayKey.publicKeyHex, {
        earnLedger,
      }),
    ).rejects.toThrow(EarnReceiptError);

    // 7. Valid kasgate-receipt-v2 with stablecoin_settlement.destination_address succeeds
    const v2Body = '{"settled":true}';
    const v2Receipt = signKasGateReceipt(
      {
        scheme: RECEIPT_SCHEME_V2,
        network: "kaspa:mainnet",
        endpoint_slug: "kasgate-pay-stablecoin",
        key_id: gatewayKey.publicKeyHex,
        request_sha256: sha256Hex("req-v2"),
        response_sha256: sha256Hex(v2Body),
        response_status: 200,
        settled_at: "2026-12-24T12:05:00.000Z",
        txid: "d".repeat(64),
        amount_sompi: "500000000",
        stablecoin_settlement: {
          destination_address: "0xabc123stablecoindest",
          asset: "USDC",
        },
      },
      gatewayKey,
    );
    const recV2 = await verifyAndRecordEarnedReceipt(
      v2Receipt,
      v2Body,
      "0xabc123stablecoindest",
      gatewayKey.publicKeyHex,
      { earnLedger, network: "kaspa:mainnet", agentKeyId: "ak_worker01" },
    );
    expect(recV2.scheme).toBe(RECEIPT_SCHEME_V2);
    expect(earnLedger.listEntries()).toHaveLength(2);
  });

  it("enforces concurrency under epoch caps and PID-liveness stale lock eviction", async () => {
    const dir = makeTmpDir();
    const ownerKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const agentKeysDir = path.join(dir, "agent-keys");
    const ledgerPath = path.join(dir, "spend-ledger.json");

    const created = createAgentSubKey({
      ownerKey,
      agentKeysDir,
      label: "parallel-bot",
      maxPerPaymentKas: "2",
      dailyCapKas: "3",
      expiresIn: "24h",
    });

    const mockFetch: FetchLike = async (_url, init) => {
      await new Promise((r) => setTimeout(r, 10));
      const headers = new Headers(init?.headers);
      if (!headers.get("authorization")) {
        return makeMpp402Response("100000000"); // 1 KAS
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    };

    const ledger = new SpendLedger(ledgerPath);
    const client = new KasGateAgentClient({
      key: created.key,
      policy: resolveAgentSubKeyPolicy(created.attestation, {}),
      ledger,
      agentKey: {
        agentKeyId: created.agentKeyFile.agentKeyId,
        label: created.agentKeyFile.label,
        attestation: created.attestation,
      },
      gatewayUrl: "https://gw-testnet.kasgate.app",
      fetch: mockFetch,
      paymentProvider: makeMockProvider(),
    });

    // 5 concurrent 1 KAS calls against a 3 KAS daily cap -> strictly 3 succeed, 2 fail
    const results = await Promise.allSettled(
      Array.from({ length: 5 }, () => client.callPaidEndpoint({ slug: "kas-price" })),
    );
    const fulfilled = results.filter((r) => r.status === "fulfilled");
    const rejected = results.filter((r) => r.status === "rejected");
    expect(fulfilled).toHaveLength(3);
    expect(rejected).toHaveLength(2);
    expect(ledger.getUsage24h({ agentKeyId: created.agentKeyFile.agentKeyId }).usedSompi).toBe(300_000_000n);

    // PID-liveness stale lock tests
    const lockTarget = path.join(dir, "lock-test.json");
    const lockPath = `${lockTarget}.lock`;

    // 1. Live PID lock is NEVER evicted even if mtime is 10 minutes old
    fs.writeFileSync(lockPath, JSON.stringify({ pid: process.pid, createdAtMs: Date.now() - 600_000 }), {
      mode: 0o600,
    });
    const oldTime = new Date(Date.now() - 600_000);
    fs.utimesSync(lockPath, oldTime, oldTime);

    await expect(
      withFileLock(lockTarget, async () => "should-not-run", {
        staleLockMs: 1_000,
        timeoutMs: 80,
      }),
    ).rejects.toThrow(SpendLedgerError);
    expect(fs.existsSync(lockPath)).toBe(true);

    // 2. Dead PID lock IS immediately evicted and acquired
    fs.writeFileSync(lockPath, JSON.stringify({ pid: 999999, createdAtMs: Date.now() }), { mode: 0o600 });
    const acquiredResult = await withFileLock(lockTarget, async () => "acquired-after-evict", {
      staleLockMs: 60_000,
      timeoutMs: 1_000,
      isPidAlive: () => false,
    });
    expect(acquiredResult).toBe("acquired-after-evict");
    expect(fs.existsSync(lockPath)).toBe(false);
  });

  it("exports unified JSON & formula-safe CSV ledger and exposes read-only agent_ledger_summary MCP tool", async () => {
    const dir = makeTmpDir();
    const ownerKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const gatewayKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const agentKeysDir = path.join(dir, "agent-keys");
    const spendPath = path.join(dir, "spend-ledger.json");
    const earnPath = path.join(dir, "earn-ledger.json");

    const created = createAgentSubKey({
      ownerKey,
      agentKeysDir,
      label: "accounting-bot",
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      expiresIn: "24h",
    });

    const spendLedger = new SpendLedger(spendPath);
    const earnLedger = new EarnLedger(earnPath);

    spendLedger.recordSpend({
      slug: "kas-price",
      amountSompi: 100_000_000n, // 1 KAS
      rail: "mpp-session",
      reference: "=CMD('calc')", // CSV formula injection attempt
      agentKeyId: created.agentKeyFile.agentKeyId,
      agentLabel: created.agentKeyFile.label,
    });

    const body = '{"earned":true}';
    const receipt = signKasGateReceipt(
      {
        scheme: RECEIPT_SCHEME_V1,
        endpoint_slug: "my-service",
        key_id: gatewayKey.publicKeyHex,
        request_sha256: sha256Hex("req"),
        response_sha256: sha256Hex(body),
        response_status: 200,
        settled_at: "2026-12-24T12:10:00.000Z",
        txid: "e".repeat(64),
        payout_destination: ownerKey.address,
        amount_sompi: "350000000", // 3.5 KAS
      },
      gatewayKey,
    );
    await verifyAndRecordEarnedReceipt(receipt, body, ownerKey.address, gatewayKey.publicKeyHex, {
      earnLedger,
      agentKeyId: created.agentKeyFile.agentKeyId,
    });

    // JSON export
    const jsonOut = JSON.parse(
      exportUnifiedLedger({
        spendLedger,
        earnLedger,
        format: "json",
        agentKeyId: created.agentKeyFile.agentKeyId,
      }),
    ) as { summary: { netKas: string; spendTotalKas: string; earnTotalKas: string }; entries: unknown[] };
    expect(jsonOut.summary.spendTotalKas).toBe("1");
    expect(jsonOut.summary.earnTotalKas).toBe("3.5");
    expect(jsonOut.summary.netKas).toBe("2.5");
    expect(jsonOut.entries).toHaveLength(2);

    // CSV export neutralizes formula injection
    const csvOut = exportUnifiedLedger({
      spendLedger,
      earnLedger,
      format: "csv",
      agentKeyId: created.agentKeyFile.agentKeyId,
    });
    expect(csvOut).toContain("type,id,timestamp_iso,agent_key_id,slug");
    expect(csvOut).toContain("'=CMD('calc')");

    // Read-only agent_ledger_summary MCP tool
    const client = new KasGateAgentClient({
      key: created.key,
      policy: resolveAgentSubKeyPolicy(created.attestation, {}),
      ledger: spendLedger,
      earnLedger,
      agentKey: {
        agentKeyId: created.agentKeyFile.agentKeyId,
        label: created.agentKeyFile.label,
        attestation: created.attestation,
      },
      gatewayUrl: "https://gw-testnet.kasgate.app",
    });
    const server = new McpStdioServer(client);
    const resp = await server.handleRequest({
      jsonrpc: "2.0",
      id: 1,
      method: "tools/call",
      params: { name: "agent_ledger_summary", arguments: {} },
    });
    const text = (resp?.result as { content: Array<{ text: string }> }).content[0]?.text ?? "";
    const summary = JSON.parse(text) as { mode: string; netKas: string; earnCount: number; spendCount: number };
    expect(summary.mode).toBe("agent-sub-key");
    expect(summary.netKas).toBe("2.5");
    expect(summary.earnCount).toBe(1);
    expect(summary.spendCount).toBe(1);
    expect(text).not.toContain(created.agentKeyFile.privateKeyHex);
    expect(text).not.toContain(ownerKey.redactionTokens()[0]);
  });

  it("enforces 0600 + O_NOFOLLOW on agent keys, revocation list, earn ledger, and blocks ID path traversal", async () => {
    const dir = makeTmpDir();
    const ownerKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const agentKeysDir = path.join(dir, "agent-keys");
    const revPath = path.join(dir, "revoked-agent-keys.json");
    const earnPath = path.join(dir, "earn-ledger.json");

    // Path traversal blocked
    expect(() => agentKeyFilePath(agentKeysDir, "../wallet")).toThrow(ValidationError);
    expect(() => agentKeyFilePath(agentKeysDir, "ak/../../etc/passwd")).toThrow(ValidationError);

    const created = createAgentSubKey({
      ownerKey,
      agentKeysDir,
      label: "perm-test",
      maxPerPaymentKas: "1",
      dailyCapKas: "5",
      expiresIn: "24h",
    });

    if (process.platform !== "win32") {
      // 0644 agent key rejected
      fs.chmodSync(created.filePath, 0o644);
      expect(() => loadAgentSubKey({ filePath: created.filePath })).toThrow(StorageSecurityError);
      fs.chmodSync(created.filePath, 0o600);

      // Symlinked agent key rejected (O_NOFOLLOW)
      const symKey = path.join(agentKeysDir, "ak_symlink.json");
      fs.symlinkSync(created.filePath, symKey);
      expect(() => loadAgentSubKey({ filePath: symKey })).toThrow(StorageSecurityError);

      // 0644 revocation list rejected
      await revokeAgentKey(revPath, "ak_dummy01");
      fs.chmodSync(revPath, 0o644);
      expect(() => loadAgentSubKey({ filePath: created.filePath, revocationListPath: revPath })).toThrow(
        StorageSecurityError,
      );
      fs.chmodSync(revPath, 0o600);

      // Symlinked revocation list rejected
      const symRev = path.join(dir, "rev-symlink.json");
      fs.symlinkSync(revPath, symRev);
      expect(() => loadAgentSubKey({ filePath: created.filePath, revocationListPath: symRev })).toThrow(
        StorageSecurityError,
      );

      // 0644 earn ledger rejected
      fs.writeFileSync(earnPath, JSON.stringify({ version: 1, entries: [] }), { mode: 0o644 });
      const earnLedger = new EarnLedger(earnPath);
      expect(() => earnLedger.listEntries()).toThrow(StorageSecurityError);

      // Symlinked earn ledger rejected
      fs.chmodSync(earnPath, 0o600);
      const symEarn = path.join(dir, "earn-symlink.json");
      fs.symlinkSync(earnPath, symEarn);
      expect(() => new EarnLedger(symEarn).listEntries()).toThrow(StorageSecurityError);
    }
  });

  it("runs CLI agent-key create/list/revoke, earn record/list, and ledger export json/csv end-to-end", async () => {
    const dir = makeTmpDir();
    const walletPath = path.join(dir, "wallet.json");
    const agentKeysDir = path.join(dir, "agent-keys");
    const revPath = path.join(dir, "revoked-agent-keys.json");
    const spendPath = path.join(dir, "spend-ledger.json");
    const earnPath = path.join(dir, "earn-ledger.json");

    const { key: ownerKey } = createWallet({ walletPath, network: "testnet-10" });
    const env: NodeJS.ProcessEnv = {
      KASGATE_WALLET_PATH: walletPath,
      KASGATE_AGENT_KEYS_DIR: agentKeysDir,
      KASGATE_REVOCATION_LIST_PATH: revPath,
      KASGATE_LEDGER_PATH: spendPath,
      KASGATE_EARN_LEDGER_PATH: earnPath,
    };

    const run = async (args: string[]) => {
      let stdout = "";
      let stderr = "";
      const code = await runCli(args, env, {
        stdout: (t) => {
          stdout += t;
        },
        stderr: (t) => {
          stderr += t;
        },
      });
      return { code, stdout, stderr };
    };

    // Create sub-key via CLI
    const created = await run([
      "agent-key",
      "create",
      "--label",
      "cli-worker",
      "--max-per-payment",
      "2",
      "--daily-cap",
      "10",
      "--expires-in",
      "48h",
      "--allowed-slugs",
      "kas-price",
      "--tags",
      "cli,worker",
    ]);
    expect(created.code).toBe(0);
    const createdJson = JSON.parse(created.stdout) as { agentKeyId: string; filePath: string };
    expect(createdJson.agentKeyId).toMatch(/^ak_/);
    expect(created.stdout).not.toContain(ownerKey.redactionTokens()[0]);

    // List sub-keys via CLI
    const listed = await run(["agent-key", "list"]);
    expect(listed.code).toBe(0);
    const listedJson = JSON.parse(listed.stdout) as { keys: Array<{ agentKeyId: string; revoked: boolean }> };
    expect(listedJson.keys).toHaveLength(1);
    expect(listedJson.keys[0]?.revoked).toBe(false);

    // Record an earned receipt via CLI
    const gatewayKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const bodyPath = path.join(dir, "body.json");
    const receiptPath = path.join(dir, "receipt.json");
    const bodyText = '{"result":"ok"}';
    fs.writeFileSync(bodyPath, bodyText, "utf8");
    const signedReceipt = signKasGateReceipt(
      {
        scheme: RECEIPT_SCHEME_V1,
        endpoint_slug: "worker-api",
        key_id: gatewayKey.publicKeyHex,
        request_sha256: sha256Hex("req"),
        response_sha256: sha256Hex(bodyText),
        response_status: 200,
        settled_at: "2026-12-24T13:00:00.000Z",
        txid: "f".repeat(64),
        payout_destination: ownerKey.address,
        amount_sompi: "150000000",
      },
      gatewayKey,
    );
    fs.writeFileSync(receiptPath, JSON.stringify(signedReceipt), "utf8");

    const earnRec = await run([
      "earn",
      "record",
      "--receipt",
      receiptPath,
      "--body",
      bodyPath,
      "--destination",
      ownerKey.address,
      "--gateway-pubkey",
      gatewayKey.publicKeyHex,
      "--agent-key",
      createdJson.agentKeyId,
    ]);
    expect(earnRec.code).toBe(0);

    const earnList = await run(["earn", "list", "--agent-key", createdJson.agentKeyId]);
    expect(earnList.code).toBe(0);
    expect((JSON.parse(earnList.stdout) as { count: number }).count).toBe(1);

    // Export unified ledger in JSON & CSV
    const expJson = await run(["ledger", "export", "--format", "json", "--agent-key", createdJson.agentKeyId]);
    expect(expJson.code).toBe(0);
    expect((JSON.parse(expJson.stdout) as { summary: { earnTotalKas: string } }).summary.earnTotalKas).toBe("1.5");

    const expCsv = await run(["ledger", "export", "--format", "csv", "--agent-key", createdJson.agentKeyId]);
    expect(expCsv.code).toBe(0);
    expect(expCsv.stdout).toContain("earn,");

    // Revoke sub-key via CLI
    const rev = await run(["agent-key", "revoke", createdJson.agentKeyId, "--reason", "done"]);
    expect(rev.code).toBe(0);
    const listedAfter = await run(["agent-key", "list"]);
    expect((JSON.parse(listedAfter.stdout) as { keys: Array<{ revoked: boolean }> }).keys[0]?.revoked).toBe(true);
  });
});

describe("Round 2 red-team regressions", () => {
  const ownerDest = "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqhqrxplya";

  function makeReceipt(gatewayKey: KaspaAgentKey, txid: string, body: string, withAmount: boolean): Record<string, unknown> {
    return signKasGateReceipt(
      {
        scheme: RECEIPT_SCHEME_V1,
        endpoint_slug: "worker-api",
        key_id: gatewayKey.publicKeyHex,
        request_sha256: sha256Hex("req"),
        response_sha256: sha256Hex(body),
        response_status: 200,
        settled_at: "2026-12-24T12:00:00.000Z",
        txid,
        payout_destination: ownerDest,
        ...(withAmount ? { amount_sompi: "100000000" } : {}),
      },
      gatewayKey,
    );
  }

  it("rejects negative or malformed amountSompi and never persists it to the earn ledger", async () => {
    const dir = makeTmpDir();
    const earnPath = path.join(dir, "earn-ledger.json");
    const earnLedger = new EarnLedger(earnPath);
    const gatewayKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const body = '{"ok":true}';

    await expect(
      verifyAndRecordEarnedReceipt(makeReceipt(gatewayKey, "1".repeat(64), body, false), body, ownerDest, gatewayKey.publicKeyHex, {
        earnLedger,
        amountSompi: -1n,
      }),
    ).rejects.toThrow(EarnReceiptError);
    await expect(
      verifyAndRecordEarnedReceipt(makeReceipt(gatewayKey, "2".repeat(64), body, false), body, ownerDest, gatewayKey.publicKeyHex, {
        earnLedger,
        amountSompi: "-5",
      }),
    ).rejects.toThrow(EarnReceiptError);
    expect(earnLedger.listEntries()).toHaveLength(0);

    const base = {
      settledAt: "2026-12-24T12:00:00.000Z",
      endpointSlug: "worker-api",
      destination: ownerDest,
      responseSha256: sha256Hex(body),
      scheme: RECEIPT_SCHEME_V1,
      keyId: gatewayKey.publicKeyHex,
      agentKeyId: null,
      txid: null,
    };
    for (const bad of ["-1", "01", "1.5", "abc", ""]) {
      await expect(earnLedger.appendVerifiedEntry({ ...base, receiptId: "bad-" + bad, amountSompi: bad })).rejects.toThrow(
        EarnReceiptError,
      );
    }
    expect(earnLedger.listEntries()).toHaveLength(0);

    // Ledger remains usable after the rejected writes (not bricked)
    const ok = await earnLedger.appendVerifiedEntry({ ...base, receiptId: "good-1", amountSompi: "0" });
    expect(ok.amountSompi).toBe("0");
    expect(earnLedger.listEntries()).toHaveLength(1);
  });

  it("pins agent_ledger_summary to the active sub-key and rejects mismatched filterAgentKeyId", async () => {
    const dir = makeTmpDir();
    const ownerKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const agentKeysDir = path.join(dir, "agent-keys");
    const mk = (label: string) =>
      createAgentSubKey({ ownerKey, agentKeysDir, label, maxPerPaymentKas: "5", dailyCapKas: "25", expiresIn: "24h" });
    const a = mk("agent-a");
    const b = mk("agent-b");
    const spendLedger = new SpendLedger(path.join(dir, "spend-ledger.json"));
    const earnLedger = new EarnLedger(path.join(dir, "earn-ledger.json"));

    spendLedger.recordSpend({ slug: "kas-price", amountSompi: 100_000_000n, rail: "mpp-session", agentKeyId: a.agentKeyFile.agentKeyId });
    spendLedger.recordSpend({ slug: "kas-price", amountSompi: 300_000_000n, rail: "mpp-session", agentKeyId: b.agentKeyFile.agentKeyId });
    spendLedger.recordSpend({ slug: "kas-price", amountSompi: 700_000_000n, rail: "mpp-session" });

    const client = new KasGateAgentClient({
      key: a.key,
      policy: resolveAgentSubKeyPolicy(a.attestation, {}),
      ledger: spendLedger,
      earnLedger,
      agentKey: { agentKeyId: a.agentKeyFile.agentKeyId, label: a.agentKeyFile.label, attestation: a.attestation },
      gatewayUrl: "https://gw-testnet.kasgate.app",
    });
    const server = new McpStdioServer(client);
    const call = async (args: Record<string, unknown>) => {
      const resp = await server.handleRequest({
        jsonrpc: "2.0",
        id: 1,
        method: "tools/call",
        params: { name: "agent_ledger_summary", arguments: args },
      });
      return resp?.result as { isError?: boolean; content: Array<{ text: string }> };
    };

    const own = await call({});
    const ownSummary = JSON.parse(own.content[0]!.text) as { filterAgentKeyId: string; spendTotalSompi: string };
    expect(ownSummary.filterAgentKeyId).toBe(a.agentKeyFile.agentKeyId);
    expect(ownSummary.spendTotalSompi).toBe("100000000");

    const same = await call({ agentKeyId: a.agentKeyFile.agentKeyId });
    expect((JSON.parse(same.content[0]!.text) as { spendTotalSompi: string }).spendTotalSompi).toBe("100000000");

    const other = await call({ agentKeyId: b.agentKeyFile.agentKeyId });
    expect(other.isError).toBe(true);
    expect(other.content[0]!.text).not.toContain("300000000");

    expect(() =>
      buildAgentLedgerSummary({
        spendLedger,
        earnLedger,
        policy: resolveAgentSubKeyPolicy(a.attestation, {}),
        mode: "agent-sub-key",
        activeAgentKey: null,
        filterAgentKeyId: b.agentKeyFile.agentKeyId,
      }),
    ).not.toThrow();
    expect(() =>
      buildAgentLedgerSummary({
        spendLedger,
        earnLedger,
        policy: resolveAgentSubKeyPolicy(a.attestation, {}),
        mode: "agent-sub-key",
        activeAgentKey: client.getLedgerSummary().activeAgentKey,
        filterAgentKeyId: "treasury",
      }),
    ).toThrow(EarnLedgerError);
  });

  it("neutralizes CSV formula injection with leading spaces or leading newlines", async () => {
    const dir = makeTmpDir();
    const spendLedger = new SpendLedger(path.join(dir, "spend-ledger.json"));
    const earnLedger = new EarnLedger(path.join(dir, "earn-ledger.json"));
    spendLedger.recordSpend({ slug: "kas-price", amountSompi: 1n, rail: "mpp-session", reference: " =1+1" });
    spendLedger.recordSpend({ slug: "kas-price", amountSompi: 1n, rail: "mpp-session", reference: "\n=1+1" });
    spendLedger.recordSpend({ slug: "kas-price", amountSompi: 1n, rail: "mpp-session", reference: "\t@SUM(A1)" });
    const csv = exportUnifiedLedger({ spendLedger, earnLedger, format: "csv" });
    expect(csv).toContain("' =1+1");
    expect(csv).toContain('"\'\n=1+1"');
    expect(csv).toContain("'\t@SUM(A1)");
  });

  it("fails closed on dangling symlinks at revocation list, earn ledger, spend ledger, and wallet paths", () => {
    const dir = makeTmpDir();
    const missing = path.join(dir, "does-not-exist");

    const revPath = path.join(dir, "revoked-agent-keys.json");
    fs.symlinkSync(missing, revPath);
    expect(() => loadRevocationList(revPath)).toThrow();

    const earnPath = path.join(dir, "earn-ledger.json");
    fs.symlinkSync(missing, earnPath);
    expect(() => new EarnLedger(earnPath).listEntries()).toThrow();

    const spendPath = path.join(dir, "spend-ledger.json");
    fs.symlinkSync(missing, spendPath);
    expect(() => new SpendLedger(spendPath).listEntries()).toThrow();
    expect(() => new SpendLedger(spendPath).getUsage24h()).toThrow();

    const walletPath = path.join(dir, "wallet.json");
    fs.symlinkSync(missing, walletPath);
    expect(() => loadOrCreateWallet({ walletPath })).toThrow();
    expect(fs.lstatSync(walletPath).isSymbolicLink()).toBe(true);

    // Genuinely missing files still read as empty
    expect(loadRevocationList(path.join(dir, "absent-rev.json")).revoked).toEqual([]);
    expect(new EarnLedger(path.join(dir, "absent-earn.json")).listEntries()).toEqual([]);
    expect(new SpendLedger(path.join(dir, "absent-spend.json")).listEntries()).toEqual([]);
  });

  it("revoked sub-key check fails closed when the revocation list is a dangling symlink", async () => {
    const dir = makeTmpDir();
    const ownerKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const created = createAgentSubKey({
      ownerKey,
      agentKeysDir: path.join(dir, "agent-keys"),
      label: "dangling",
      maxPerPaymentKas: "1",
      dailyCapKas: "5",
      expiresIn: "24h",
    });
    const revPath = path.join(dir, "revoked-agent-keys.json");
    fs.symlinkSync(path.join(dir, "gone.json"), revPath);
    expect(() => loadAgentSubKey({ filePath: created.filePath, revocationListPath: revPath })).toThrow();
  });
});

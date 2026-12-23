import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  AgentKeyExpiredError,
  AgentKeyRevokedError,
  createAgentSubKey,
  KaspaAgentKey,
  fundAndPay,
  HEADER_AGENT_ATTESTATION,
  HEADER_AGENT_SIG,
  KasGateAgentClient,
  parse402Challenges,
  compilePolicy,
  PolicyError,
  ProtocolError,
  revokeAgentKey,
  SpendLedger,
  type FetchLike,
} from "../src/index.js";

const TEST_PRIVKEY_HEX = "11".repeat(32);
const OWNER_PRIVKEY_HEX = "22".repeat(32);
const GATEWAY_URL = "https://gw-testnet.kasgate.app";
const MERCHANT_ADDR = KaspaAgentKey.fromHex("33".repeat(32), "testnet-10").address;
const FEE_ADDR = KaspaAgentKey.fromHex("44".repeat(32), "testnet-10").address;

function makePrepaid402Response(options?: { fundAndPayUrl?: string | null; amount?: string; minDeposit?: string }): Response {
  const offer: Record<string, unknown> = {
    scheme: "kasgate-prepaid-v1",
    network: "kaspa:testnet-10",
    asset: "KAS",
    amount: options?.amount ?? "10000000", // 0.1 KAS
    payTo: MERCHANT_ADDR,
    merchantId: "11111111-1111-1111-1111-111111111111",
    prepaidOnly: true,
    minDepositSompi: options?.minDeposit ?? "60000000", // 0.6 KAS
    depositQuoteUrl: `${GATEWAY_URL}/v1/prepaid/deposits/quote`,
    depositUrl: `${GATEWAY_URL}/v1/prepaid/deposits`,
    challengeUrl: `${GATEWAY_URL}/v1/prepaid/challenge`,
    balanceUrl: `${GATEWAY_URL}/v1/prepaid/balance?slug=weather`,
  };
  if (options?.fundAndPayUrl !== null) {
    offer.fundAndPayUrl = options?.fundAndPayUrl ?? `${GATEWAY_URL}/v1/prepaid/fund-and-pay`;
  }
  const reqB64 = Buffer.from(
    JSON.stringify({
      amount: offer.amount,
      currency: "KAS",
      recipient: MERCHANT_ADDR,
      methodDetails: {
        network: "kaspa:testnet-10",
        sessionType: "prepaid",
        nonce: "ab".repeat(32),
        depositUrl: offer.depositUrl,
      },
    }),
  ).toString("base64url");

  return new Response(JSON.stringify({ error: "payment_required", message: "pay", accepts: [offer] }), {
    status: 402,
    headers: {
      "Content-Type": "application/json",
      "WWW-Authenticate": `Payment id="ch-1", realm="gw-testnet.kasgate.app", method="kaspa", intent="session", request="${reqB64}", expires="2030-01-01T00:00:00Z"`,
    },
  });
}

describe("Wave 3.2: MCP one-step fundAndPay helper", () => {
  let tmpDir: string;
  let ledgerPath: string;
  let revocationPath: string;

  beforeEach(() => {
    tmpDir = mkdtempSync(path.join(tmpdir(), "kasgate-onestep-"));
    ledgerPath = path.join(tmpDir, "spend-ledger.json");
    revocationPath = path.join(tmpDir, "revoked-agent-keys.json");
  });

  afterEach(() => {
    rmSync(tmpDir, { recursive: true, force: true });
  });

  it("parses fundAndPayUrl and one_step_supported from 402 accepts", () => {
    const resp = makePrepaid402Response();
    const body = {
      accepts: [
        {
          scheme: "kasgate-prepaid-v1",
          network: "kaspa:testnet-10",
          amount: "10000000",
          payTo: MERCHANT_ADDR,
          merchantId: "11111111-1111-1111-1111-111111111111",
          prepaidOnly: true,
          minDepositSompi: "60000000",
          depositQuoteUrl: `${GATEWAY_URL}/v1/prepaid/deposits/quote`,
          depositUrl: `${GATEWAY_URL}/v1/prepaid/deposits`,
          challengeUrl: `${GATEWAY_URL}/v1/prepaid/challenge`,
          balanceUrl: `${GATEWAY_URL}/v1/prepaid/balance?slug=weather`,
          fundAndPayUrl: `${GATEWAY_URL}/v1/prepaid/fund-and-pay`,
        },
        {
          scheme: "kasgate-channel-v1",
          network: "kaspa:testnet-10",
          price_sompi: 50000000,
          params_url: "/v1/channels/params?slug=weather",
          open_url: "/v1/channels",
          one_step_supported: true,
        },
      ],
    };
    const parsed = parse402Challenges(resp.headers, body);
    expect(parsed.prepaidOffer?.fundAndPayUrl).toBe(`${GATEWAY_URL}/v1/prepaid/fund-and-pay`);
    expect(parsed.channelOffer?.oneStepSupported).toBe(true);
  });

  it("uses one-step POST /v1/prepaid/fund-and-pay when advertised and records spend", async () => {
    const key = KaspaAgentKey.fromHex(TEST_PRIVKEY_HEX, "testnet-10");
    const ledger = new SpendLedger(ledgerPath);
    const seenUrls: string[] = [];
    let oneStepBody: Record<string, unknown> | undefined;
    let oneStepSigHeader: string | null = null;

    const mockFetch: FetchLike = async (url, init) => {
      seenUrls.push(url);
      if (url === `${GATEWAY_URL}/p/weather`) {
        return makePrepaid402Response();
      }
      if (url === `${GATEWAY_URL}/v1/prepaid/deposits/quote`) {
        return new Response(
          JSON.stringify({
            slug: "weather",
            deposit_sompi: "60000000",
            fee_sompi: "20000000",
            credit_sompi: "40000000",
            required: {
              amount: "60000000",
              payTo: MERCHANT_ADDR,
              nonce: "cd".repeat(32),
              platformFee: { feeTo: FEE_ADDR, feeAmount: "20000000" },
            },
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/utxos")) {
        return new Response(
          JSON.stringify([
            {
              outpoint: { transactionId: "ee".repeat(32), index: 0 },
              utxoEntry: { amount: "500000000", blockDaaScore: "100", isCoinbase: false },
            },
          ]),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/info/fee-estimate")) {
        return new Response(JSON.stringify({ normalBuckets: [{ feerate: 100 }] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/transactions")) {
        return new Response(JSON.stringify({ transactionId: "ff".repeat(32) }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === `${GATEWAY_URL}/v1/prepaid/fund-and-pay`) {
        oneStepBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        const hdrs = init?.headers as Record<string, string> | undefined;
        oneStepSigHeader = hdrs?.["PAYMENT-SIGNATURE"] ?? null;
        return new Response(
          JSON.stringify({
            idempotency_key: oneStepBody.idempotency_key,
            deposit: { deposit_id: "dep-1", tx_id: "ff".repeat(32), credit_sompi: "40000000" },
            debit: {
              debit_id: "deb-1",
              nonce: oneStepBody.debit_nonce,
              amount_sompi: "10000000",
              balance_sompi: "30000000",
              status: "debited",
            },
            upstream: {
              status_code: 200,
              headers: { "content-type": "application/json" },
              body: JSON.stringify({ tempC: 27 }),
              response_sha256: "00".repeat(32),
            },
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error(`Unexpected fetch URL: ${url}`);
    };

    const client = new KasGateAgentClient({
      key,
      policy: compilePolicy({ maxPerPaymentKas: "5", dailyCapKas: "25", allowlistMode: "open", allowedSlugs: [] }),
      ledger,
      gatewayUrl: GATEWAY_URL,
      fetch: mockFetch,
    });

    const result = await fundAndPay(client, { slug: "weather", idempotencyKey: "idem-mcp-001" });
    expect(result.mode).toBe("one-step");
    expect(result.idempotencyKey).toBe("idem-mcp-001");
    expect(result.depositTxId).toBe("ff".repeat(32));
    expect(result.debitId).toBe("deb-1");
    expect(result.balanceSompi).toBe("30000000");
    expect(result.status).toBe(200);
    expect(oneStepSigHeader).toBeTruthy();
    expect(oneStepBody?.slug).toBe("weather");
    expect(oneStepBody?.path).toBe("/p/weather");
    expect(seenUrls).toContain(`${GATEWAY_URL}/v1/prepaid/fund-and-pay`);
    expect(ledger.getUsage24h().txCount).toBe(1);
    expect(ledger.getUsage24h().usedSompi).toBeGreaterThanOrEqual(60_000_000n);
  });

  it("falls back cleanly to two-step callPaidEndpoint when one-step is not advertised", async () => {
    const key = KaspaAgentKey.fromHex(TEST_PRIVKEY_HEX, "testnet-10");
    const ledger = new SpendLedger(ledgerPath);
    let callCount = 0;

    const mockFetch: FetchLike = async (url, init) => {
      if (url === `${GATEWAY_URL}/p/weather`) {
        callCount += 1;
        const hdrs = (init?.headers ?? {}) as Record<string, string>;
        if (!hdrs.Authorization) {
          return makePrepaid402Response({ fundAndPayUrl: null });
        }
        return new Response(JSON.stringify({ ok: true, fallback: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === `${GATEWAY_URL}/v1/prepaid/challenge`) {
        return new Response(
          JSON.stringify({
            nonce: "aa".repeat(32),
            message: "KasGate prepaid debit challenge",
            slug: "weather",
            method: "GET",
            path: "/p/weather",
            body_hash: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            payer_address: key.address,
            amount_sompi: "10000000",
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error(`Unexpected fetch URL: ${url}`);
    };

    const client = new KasGateAgentClient({
      key,
      policy: compilePolicy({ maxPerPaymentKas: "5", dailyCapKas: "25", allowlistMode: "open", allowedSlugs: [] }),
      ledger,
      gatewayUrl: GATEWAY_URL,
      fetch: mockFetch,
    });

    const result = await client.fundAndPay({ slug: "weather" });
    expect(result.mode).toBe("two-step-fallback");
    expect(result.status).toBe(200);
    expect(callCount).toBe(3); // 1 probe in fundAndPay + 1 probe & 1 paid call in callPaidEndpoint
  });

  it("enforces seller allowlist, per-payment cap, daily cap, and SSRF origin check", async () => {
    const key = KaspaAgentKey.fromHex(TEST_PRIVKEY_HEX, "testnet-10");
    const ledger = new SpendLedger(ledgerPath);
    let fetchCalled = false;

    // 1. Allowlist blocks BEFORE any network fetch
    const strictClient = new KasGateAgentClient({
      key,
      policy: compilePolicy({ maxPerPaymentKas: "5", dailyCapKas: "25", allowlistMode: "strict", allowedSlugs: ["other"] }),
      ledger,
      gatewayUrl: GATEWAY_URL,
      fetch: async () => {
        fetchCalled = true;
        return makePrepaid402Response();
      },
    });
    await expect(strictClient.fundAndPay({ slug: "weather" })).rejects.toThrow(PolicyError);
    expect(fetchCalled).toBe(false);

    // 2. Per-payment cap blocks deposit above cap BEFORE quote/broadcast
    const lowCapClient = new KasGateAgentClient({
      key,
      policy: compilePolicy({ maxPerPaymentKas: "0.5", dailyCapKas: "25", allowlistMode: "open", allowedSlugs: [] }),
      ledger,
      gatewayUrl: GATEWAY_URL,
      fetch: async (url) => {
        if (url === `${GATEWAY_URL}/p/weather`) return makePrepaid402Response({ minDeposit: "60000000" });
        throw new Error(`Should not reach ${url}`);
      },
    });
    await expect(lowCapClient.fundAndPay({ slug: "weather" })).rejects.toThrow(PolicyError);

    // 3. Cross-origin fundAndPayUrl is rejected (SSRF protection)
    const ssrfClient = new KasGateAgentClient({
      key,
      policy: compilePolicy({ maxPerPaymentKas: "5", dailyCapKas: "25", allowlistMode: "open", allowedSlugs: [] }),
      ledger,
      gatewayUrl: GATEWAY_URL,
      fetch: async () => makePrepaid402Response({ fundAndPayUrl: "https://evil.example.com/v1/prepaid/fund-and-pay" }),
    });
    await expect(ssrfClient.fundAndPay({ slug: "weather" })).rejects.toThrow(ProtocolError);
  });

  it("enforces agent sub-key revocation, expiry, and attaches provenance headers when active", async () => {
    const ownerKey = KaspaAgentKey.fromHex(OWNER_PRIVKEY_HEX, "testnet-10");
    const created = createAgentSubKey({
      ownerKey,
      agentKeysDir: path.join(tmpDir, "agent-keys"),
      label: "one-step-bot",
      maxPerPaymentKas: "5",
      dailyCapKas: "25",
      expiresIn: "1h",
    });
    const subKey = created.key;
    const ledger = new SpendLedger(ledgerPath);
    let capturedProvSig: string | null = null;
    let capturedProvAtt: string | null = null;

    const mockFetch: FetchLike = async (url, init) => {
      if (url === `${GATEWAY_URL}/p/weather`) return makePrepaid402Response();
      if (url === `${GATEWAY_URL}/v1/prepaid/deposits/quote`) {
        return new Response(
          JSON.stringify({
            required: {
              amount: "60000000",
              payTo: MERCHANT_ADDR,
              nonce: "cd".repeat(32),
              platformFee: { feeTo: FEE_ADDR, feeAmount: "20000000" },
            },
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/utxos")) {
        return new Response(
          JSON.stringify([
            {
              outpoint: { transactionId: "ee".repeat(32), index: 0 },
              utxoEntry: { amount: "500000000", blockDaaScore: "100", isCoinbase: false },
            },
          ]),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/info/fee-estimate")) {
        return new Response(JSON.stringify({ normalBuckets: [{ feerate: 100 }] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/transactions")) {
        return new Response(JSON.stringify({ transactionId: "ab".repeat(32) }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === `${GATEWAY_URL}/v1/prepaid/fund-and-pay`) {
        const hdrs = (init?.headers ?? {}) as Record<string, string>;
        capturedProvSig = hdrs[HEADER_AGENT_SIG] ?? null;
        capturedProvAtt = hdrs[HEADER_AGENT_ATTESTATION] ?? null;
        return new Response(
          JSON.stringify({
            idempotency_key: "idem-subkey",
            deposit: { deposit_id: "dep-1", tx_id: "ab".repeat(32), credit_sompi: "40000000" },
            debit: { debit_id: "deb-1", nonce: "aa".repeat(32), amount_sompi: "10000000", balance_sompi: "30000000", status: "debited" },
            upstream: { status_code: 200, headers: {}, body: "ok", response_sha256: "00".repeat(32) },
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error(`Unexpected fetch URL: ${url}`);
    };

    // Active sub-key succeeds and sends provenance headers
    const activeClient = new KasGateAgentClient({
      key: subKey,
      policy: compilePolicy({ maxPerPaymentKas: "5", dailyCapKas: "25", allowlistMode: "open", allowedSlugs: [] }),
      ledger,
      gatewayUrl: GATEWAY_URL,
      fetch: mockFetch,
      agentKey: {
        agentKeyId: created.agentKeyFile.agentKeyId,
        label: created.agentKeyFile.label,
        attestation: created.attestation,
        revocationListPath: revocationPath,
      },
    });
    const res = await activeClient.fundAndPay({ slug: "weather", idempotencyKey: "idem-subkey" });
    expect(res.mode).toBe("one-step");
    expect(capturedProvSig).toBeTruthy();
    expect(capturedProvAtt).toBeTruthy();

    // Revoked sub-key fails closed immediately
    await revokeAgentKey(revocationPath, created.agentKeyFile.agentKeyId);
    await expect(activeClient.fundAndPay({ slug: "weather" })).rejects.toThrow(AgentKeyRevokedError);

    // Expired sub-key fails closed immediately
    const expiredClient = new KasGateAgentClient({
      key: subKey,
      policy: compilePolicy({ maxPerPaymentKas: "5", dailyCapKas: "25", allowlistMode: "open", allowedSlugs: [] }),
      ledger,
      gatewayUrl: GATEWAY_URL,
      fetch: mockFetch,
      agentKey: {
        agentKeyId: created.agentKeyFile.agentKeyId,
        label: created.agentKeyFile.label,
        attestation: created.attestation,
        now: () => Date.now() + 7200_000,
      },
    });
    await expect(expiredClient.fundAndPay({ slug: "weather" })).rejects.toThrow(AgentKeyExpiredError);
  });

  it("serializes concurrent fundAndPay calls against the 24h daily cap", async () => {
    const key = KaspaAgentKey.fromHex(TEST_PRIVKEY_HEX, "testnet-10");
    const ledger = new SpendLedger(ledgerPath);
    let txCounter = 0;

    const mockFetch: FetchLike = async (url) => {
      if (url === `${GATEWAY_URL}/p/weather`) return makePrepaid402Response({ minDeposit: "60000000" });
      if (url === `${GATEWAY_URL}/v1/prepaid/deposits/quote`) {
        return new Response(
          JSON.stringify({
            required: {
              amount: "60000000",
              payTo: MERCHANT_ADDR,
              nonce: "cd".repeat(32),
              platformFee: { feeTo: FEE_ADDR, feeAmount: "20000000" },
            },
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/utxos")) {
        return new Response(
          JSON.stringify([
            {
              outpoint: { transactionId: "ee".repeat(32), index: 0 },
              utxoEntry: { amount: "500000000", blockDaaScore: "100", isCoinbase: false },
            },
          ]),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/info/fee-estimate")) {
        return new Response(JSON.stringify({ normalBuckets: [{ feerate: 100 }] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.endsWith("/transactions")) {
        txCounter += 1;
        return new Response(JSON.stringify({ transactionId: String(txCounter).padStart(64, "0") }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url === `${GATEWAY_URL}/v1/prepaid/fund-and-pay`) {
        return new Response(
          JSON.stringify({
            idempotency_key: "idem-conc",
            deposit: { deposit_id: "dep-1", tx_id: "01".repeat(32), credit_sompi: "40000000" },
            debit: { debit_id: "deb-1", nonce: "aa".repeat(32), amount_sompi: "10000000", balance_sompi: "30000000", status: "debited" },
            upstream: { status_code: 200, headers: {}, body: "ok", response_sha256: "00".repeat(32) },
          }),
          { status: 201, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error(`Unexpected fetch URL: ${url}`);
    };

    // Daily cap is 1.0 KAS; each deposit is 0.6 KAS + miner fee, so at most 1 of 4 concurrent calls can succeed
    const client = new KasGateAgentClient({
      key,
      policy: compilePolicy({ maxPerPaymentKas: "1", dailyCapKas: "1", allowlistMode: "open", allowedSlugs: [] }),
      ledger,
      gatewayUrl: GATEWAY_URL,
      fetch: mockFetch,
    });

    const settled = await Promise.allSettled([
      client.fundAndPay({ slug: "weather", idempotencyKey: "idem-c-1" }),
      client.fundAndPay({ slug: "weather", idempotencyKey: "idem-c-2" }),
      client.fundAndPay({ slug: "weather", idempotencyKey: "idem-c-3" }),
      client.fundAndPay({ slug: "weather", idempotencyKey: "idem-c-4" }),
    ]);

    const fulfilled = settled.filter((r) => r.status === "fulfilled");
    const rejected = settled.filter((r) => r.status === "rejected");
    expect(fulfilled.length).toBe(1);
    expect(rejected.length).toBe(3);
    expect(txCounter).toBe(1);
    expect(ledger.getUsage24h().usedSompi).toBeLessThanOrEqual(100_000_000n);
  });
});

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { KaspaAgentKey, generatePrivateKeyHex, sha256Hex } from "../src/crypto.js";
import {
  AgentKeyError,
  createAgentSubKey,
  evaluateAgentKusdtSpendCap,
  verifyAgentAttestation,
} from "../src/agent-keys.js";
import {
  EarnLedger,
  EarnLedgerError,
  EarnReceiptError,
  MAINNET_KUSDT_COVENANT_ID,
  RECEIPT_SCHEME_V2,
  buildAgentLedgerSummary,
  kusdtToUnits,
  signKasGateReceipt,
  unitsToKusdt,
  verifyAndRecordEarnedReceipt,
  verifyKasGateReceipt,
} from "../src/earn-ledger.js";
import { compilePolicy, defaultPolicy } from "../src/policy.js";
import { SpendLedger, SpendLedgerError } from "../src/storage.js";

const TN10_KUSDT_COVENANT_ID = "a1d9fd1347128011ad0036b077949d63274d5d3b8ac8351776c30c945ef2c2fb";
const TXID = "021cc1bc5bbf94404a736e308c674426eb4e0db8ccc3baa9cbdc2f103552ef04";

const tempDirs: string[] = [];
function mkTmp(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "kasgate-kusdt-test-"));
  tempDirs.push(dir);
  return dir;
}

afterEach(() => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe("MCP multi-asset kUSDT ledger and Agent Keys dailyCapKusdtUnits", () => {
  it("converts kUSDT decimal strings with exact 6-decimal BigInt math", () => {
    expect(kusdtToUnits("1.999550")).toBe(1_999_550n);
    expect(unitsToKusdt(1_999_550n)).toBe("1.999550");
    expect(unitsToKusdt(-500_000n)).toBe("-0.500000");
    expect(() => kusdtToUnits("1.1234567")).toThrow();
    expect(() => kusdtToUnits("-1.00")).toThrow();
  });

  it("verifies and records v2 kusdt_settlement receipts and rejects tampering", async () => {
    const dir = mkTmp();
    const gwKey = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const body = '{"settled":true}';
    const receipt = signKasGateReceipt(
      {
        scheme: RECEIPT_SCHEME_V2,
        network: "kaspa:testnet-10",
        endpoint_slug: "pay/merchant-1",
        key_id: gwKey.publicKeyHex,
        request_sha256: sha256Hex("POST\n/v1/pay/sessions\n"),
        response_sha256: sha256Hex(body),
        response_status: 200,
        settled_at: "2026-12-24T12:00:00.000Z",
        txid: TXID,
        kusdt_settlement: {
          covenant_id: TN10_KUSDT_COVENANT_ID,
          amount_units: 2_500_000,
          decimals: 6,
          output_index: 0,
          txid: TXID,
          network: "kaspa:testnet-10",
        },
      },
      gwKey,
    );

    const earnLedger = new EarnLedger(path.join(dir, "earn-ledger.json"));
    const recorded = await verifyAndRecordEarnedReceipt(
      receipt,
      body,
      "kaspatest:merchant1",
      gwKey.publicKeyHex,
      {
        earnLedger,
        receiptDestination: "kaspatest:merchant1",
        network: "kaspa:testnet-10",
      },
    );
    expect(recorded.asset).toBe("KUSDT");
    expect(recorded.amountUnits).toBe("2500000");
    expect(recorded.amountSompi).toBe("0");

    // Tampered amount_units fails BIP-340 verification
    const tampered = {
      ...receipt,
      kusdt_settlement: {
        ...(receipt.kusdt_settlement as Record<string, unknown>),
        amount_units: 2_500_001,
      },
    };
    expect(() =>
      verifyKasGateReceipt(tampered, {
        gatewayPubkey: gwKey.publicKeyHex,
        network: "kaspa:testnet-10",
      }),
    ).toThrow(EarnReceiptError);

    // Mainnet covenant_id rejected
    const badCov = {
      ...receipt,
      kusdt_settlement: {
        ...(receipt.kusdt_settlement as Record<string, unknown>),
        covenant_id: MAINNET_KUSDT_COVENANT_ID,
      },
    };
    expect(() =>
      verifyKasGateReceipt(badCov, {
        gatewayPubkey: gwKey.publicKeyHex,
        network: "kaspa:testnet-10",
      }),
    ).toThrow(EarnReceiptError);
  });

  it("enforces dailyCapKusdtUnits on testnet-10 and fails closed on mainnet", async () => {
    const dir = mkTmp();
    const tn10Owner = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const mainnetOwner = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "mainnet");

    // Mainnet sub-key creation with dailyCapKusdtUnits fails closed
    expect(() =>
      createAgentSubKey({
        ownerKey: mainnetOwner,
        agentKeysDir: path.join(dir, "keys-main"),
        label: "mainnet-agent",
        maxPerPaymentKas: "1",
        dailyCapKas: "10",
        dailyCapKusdtUnits: "5000000",
        expiresIn: "24h",
      }),
    ).toThrow(AgentKeyError);

    // TN10 sub-key creation with dailyCapKusdtUnits succeeds and is BIP-340 signed
    const created = createAgentSubKey({
      ownerKey: tn10Owner,
      agentKeysDir: path.join(dir, "keys-tn10"),
      label: "tn10-kusdt-agent",
      maxPerPaymentKas: "1",
      dailyCapKas: "10",
      dailyCapKusdtUnits: "5000000",
      expiresIn: "24h",
    });
    expect(created.attestation.dailyCapKusdtUnits).toBe("5000000");

    const verified = verifyAgentAttestation(created.attestation, {
      expectedOwnerPubkey: tn10Owner.publicKeyHex,
      expectedNetwork: "testnet-10",
    });
    expect(verified.valid).toBe(true);

    // Tampering dailyCapKusdtUnits breaks BIP-340 owner signature
    const tamperedAtt = { ...created.attestation, dailyCapKusdtUnits: "9000000" };
    const tamperedCheck = verifyAgentAttestation(tamperedAtt, {
      expectedOwnerPubkey: tn10Owner.publicKeyHex,
      expectedNetwork: "testnet-10",
    });
    expect(tamperedCheck.valid).toBe(false);

    // Spend cap evaluation
    const okEval = evaluateAgentKusdtSpendCap({
      attestation: created.attestation,
      amountUnits: 3_000_000n,
      usedKusdtUnits24h: 1_000_000n,
      network: "testnet-10",
    });
    expect(okEval.allowed).toBe(true);
    expect(okEval.remainingUnits).toBe(1_000_000n);

    const overEval = evaluateAgentKusdtSpendCap({
      attestation: created.attestation,
      amountUnits: 4_000_001n,
      usedKusdtUnits24h: 1_000_000n,
      network: "testnet-10",
    });
    expect(overEval.allowed).toBe(false);

    const mainnetEval = evaluateAgentKusdtSpendCap({
      attestation: created.attestation,
      amountUnits: 1_000_000n,
      usedKusdtUnits24h: 0n,
      network: "mainnet",
    });
    expect(mainnetEval.allowed).toBe(false);

    // Atomic SpendLedger dailyCapKusdtUnits enforcement + KAS/KUSDT separation
    const spendLedger = new SpendLedger(path.join(dir, "spend-ledger.json"));
    const earnLedger = new EarnLedger(path.join(dir, "earn-ledger.json"));

    spendLedger.recordSpend({
      slug: "kas-endpoint",
      amountSompi: 50_000_000n,
      rail: "x402",
      agentKeyId: created.attestation.agentKeyId,
    });

    await spendLedger.checkAndRecordKusdtSpend({
      slug: "kusdt-checkout",
      amountUnits: 3_000_000n,
      dailyCapKusdtUnits: 5_000_000n,
      network: "testnet-10",
      agentKeyId: created.attestation.agentKeyId,
    });
    await spendLedger.checkAndRecordKusdtSpend({
      slug: "kusdt-checkout",
      amountUnits: 2_000_000n,
      dailyCapKusdtUnits: 5_000_000n,
      network: "testnet-10",
      agentKeyId: created.attestation.agentKeyId,
    });
    await expect(
      spendLedger.checkAndRecordKusdtSpend({
        slug: "kusdt-checkout",
        amountUnits: 1n,
        dailyCapKusdtUnits: 5_000_000n,
        network: "testnet-10",
        agentKeyId: created.attestation.agentKeyId,
      }),
    ).rejects.toThrow(SpendLedgerError);

    // Mainnet kUSDT spend always fails closed
    await expect(
      spendLedger.checkAndRecordKusdtSpend({
        slug: "kusdt-checkout",
        amountUnits: 1_000_000n,
        dailyCapKusdtUnits: 5_000_000n,
        network: "mainnet",
        agentKeyId: created.attestation.agentKeyId,
      }),
    ).rejects.toThrow(SpendLedgerError);

    // KAS sompi usage is strictly isolated from kUSDT units
    expect(spendLedger.getUsage24h({ agentKeyId: created.attestation.agentKeyId }).usedSompi).toBe(50_000_000n);
    expect(spendLedger.getKusdtUsage24h({ agentKeyId: created.attestation.agentKeyId }).usedKusdtUnits).toBe(5_000_000n);

    const summary = buildAgentLedgerSummary({
      spendLedger,
      earnLedger,
      policy: compilePolicy(defaultPolicy()),
      mode: "treasury-wallet",
      activeAgentKey: null,
    });
    expect(summary.spendTotalSompi).toBe("50000000");
    expect(summary.spendTotalKusdtUnits).toBe("5000000");
    expect(summary.spendTotalKusdt).toBe("5.000000");
  });
});

describe("Round 2 red-team regressions", () => {
  const NON_BIGINT: Array<[string, unknown]> = [
    ["Infinity", Infinity],
    ["-Infinity", -Infinity],
    ["NaN", NaN],
    ["number", 100],
    ["string", "100"],
    ["null", null],
    ["undefined", undefined],
    ["object", {}],
  ];

  it("kusdtToUnits rejects non-dot separators with EarnLedgerError (never SyntaxError)", () => {
    for (const bad of ["1a5", "1_5", "1e5", "1-5", "1 5", "1x5", "1,5"]) {
      let caught: unknown;
      try {
        kusdtToUnits(bad);
      } catch (err) {
        caught = err;
      }
      expect(caught, bad).toBeInstanceOf(EarnLedgerError);
      expect(caught, bad).not.toBeInstanceOf(SyntaxError);
    }
    expect(kusdtToUnits("1.5")).toBe(1_500_000n);
    expect(kusdtToUnits("15")).toBe(15_000_000n);
  });

  it("checkAndRecordKusdtSpend fails closed on non-bigint amountUnits / dailyCapKusdtUnits", async () => {
    const ledger = new SpendLedger(path.join(mkTmp(), "spend-ledger.json"));
    for (const [label, bad] of NON_BIGINT) {
      await expect(
        ledger.checkAndRecordKusdtSpend({
          slug: "kusdt-checkout",
          amountUnits: 1_000_000n,
          dailyCapKusdtUnits: bad as bigint,
          network: "testnet-10",
        }),
        "cap " + label,
      ).rejects.toThrow(SpendLedgerError);
      await expect(
        ledger.checkAndRecordKusdtSpend({
          slug: "kusdt-checkout",
          amountUnits: bad as bigint,
          dailyCapKusdtUnits: 5_000_000n,
          network: "testnet-10",
        }),
        "amount " + label,
      ).rejects.toThrow(SpendLedgerError);
    }
    expect(ledger.getKusdtUsage24h().usedKusdtUnits).toBe(0n);
    await ledger.checkAndRecordKusdtSpend({
      slug: "kusdt-checkout",
      amountUnits: 1_000_000n,
      dailyCapKusdtUnits: 5_000_000n,
      network: "testnet-10",
    });
    expect(ledger.getKusdtUsage24h().usedKusdtUnits).toBe(1_000_000n);
  });

  it("evaluateAgentKusdtSpendCap fails closed on non-bigint runtime values", () => {
    const dir = mkTmp();
    const owner = KaspaAgentKey.fromHex(generatePrivateKeyHex(), "testnet-10");
    const created = createAgentSubKey({
      ownerKey: owner,
      agentKeysDir: path.join(dir, "keys"),
      label: "tn10-kusdt-agent-r2",
      maxPerPaymentKas: "1",
      dailyCapKas: "10",
      dailyCapKusdtUnits: "5000000",
      expiresIn: "24h",
    });
    const base = { attestation: created.attestation, amountUnits: 1_000_000n, usedKusdtUnits24h: 0n, network: "testnet-10" as const };
    expect(evaluateAgentKusdtSpendCap(base).allowed).toBe(true);
    for (const [label, bad] of NON_BIGINT) {
      const amount = evaluateAgentKusdtSpendCap({ ...base, amountUnits: bad as bigint });
      expect(amount.allowed, "amount " + label).toBe(false);
      const used = evaluateAgentKusdtSpendCap({ ...base, usedKusdtUnits24h: bad as bigint });
      expect(used.allowed, "used " + label).toBe(false);
      if (label !== "string") {
        const cap = evaluateAgentKusdtSpendCap({
          ...base,
          attestation: { ...created.attestation, dailyCapKusdtUnits: bad as string },
        });
        expect(cap.allowed, "cap " + label).toBe(false);
      }
    }
    // A numeric-string cap (the signed attestation encoding) still works; a non-numeric string cap does not.
    expect(() =>
      evaluateAgentKusdtSpendCap({
        ...base,
        attestation: { ...created.attestation, dailyCapKusdtUnits: "Infinity" },
      }),
    ).toThrow(AgentKeyError);
  });
});

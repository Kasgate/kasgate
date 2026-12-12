/**
 * Wave 4C PR-4C-3: payAtomicTwoOutput, the JS buyer SDK's atomic 2-output Kaspa L1 payment for KasGate Pay
 * stablecoin settlements (Output 1 = exact swap input to the deposit, Output 2 = exact protocol fee to the treasury,
 * change last). Validation runs everywhere; the signing tests need the official kaspa-wasm 2.1.0 (KASPA_WASM_PATH),
 * skip locally without it and fail on GitHub Actions. Offline: fake UTXO providers and submitters, no node.
 */
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  AtomicUtxoLedger,
  BudgetExceededError,
  BuyerKey,
  ConfigurationError,
  DustChangeError,
  InsufficientFundsError,
  KasGateClient,
  MAX_U64_SOMPI,
  NetworkFeeTooHighError,
  PriceCapExceededError,
  RpcError,
  TransactionBuildError,
  broadcastAtomicTwoOutput,
  buildAtomicTwoOutputTransaction,
  decodeKaspaAddress,
  payAtomicTwoOutput,
  scriptForAddress,
  scriptForKaspaAddress,
  strictSompi,
  validateAtomicTwoOutput,
  verifyAtomicLayout,
  type AtomicTwoOutputParams,
  type BuiltAtomicTwoOutput,
  type KaspaWasm,
  type UtxoEntry,
} from "../src/index.js";
import { p2shAddress } from "../src/channel-script.js";
import { scrubRpcError } from "../src/kaspa.js";
import { jsonResponse, receiptHeader, requiredHeader } from "./helpers.js";

const wasmPath = process.env.KASPA_WASM_PATH?.trim();
const onCI = process.env.GITHUB_ACTIONS === "true";

const KAS = 100_000_000n;
const PAYER_KEY = "11".repeat(32);
const payer = BuyerKey.fromHex(PAYER_KEY);
const deposit = BuyerKey.fromHex("0d".repeat(32)).address;
const treasury = BuyerKey.fromHex("33".repeat(32)).address;
const payerMain = BuyerKey.fromHex(PAYER_KEY, "kaspa:");
const depositMain = BuyerKey.fromHex("0d".repeat(32), "kaspa:").address;
const treasuryMain = BuyerKey.fromHex("33".repeat(32), "kaspa:").address;
const SWAP = 8_040_201_006n; // odd, non-round: nothing may round it
const FEE = 120_603_016n;
const TN10 = "kaspa:testnet-10";
const MAINNET = "kaspa:mainnet";

function params(overrides: Partial<Record<keyof AtomicTwoOutputParams, unknown>> = {}): AtomicTwoOutputParams {
  return {
    depositAddress: deposit,
    swapInputSompi: SWAP,
    treasuryAddress: treasury,
    protocolFeeSompi: FEE,
    ...overrides,
  } as AtomicTwoOutputParams;
}

function utxo(index: number, amount: bigint, key: BuyerKey = payer): UtxoEntry {
  return {
    outpoint: { transactionId: "aa".repeat(31) + index.toString(16).padStart(2, "0"), index: 0 },
    amount,
    scriptPublicKey: { version: 0, script: key.script },
    address: key.address,
    blockDaaScore: 1000n,
    isCoinbase: false,
  };
}

const flipLast = (address: string): string => address.slice(0, -1) + (address.endsWith("q") ? "p" : "q");

// ---------------------------------------------------------------- fail-closed validation (no WASM needed)

describe("atomic 2-output validation", () => {
  const badAmounts: unknown[] = [
    0, -1, 0n, -1n, -SWAP, 1.5, 20_000_000.5, Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY,
    true, false, "20000000", null, undefined, {}, [20_000_000], 2 ** 53, Number.MAX_SAFE_INTEGER + 2,
    MAX_U64_SOMPI + 1n, 2n ** 80n,
  ];
  for (const field of ["swapInputSompi", "protocolFeeSompi"] as const) {
    for (const bad of badAmounts) {
      it(`${field} rejects ${typeof bad === "bigint" ? `${bad}n` : JSON.stringify(bad) ?? String(bad)}`, () => {
        expect(() => validateAtomicTwoOutput(params({ [field]: bad }), { network: TN10, payerAddress: payer.address })).toThrow(
          ConfigurationError,
        );
      });
    }
  }

  it("accepts positive safe-integer numbers and bigints and normalises to bigint", () => {
    expect(strictSompi(20_000_000, "x")).toBe(20_000_000n);
    expect(strictSompi(Number.MAX_SAFE_INTEGER, "x")).toBe(BigInt(Number.MAX_SAFE_INTEGER));
    expect(strictSompi(MAX_U64_SOMPI, "x")).toBe(MAX_U64_SOMPI);
    const plan = validateAtomicTwoOutput(params({ swapInputSompi: 8_040_201_007, protocolFeeSompi: 120_603_017 }));
    expect(plan).toEqual({
      network: TN10,
      depositAddress: deposit,
      swapInputSompi: 8_040_201_007n,
      treasuryAddress: treasury,
      protocolFeeSompi: 120_603_017n,
    });
  });

  it("refuses a u64 sum overflow, amounts below the output floor and totals above maxTotalSompi", () => {
    expect(() => validateAtomicTwoOutput(params({ swapInputSompi: MAX_U64_SOMPI }))).toThrow(ConfigurationError);
    expect(validateAtomicTwoOutput(params({ swapInputSompi: MAX_U64_SOMPI - FEE })).swapInputSompi).toBe(MAX_U64_SOMPI - FEE);
    expect(() => validateAtomicTwoOutput(params({ swapInputSompi: 19_999_999n }))).toThrow(TransactionBuildError);
    expect(() => validateAtomicTwoOutput(params({ protocolFeeSompi: 19_999_999n }))).toThrow(TransactionBuildError);
    expect(validateAtomicTwoOutput(params({ swapInputSompi: 1n, protocolFeeSompi: 1n, minOutputSompi: 1n })).swapInputSompi).toBe(1n);
    expect(() => validateAtomicTwoOutput(params({ maxTotalSompi: SWAP + FEE - 1n }))).toThrow(TransactionBuildError);
    expect(validateAtomicTwoOutput(params({ maxTotalSompi: SWAP + FEE })).protocolFeeSompi).toBe(FEE);
    for (const bad of [0, 0n, true, 1.5, "1"]) {
      expect(() => validateAtomicTwoOutput(params({ maxTotalSompi: bad }))).toThrow(ConfigurationError);
      expect(() => validateAtomicTwoOutput(params({ minOutputSompi: bad }))).toThrow(ConfigurationError);
    }
    expect(() => validateAtomicTwoOutput(params({ payload: "kasgate" }))).toThrow(ConfigurationError);
  });

  const badAddresses: unknown[] = [
    "", "   ", null, undefined, 123, ` ${deposit}`, `${deposit} `, `${deposit}\n`, `${deposit.slice(0, 20)} ${deposit.slice(20)}`,
    deposit.toUpperCase(), deposit.slice(0, 12) + deposit.slice(12).toUpperCase(), depositMain,
    deposit.split(":")[1], `bitcoin:${deposit.split(":")[1]}`, flipLast(deposit), deposit.slice(0, -1),
    `${deposit.slice(0, -1)}b`, "kaspatest:", "kaspatest:qqqqqqqq",
  ];
  for (const field of ["depositAddress", "treasuryAddress"] as const) {
    badAddresses.forEach((bad, i) => {
      it(`${field} rejects bad address #${i}`, () => {
        expect(() => validateAtomicTwoOutput(params({ [field]: bad }), { network: TN10 })).toThrow(ConfigurationError);
      });
    });
  }

  it("enforces the active network prefix both ways (kaspatest: on testnet-10, kaspa: on mainnet)", () => {
    const main = { depositAddress: depositMain, treasuryAddress: treasuryMain };
    expect(validateAtomicTwoOutput(params(main), { network: MAINNET }).network).toBe(MAINNET);
    for (const mix of [{ depositAddress: deposit }, { treasuryAddress: treasury }, { depositAddress: deposit, treasuryAddress: treasury }]) {
      expect(() => validateAtomicTwoOutput(params({ ...main, ...mix }), { network: MAINNET })).toThrow(ConfigurationError);
    }
    expect(() => validateAtomicTwoOutput(params(main), { network: TN10 })).toThrow(ConfigurationError);
    for (const network of ["kaspa:testnet-11", "testnet-10", "mainnet", "", "kaspa:devnet"]) {
      expect(() => validateAtomicTwoOutput(params(), { network })).toThrow(ConfigurationError);
    }
  });

  it("requires deposit, treasury and the buyer's own address to all differ", () => {
    expect(() => validateAtomicTwoOutput(params({ treasuryAddress: deposit }))).toThrow(/differ/);
    expect(() => validateAtomicTwoOutput(params({ depositAddress: payer.address }), { payerAddress: payer.address })).toThrow(/buyer/);
    expect(() => validateAtomicTwoOutput(params({ treasuryAddress: payer.address }), { payerAddress: payer.address })).toThrow(/buyer/);
  });

  it("decodes P2PK and P2SH addresses strictly and derives their scripts", () => {
    expect(scriptForKaspaAddress(deposit)).toBe(scriptForAddress(deposit));
    const p2sh = p2shAddress(new Uint8Array([0x51]));
    expect(decodeKaspaAddress(p2sh).version).toBe(8);
    expect(scriptForKaspaAddress(p2sh)).toMatch(/^aa20[0-9a-f]{64}87$/);
    expect(validateAtomicTwoOutput(params({ depositAddress: p2sh })).depositAddress).toBe(p2sh);
    for (const bad of [flipLast(deposit), deposit.toUpperCase(), "kaspa", "kaspadev:" + deposit.split(":")[1]]) {
      expect(() => decodeKaspaAddress(bad)).toThrow(ConfigurationError);
    }
  });
});

// ---------------------------------------------------------------- built-layout re-verification (no WASM needed)

describe("verifyAtomicLayout detects tampered outputs", () => {
  const out = (value: bigint, address: string): { value: string; scriptPublicKey: string; covenant?: unknown } => ({ value: value.toString(), scriptPublicKey: `0000${scriptForKaspaAddress(address)}` });
  const tx = { outputs: [out(SWAP, deposit), out(FEE, treasury), out(40n * KAS, payer.address)], payload: "", version: 0, gas: "0" };
  const expected = { depositAddress: deposit, swapInputSompi: SWAP, treasuryAddress: treasury, protocolFeeSompi: FEE, payerAddress: payer.address };

  it("accepts the exact layout", () => {
    expect(() => verifyAtomicLayout(tx, expected)).not.toThrow();
  });

  const tampered: Array<[string, typeof tx]> = [
    ["Output 1 short by 1 sompi", { ...tx, outputs: [out(SWAP - 1n, deposit), out(FEE, treasury)] }],
    ["Output 2 short by 1 sompi", { ...tx, outputs: [out(SWAP, deposit), out(FEE - 1n, treasury)] }],
    ["fee omitted (one combined output)", { ...tx, outputs: [out(SWAP + FEE, deposit)] }],
    ["fee merged into Output 1", { ...tx, outputs: [out(SWAP + FEE, deposit), out(40n * KAS, payer.address)] }],
    ["swapped outputs", { ...tx, outputs: [out(FEE, treasury), out(SWAP, deposit)] }],
    ["swapped amounts", { ...tx, outputs: [out(FEE, deposit), out(SWAP, treasury)] }],
    ["swapped addresses", { ...tx, outputs: [out(SWAP, treasury), out(FEE, deposit)] }],
    ["treasury paid as deposit", { ...tx, outputs: [out(SWAP, treasury), out(FEE, treasury)] }],
    ["change to someone else", { ...tx, outputs: [out(SWAP, deposit), out(FEE, treasury), out(40n * KAS, deposit)] }],
    ["dust change", { ...tx, outputs: [out(SWAP, deposit), out(FEE, treasury), out(1n, payer.address)] }],
    ["unexpected payload", { ...tx, payload: "00" }],
    ["four outputs", { ...tx, outputs: [...tx.outputs, out(1n * KAS, payer.address)] }],
    ["non-native version", { ...tx, version: 1 }],
    ["covenant-bound Output 1", { ...tx, outputs: [{ ...out(SWAP, deposit), covenant: { id: "00" } }, out(FEE, treasury)] }],
  ];
  for (const [name, bad] of tampered) {
    it(`rejects: ${name}`, () => {
      expect(() => verifyAtomicLayout(bad, expected)).toThrow(TransactionBuildError);
    });
  }
});

// ---------------------------------------------------------------- the helper validates before touching anything

describe("payAtomicTwoOutput / KasGateClient.payAtomicTwoOutput refuse before fetching, signing or broadcasting", () => {
  const spies = () => {
    const calls = { utxos: 0, submits: 0 };
    return {
      calls,
      utxoProvider: async () => {
        calls.utxos += 1;
        return [utxo(0, 100n * KAS)];
      },
      submit: async () => {
        calls.submits += 1;
        return "00".repeat(32);
      },
    };
  };
  const bad: Array<Partial<Record<keyof AtomicTwoOutputParams | "network", unknown>>> = [
    { swapInputSompi: 0n },
    { protocolFeeSompi: 1.5 },
    { swapInputSompi: "8040201006" },
    { depositAddress: treasury },
    { treasuryAddress: treasuryMain },
    { depositAddress: ` ${deposit}` },
    { depositAddress: payer.address },
    { maxTotalSompi: 1n },
    { network: "kaspa:simnet" },
  ];
  bad.forEach((overrides, i) => {
    it(`top-level helper refuses case #${i}`, async () => {
      const s = spies();
      await expect(
        payAtomicTwoOutput({ ...params(overrides), privateKeyHex: PAYER_KEY, utxoProvider: s.utxoProvider, submit: s.submit, ...(overrides.network !== undefined ? { network: overrides.network as string } : {}) }),
      ).rejects.toSatisfy((e) => e instanceof ConfigurationError || e instanceof TransactionBuildError);
      expect(s.calls).toEqual({ utxos: 0, submits: 0 });
    });
  });

  it("refuses a key on another network and a missing key", async () => {
    const s = spies();
    await expect(payAtomicTwoOutput({ ...params(), key: payerMain, network: TN10, utxoProvider: s.utxoProvider, submit: s.submit })).rejects.toThrow(ConfigurationError);
    await expect(payAtomicTwoOutput({ ...params(), utxoProvider: s.utxoProvider, submit: s.submit })).rejects.toThrow(ConfigurationError);
    expect(s.calls).toEqual({ utxos: 0, submits: 0 });
  });

  it("the client validates first and needs an explicit submit with a custom utxoProvider", async () => {
    const s = spies();
    const client = new KasGateClient(PAYER_KEY, { utxoProvider: s.utxoProvider });
    await expect(client.payAtomicTwoOutput(params())).rejects.toThrow(/submit/);
    await expect(client.payAtomicTwoOutput({ ...params({ swapInputSompi: -1n }), submit: s.submit })).rejects.toThrow(ConfigurationError);
    await expect(client.payAtomicTwoOutput({ ...params({ depositAddress: depositMain }), submit: s.submit })).rejects.toThrow(ConfigurationError);
    expect(s.calls).toEqual({ utxos: 0, submits: 0 });
  });
});


describe("N4: node errors never carry the (keyed) RPC URL", () => {
  const url = "wss://node.example/ws?apikey=SECRET123";
  it("scrubRpcError removes the configured URL and any other ws/http(s) URL", () => {
    for (const cause of [new Error(`connect to ${url} failed`), `connect to ${url} failed`, new Error("GET https://other.example/x?token=SECRET123 refused")]) {
      const text = scrubRpcError(cause, url);
      expect(text).not.toContain("SECRET123");
      expect(text).toContain("<rpc-url>");
    }
    expect(scrubRpcError(new Error("x".repeat(1_000)), url)).toHaveLength(303);
  });
});

// ---------------------------------------------------------------- M1: the client's budget and price cap apply

describe("KasGateClient.payAtomicTwoOutput enforces maxPriceSompi and sessionBudgetSompi", () => {
  const BIG_SWAP = 5_075_000_000n; // 50.75 KAS
  const BIG_FEE = 76_125_000n;
  const spy = () => {
    const calls = { utxos: 0, submits: 0 };
    return {
      calls,
      utxoProvider: async () => {
        calls.utxos += 1;
        return [utxo(0, 1_000n * KAS)];
      },
      submit: async () => {
        calls.submits += 1;
        return "00".repeat(32);
      },
    };
  };

  it("a 0.5 KAS session budget with a 0.5 KAS maxPriceSompi rejects a 50.75 KAS atomic call, touching nothing", async () => {
    const s = spy();
    const client = new KasGateClient(PAYER_KEY, {
      maxPriceSompi: KAS / 2n,
      sessionBudgetSompi: KAS / 2n,
      utxoProvider: s.utxoProvider,
    });
    await expect(
      client.payAtomicTwoOutput({ ...params({ swapInputSompi: BIG_SWAP, protocolFeeSompi: BIG_FEE }), submit: s.submit }),
    ).rejects.toBeInstanceOf(PriceCapExceededError);
    expect(s.calls).toEqual({ utxos: 0, submits: 0 });
    expect(client.budgetSnapshot()).toMatchObject({ spentSompi: 0n, reservedSompi: 0n, remainingSompi: KAS / 2n });
  });

  it("maxPriceSompi applies even without a session budget", async () => {
    const s = spy();
    const client = new KasGateClient(PAYER_KEY, { maxPriceSompi: KAS, utxoProvider: s.utxoProvider });
    await expect(
      client.payAtomicTwoOutput({ ...params({ swapInputSompi: BIG_SWAP, protocolFeeSompi: BIG_FEE }), submit: s.submit }),
    ).rejects.toBeInstanceOf(PriceCapExceededError);
    expect(s.calls).toEqual({ utxos: 0, submits: 0 });
    expect(client.budgetSnapshot()).toBeNull();
  });

  it("the remaining session budget applies even when the call is below maxPriceSompi", async () => {
    const s = spy();
    const client = new KasGateClient(PAYER_KEY, {
      maxPriceSompi: 100n * KAS,
      sessionBudgetSompi: 10n * KAS,
      utxoProvider: s.utxoProvider,
    });
    await expect(
      client.payAtomicTwoOutput({ ...params({ swapInputSompi: BIG_SWAP, protocolFeeSompi: BIG_FEE }), submit: s.submit }),
    ).rejects.toBeInstanceOf(BudgetExceededError);
    expect(s.calls).toEqual({ utxos: 0, submits: 0 });
    expect(client.budgetSnapshot()).toMatchObject({ spentSompi: 0n, reservedSompi: 0n, remainingSompi: 10n * KAS });
  });
});


// ---------------------------------------------------------------- signing with the official Kaspa WASM SDK

function loadWasm(): KaspaWasm {
  if (wasmPath === undefined || wasmPath === "") throw new Error("KASPA_WASM_PATH is not set");
  return createRequire(import.meta.url)(resolve(wasmPath, "kaspa.js")) as KaspaWasm;
}

interface SafeJson {
  id: string;
  inputs: Array<{ transactionId: string; index: number; signatureScript: string }>;
  outputs: Array<{ value: string; scriptPublicKey: string }>;
  payload: string;
}
const parse = (built: BuiltAtomicTwoOutput): SafeJson => JSON.parse(built.serializedTx) as SafeJson;

describe.skipIf(wasmPath === undefined && !onCI)("atomic 2-output signing (kaspa-wasm 2.1.0)", () => {
  if (onCI && (wasmPath === undefined || wasmPath === "")) {
    throw new Error("CI must set KASPA_WASM_PATH to the official kaspa-wasm32-sdk v2.1.0 nodejs/kaspa folder");
  }
  const kaspa = (): KaspaWasm => loadWasm();
  const build = (amounts: bigint[], overrides: Record<string, unknown> = {}, key: BuyerKey = payer) =>
    buildAtomicTwoOutputTransaction(kaspa(), key, {
      ...params(),
      utxos: amounts.map((amount, i) => utxo(i, amount, key)),
      network: TN10,
      ...overrides,
    } as AtomicTwoOutputParams & { utxos: UtxoEntry[]; network: string });

  it("builds ONE signed transaction: exact Output 1, exact Output 2, change last, inputs balance to the sompi", async () => {
    const built = await build([100n * KAS]);
    const tx = parse(built);
    expect(tx.outputs).toHaveLength(3);
    expect(tx.outputs[0]).toEqual({ value: SWAP.toString(), scriptPublicKey: `0000${scriptForAddress(deposit)}`, covenant: null });
    expect(tx.outputs[1]).toEqual({ value: FEE.toString(), scriptPublicKey: `0000${scriptForAddress(treasury)}`, covenant: null });
    expect(tx.outputs[2]?.scriptPublicKey).toBe(`0000${payer.script}`);
    expect(BigInt(tx.outputs[2]?.value ?? "0")).toBe(built.changeSompi);
    expect(built.changeSompi).toBeGreaterThanOrEqual(30_000_000n);
    expect(100n * KAS).toBe(SWAP + FEE + built.changeSompi + built.networkFeeSompi);
    expect(built.networkFeeSompi > 0n && built.networkFeeSompi <= 5_000_000n).toBe(true);
    expect(built.totalBuyerSompi).toBe(SWAP + FEE);
    expect(built.txId).toBe(tx.id);
    expect(built.spentOutpoints).toEqual([{ transactionId: "aa".repeat(31) + "00", index: 0 }]);
    expect(tx.payload).toBe("");
    expect(tx.inputs.every((input) => input.signatureScript.length > 0)).toBe(true);
  });

  for (const [swap, fee] of [
    [SWAP + 1n, FEE + 1n],
    [30_000_000n, 20_000_000n],
    [123_456_789_012n, 1_851_851_836n],
    [5n * KAS + 7n, 20_000_001n],
  ] as const) {
    it(`preserves the exact split ${swap}/${fee} (no rounding)`, async () => {
      const built = await build([swap + fee + 10n * KAS], { swapInputSompi: swap, protocolFeeSompi: fee });
      const tx = parse(built);
      expect([BigInt(tx.outputs[0]?.value ?? "0"), BigInt(tx.outputs[1]?.value ?? "0")]).toEqual([swap, fee]);
      expect(swap + fee + 10n * KAS).toBe(swap + fee + built.changeSompi + built.networkFeeSompi);
    });
  }

  it("accepts safe-integer numbers and builds the same transaction as bigints", async () => {
    const a = await build([100n * KAS]);
    const b = await build([100n * KAS], { swapInputSompi: Number(SWAP), protocolFeeSompi: Number(FEE) });
    expect(b.txId).toBe(a.txId);
  });

  it("builds on kaspa:mainnet with kaspa: prefixes", async () => {
    const built = await build([100n * KAS], { network: MAINNET, depositAddress: depositMain, treasuryAddress: treasuryMain }, payerMain);
    const tx = parse(built);
    expect(built.payerAddress.startsWith("kaspa:")).toBe(true);
    expect(tx.outputs[0]?.scriptPublicKey).toBe(`0000${scriptForAddress(depositMain)}`);
    expect(tx.outputs[1]?.scriptPublicKey).toBe(`0000${scriptForAddress(treasuryMain)}`);
    await expect(build([100n * KAS], { network: MAINNET, depositAddress: depositMain, treasuryAddress: treasuryMain })).rejects.toThrow(
      ConfigurationError,
    ); // a testnet key on mainnet
  });

  it("binds an optional payload", async () => {
    const payload = new TextEncoder().encode("kasgate:swap:v1:test");
    const built = await build([100n * KAS], { payload });
    expect(parse(built).payload).toBe(Buffer.from(payload).toString("hex"));
  });

  it("small change adds an input or fails; it is never donated to the miner", async () => {
    const small = SWAP + FEE + 1_000_000n;
    await expect(build([small])).rejects.toThrow(DustChangeError);
    const built = await build([small, 1n * KAS]);
    expect(parse(built).inputs).toHaveLength(2);
    expect(built.changeSompi).toBeGreaterThanOrEqual(30_000_000n);
    expect(small + 1n * KAS).toBe(SWAP + FEE + built.changeSompi + built.networkFeeSompi);
  });

  it("fails closed on insufficient funds, foreign UTXOs and a network fee above the cap", async () => {
    await expect(build([SWAP])).rejects.toThrow(InsufficientFundsError);
    await expect(build([])).rejects.toThrow(InsufficientFundsError);
    await expect(build([], { utxos: [{ ...utxo(0, 100n * KAS), address: deposit }] })).rejects.toThrow(TransactionBuildError);
    await expect(build([100n * KAS], { maxNetworkFeeSompi: 1n })).rejects.toThrow(NetworkFeeTooHighError);
  });

  it("payAtomicTwoOutput fetches, signs and broadcasts exactly one transaction; a wrong reported txid fails closed", async () => {
    const sent: string[] = [];
    const fetched: string[] = [];
    const built = await payAtomicTwoOutput({
      ...params(),
      privateKeyHex: PAYER_KEY,
      kaspa: kaspa(),
      utxoProvider: async (address) => {
        fetched.push(address);
        return [utxo(0, 100n * KAS)];
      },
      submit: async (serialized) => {
        sent.push(serialized);
        return (JSON.parse(serialized) as SafeJson).id;
      },
    });
    expect(fetched).toEqual([payer.address]);
    expect(sent).toEqual([built.serializedTx]);
    await expect(broadcastAtomicTwoOutput(built, async () => "ff".repeat(32))).rejects.toThrow(RpcError);
  });

  it("the client chains change into its next atomic payment and quarantines inputs on an unknown broadcast", async () => {
    let fail = true;
    const sent: SafeJson[] = [];
    const client = new KasGateClient(PAYER_KEY, {
      kaspa: kaspa(),
      maxPriceSompi: 1_000n * KAS,
      utxoProvider: async () => [utxo(0, 200n * KAS), utxo(1, 200n * KAS)],
    });
    const submit = async (serialized: string): Promise<string> => {
      const tx = JSON.parse(serialized) as SafeJson;
      sent.push(tx);
      if (fail) throw new RpcError("connection reset");
      return tx.id;
    };
    await expect(client.payAtomicTwoOutput({ ...params(), submit })).rejects.toThrow(RpcError);
    const firstInputs = new Set(sent[0]?.inputs.map((input) => `${input.transactionId}:${input.index}`));
    fail = false;
    const second = await client.payAtomicTwoOutput({ ...params(), submit });
    expect(second.spentOutpoints.some((o) => firstInputs.has(`${o.transactionId}:${o.index}`))).toBe(false);
    const third = await client.payAtomicTwoOutput({ ...params({ swapInputSompi: SWAP + 1n, protocolFeeSompi: FEE + 1n }), submit });
    expect(third.spentOutpoints).toEqual([{ transactionId: second.txId, index: 2 }]);
    const tx = parse(third);
    expect([BigInt(tx.outputs[0]?.value ?? "0"), BigInt(tx.outputs[1]?.value ?? "0")]).toEqual([SWAP + 1n, FEE + 1n]);
  });

  it("AtomicUtxoLedger expires quarantined inputs and change after its TTL", async () => {
    let now = 0;
    const ledger = new AtomicUtxoLedger(1_000, () => now);
    const built = await build([100n * KAS]);
    ledger.markSpent(built, payer);
    const confirmed = [utxo(0, 100n * KAS)];
    expect(ledger.available(confirmed).map((e) => e.outpoint)).toEqual([{ transactionId: built.txId, index: 2 }]);
    now = 1_001;
    expect(ledger.available(confirmed)).toEqual(confirmed);
  });

  it("M1: a successful atomic call commits SWAP + FEE to the session budget", async () => {
    const client = new KasGateClient(PAYER_KEY, {
      kaspa: kaspa(),
      maxPriceSompi: 100n * KAS,
      sessionBudgetSompi: 150n * KAS,
      utxoProvider: async () => [utxo(0, 300n * KAS)],
    });
    const before = client.budgetSnapshot();
    expect(before).toMatchObject({ spentSompi: 0n, remainingSompi: 150n * KAS });
    const built = await client.payAtomicTwoOutput({ ...params(), submit: async (s) => (JSON.parse(s) as SafeJson).id });
    expect(built.totalBuyerSompi).toBe(SWAP + FEE);
    expect(client.budgetSnapshot()).toMatchObject({
      spentSompi: SWAP + FEE,
      reservedSompi: 0n,
      remainingSompi: 150n * KAS - SWAP - FEE,
    });
  });

  it("M1: a failed broadcast (or build) releases the reservation and leaves the budget untouched", async () => {
    let fundsMode = false;
    const client = new KasGateClient(PAYER_KEY, {
      kaspa: kaspa(),
      maxPriceSompi: 100n * KAS,
      sessionBudgetSompi: 150n * KAS,
      utxoProvider: async () => (fundsMode ? [utxo(5, 1n * KAS)] : [utxo(0, 300n * KAS), utxo(1, 300n * KAS)]), // each failed broadcast quarantines its inputs
    });
    const untouched = { spentSompi: 0n, reservedSompi: 0n, remainingSompi: 150n * KAS };
    await expect(
      client.payAtomicTwoOutput({
        ...params(),
        submit: async () => {
          throw new RpcError("connection reset");
        },
      }),
    ).rejects.toThrow(RpcError);
    expect(client.budgetSnapshot()).toMatchObject(untouched);
    await expect(client.payAtomicTwoOutput({ ...params(), submit: async () => "ff".repeat(32) })).rejects.toThrow(RpcError); // wrong txid
    expect(client.budgetSnapshot()).toMatchObject(untouched);
    fundsMode = true;
    await expect(client.payAtomicTwoOutput({ ...params(), submit: async (s) => (JSON.parse(s) as SafeJson).id })).rejects.toThrow(
      InsufficientFundsError,
    );
    expect(client.budgetSnapshot()).toMatchObject(untouched);
  });

  it("L2: back-to-back 402 + atomic (and atomic + 402) calls never double-select a UTXO", async () => {
    const confirmed = [utxo(0, 200n * KAS), utxo(1, 200n * KAS)]; // the node's confirmed set lags: always the same two
    const key = (o: { transactionId: string; index: number }): string => `${o.transactionId}:${o.index}`;
    const paidInputs: string[][] = [];
    const makeClient = () =>
      new KasGateClient(PAYER_KEY, {
        kaspa: kaspa(),
        useFreeTrials: false,
        unavailableRetryDelayMs: 0,
        maxPriceSompi: 1_000n * KAS,
        utxoProvider: async () => confirmed,
        fetch: (async (_input: unknown, init?: RequestInit) => {
          const signature = new Headers(init?.headers).get("PAYMENT-SIGNATURE");
          if (signature === null) {
            return jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": requiredHeader() });
          }
          const sig = JSON.parse(Buffer.from(signature, "base64").toString("utf8")) as { txId: string; rawTx: string };
          const raw = JSON.parse(sig.rawTx) as { inputs: Array<{ previousOutpoint: { transactionId: string; index: number } }> };
          paidInputs.push(raw.inputs.map((input) => key(input.previousOutpoint)));
          return jsonResponse(200, { ok: true }, { "PAYMENT-RESPONSE": receiptHeader(sig.txId) });
        }) as unknown as typeof fetch,
      });
    const submit = async (s: string): Promise<string> => (JSON.parse(s) as SafeJson).id;

    // 402 first, then atomic
    const a = makeClient();
    expect((await a.get("https://gateway.test/p/demo")).status).toBe(200);
    const atomic = await a.payAtomicTwoOutput({ ...params(), submit });
    const first402 = paidInputs[0] ?? [];
    expect(first402.length).toBeGreaterThan(0);
    expect(atomic.spentOutpoints.map(key).filter((k) => first402.includes(k))).toEqual([]);

    // atomic first, then 402
    paidInputs.length = 0;
    const b = makeClient();
    const atomicFirst = await b.payAtomicTwoOutput({ ...params(), submit });
    expect((await b.get("https://gateway.test/p/demo")).status).toBe(200);
    const spentByAtomic = atomicFirst.spentOutpoints.map(key);
    expect((paidInputs[0] ?? []).filter((k) => spentByAtomic.includes(k))).toEqual([]);
  });
});

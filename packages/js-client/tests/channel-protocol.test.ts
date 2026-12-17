import { describe, expect, it } from "vitest";
import {
  CHANNEL_COMPILER_VERSION,
  CHANNEL_MAX_FEE_BASE_SOMPI,
  CHANNEL_MAX_MINER_FEE_SOMPI,
  CHANNEL_MIN_CAPACITY_SOMPI,
  CHANNEL_PARAMS_DEFAULTS,
  CHANNEL_SOURCE_SHA256,
  CHANNEL_LEGACY_SOURCE_SHA256_150BPS,
  CHANNEL_CLOSE_FEE_BPS,
  CHANNEL_LEGACY_CLOSE_FEE_BPS,
  CHANNEL_TIMEOUT_DAA,
  CHANNEL_VOUCHER_TAG,
  CHANNEL_ZERO_COVENANT_ID,
  CONTRACT_BUDGET,
  ChannelProtocolError,
  ChannelTransactionError,
  MAX_SCRIPT_INT,
  clampFeerate,
  closeDustToMiner,
  closeFee,
  closeFeeBpsForSource,
  closable,
  feeMass,
  fitsCapacity,
  networkFee,
  type ChannelParams,
  type ChannelVoucher,
  type ClosePlan,
} from "../src/index.js";

/**
 * Vectors produced by running `kasgate_client.channel_protocol` and `channel_chain`
 * (`close_fee`, `closable`, `fits_capacity`, `fee_mass`, `clamp_feerate`, `network_fee`)
 * at origin/main 8b07865 (the same formulas as PRs #41, #46, #47).
 */
const FEE_VECTORS: { settled: bigint; close_fee: bigint; closable: boolean }[] = [
  { settled: 0n, close_fee: 20_000_000n, closable: false },
  { settled: 1n, close_fee: 20_000_000n, closable: false },
  { settled: 19_999_999n, close_fee: 20_000_000n, closable: false },
  { settled: 20_000_000n, close_fee: 20_000_000n, closable: false },
  { settled: 39_999_999n, close_fee: 20_000_000n, closable: false },
  { settled: 40_000_000n, close_fee: 20_000_000n, closable: true },
  { settled: 40_000_001n, close_fee: 20_000_000n, closable: true },
  { settled: 60_000_000n, close_fee: 20_000_000n, closable: true },
  { settled: 82_000_000n, close_fee: 20_000_000n, closable: true },
  { settled: 500_000_000n, close_fee: 20_000_000n, closable: true },
  { settled: 1_333_333_334n, close_fee: 20_000_000n, closable: true },
  { settled: 2_000_000_000n, close_fee: 20_000_000n, closable: true },
  { settled: 2_000_000_001n, close_fee: 20_000_001n, closable: true },
  { settled: 3_000_000_000n, close_fee: 30_000_000n, closable: true },
  { settled: 1_000_000_000_000n, close_fee: 10_000_000_000n, closable: true },
  { settled: 614_891_469_123_651_653n, close_fee: 6_148_914_691_236_517n, closable: true }, // MAX_FEE_BASE
];

/** The earlier 1.5 % covenant (channels opened before the 1.0 % change keep this rate). */
const LEGACY_150_FEE_VECTORS: { settled: bigint; close_fee: bigint; closable: boolean }[] = [
  { settled: 0n, close_fee: 20_000_000n, closable: false },
  { settled: 1n, close_fee: 20_000_000n, closable: false },
  { settled: 19_999_999n, close_fee: 20_000_000n, closable: false },
  { settled: 20_000_000n, close_fee: 20_000_000n, closable: false },
  { settled: 39_999_999n, close_fee: 20_000_000n, closable: false },
  { settled: 40_000_000n, close_fee: 20_000_000n, closable: true },
  { settled: 40_000_001n, close_fee: 20_000_000n, closable: true },
  { settled: 60_000_000n, close_fee: 20_000_000n, closable: true },
  { settled: 82_000_000n, close_fee: 20_000_000n, closable: true },
  { settled: 500_000_000n, close_fee: 20_000_000n, closable: true },
  { settled: 1_333_333_333n, close_fee: 20_000_000n, closable: true },
  { settled: 1_333_333_334n, close_fee: 20_000_001n, closable: true },
  { settled: 2_000_000_000n, close_fee: 30_000_000n, closable: true },
  { settled: 1_000_000_000_000n, close_fee: 15_000_000_000n, closable: true },
  { settled: 614_891_469_123_651_653n, close_fee: 9_223_372_036_854_775n, closable: true }, // MAX_FEE_BASE
];

const FITS_VECTORS: { settled: bigint; capacity: bigint; fits: boolean }[] = [
  { settled: 0n, capacity: 0n, fits: false },
  { settled: 0n, capacity: 81_999_999n, fits: true },
  { settled: 39_999_999n, capacity: 81_999_999n, fits: true },
  { settled: 40_000_000n, capacity: 81_999_999n, fits: false },
  { settled: 40_000_000n, capacity: 82_000_000n, fits: true },
  { settled: 40_000_000n, capacity: 82_000_001n, fits: true },
  { settled: 60_000_000n, capacity: 82_000_001n, fits: false },
  { settled: 60_000_000n, capacity: 500_000_000n, fits: true },
  { settled: 500_000_000n, capacity: 500_000_000n, fits: false },
  { settled: 500_000_000n, capacity: 1_000_000_000n, fits: true },
  { settled: 2_000_000_001n, capacity: 2_042_000_001n, fits: false },
  { settled: 2_000_000_001n, capacity: 2_042_000_002n, fits: true },
];

const LEGACY_150_FITS_VECTORS: { settled: bigint; capacity: bigint; fits: boolean }[] = [
  { settled: 1_333_333_334n, capacity: 1_375_333_334n, fits: false },
  { settled: 1_333_333_334n, capacity: 1_375_333_335n, fits: true },
];

type ClampVector = {
  estimate: bigint;
  mass: bigint;
  budget: bigint;
  cap: bigint;
  relay: bigint;
  fee_mass: bigint;
  min_fee: bigint;
  rate: bigint | null;
  network_fee: bigint | null;
  error: "cap" | "mass" | null;
};

const CLAMP_VECTORS: ClampVector[] = [
  // Real close mass 51_375, relay 8_086, cap 2_000_000 (Python test_clamp_feerate_bounds_floor_and_standard_mass_limit).
  {
    estimate: 100n,
    mass: 51_375n,
    budget: 60n,
    cap: 2_000_000n,
    relay: 8_086n,
    fee_mass: 57_575n,
    min_fee: 828_600n,
    rate: 34n,
    network_fee: 1_957_550n,
    error: null,
  },
  {
    estimate: 20n,
    mass: 51_375n,
    budget: 60n,
    cap: 2_000_000n,
    relay: 8_086n,
    fee_mass: 57_575n,
    min_fee: 828_600n,
    rate: 20n,
    network_fee: 1_151_500n,
    error: null,
  },
  {
    estimate: 1n,
    mass: 51_375n,
    budget: 60n,
    cap: 2_000_000n,
    relay: 8_086n,
    fee_mass: 57_575n,
    min_fee: 828_600n,
    rate: 15n,
    network_fee: 863_625n,
    error: null,
  },
  {
    estimate: 0n,
    mass: 51_375n,
    budget: 60n,
    cap: 2_000_000n,
    relay: 8_086n,
    fee_mass: 57_575n,
    min_fee: 828_600n,
    rate: 15n,
    network_fee: 863_625n,
    error: null,
  },
  {
    estimate: 15n,
    mass: 51_375n,
    budget: 60n,
    cap: 2_000_000n,
    relay: 8_086n,
    fee_mass: 57_575n,
    min_fee: 828_600n,
    rate: 15n,
    network_fee: 863_625n,
    error: null,
  },
  {
    estimate: 34n,
    mass: 51_375n,
    budget: 60n,
    cap: 2_000_000n,
    relay: 8_086n,
    fee_mass: 57_575n,
    min_fee: 828_600n,
    rate: 34n,
    network_fee: 1_957_550n,
    error: null,
  },
  {
    estimate: 35n,
    mass: 51_375n,
    budget: 60n,
    cap: 2_000_000n,
    relay: 8_086n,
    fee_mass: 57_575n,
    min_fee: 828_600n,
    rate: 34n,
    network_fee: 1_957_550n,
    error: null,
  },
  {
    estimate: 1n,
    mass: 51_375n,
    budget: 60n,
    cap: 800_000n,
    relay: 8_086n,
    fee_mass: 57_575n,
    min_fee: 828_600n,
    rate: null,
    network_fee: null,
    error: "cap",
  },
  {
    estimate: 1n,
    mass: 51_375n,
    budget: 60n,
    cap: 57_574n,
    relay: 1n,
    fee_mass: 57_575n,
    min_fee: 20_100n,
    rate: null,
    network_fee: null,
    error: "cap",
  },
  {
    estimate: 1n,
    mass: 100_001n,
    budget: 60n,
    cap: 1_000_000_000n,
    relay: 1n,
    fee_mass: 106_201n,
    min_fee: 20_100n,
    rate: null,
    network_fee: null,
    error: "mass",
  },
  {
    estimate: 1n,
    mass: 100_000n,
    budget: 60n,
    cap: 1_000_000_000n,
    relay: 1n,
    fee_mass: 106_200n,
    min_fee: 20_100n,
    rate: 1n,
    network_fee: 106_200n,
    error: null,
  },
  {
    estimate: 50n,
    mass: 1_000n,
    budget: 10n,
    cap: 5_000_000n,
    relay: 500n,
    fee_mass: 2_200n,
    min_fee: 70_000n,
    rate: 50n,
    network_fee: 110_000n,
    error: null,
  },
  {
    estimate: 1n,
    mass: 1_000n,
    budget: 10n,
    cap: 5_000_000n,
    relay: 500n,
    fee_mass: 2_200n,
    min_fee: 70_000n,
    rate: 32n,
    network_fee: 70_400n,
    error: null,
  },
  {
    estimate: 10_000n,
    mass: 10_000n,
    budget: 60n,
    cap: 2_000_000n,
    relay: 2_000n,
    fee_mass: 16_200n,
    min_fee: 220_000n,
    rate: 123n,
    network_fee: 1_992_600n,
    error: null,
  },
];

describe("channel close fee and closable", () => {
  it("matches the Python close_fee / closable vectors, including the 0.4 KAS threshold", () => {
    for (const row of FEE_VECTORS) {
      expect(closeFee(row.settled), `fee at ${row.settled}`).toBe(row.close_fee);
      expect(closable(row.settled), `closable at ${row.settled}`).toBe(row.closable);
    }
    expect(closable(39_999_999n)).toBe(false);
    expect(closable(40_000_000n)).toBe(true);
  });

  it("keeps the 1.5 % rate for a channel opened on the earlier covenant", () => {
    expect(CHANNEL_CLOSE_FEE_BPS).toBe(100n);
    expect(CHANNEL_LEGACY_CLOSE_FEE_BPS).toBe(150n);
    for (const row of LEGACY_150_FEE_VECTORS) {
      expect(closeFee(row.settled, CHANNEL_LEGACY_CLOSE_FEE_BPS), `legacy fee at ${row.settled}`).toBe(row.close_fee);
      expect(closable(row.settled, CHANNEL_LEGACY_CLOSE_FEE_BPS)).toBe(row.closable);
    }
    for (const row of LEGACY_150_FITS_VECTORS) {
      expect(fitsCapacity(row.settled, row.capacity, CHANNEL_LEGACY_CLOSE_FEE_BPS)).toBe(row.fits);
    }
    expect(closeFeeBpsForSource(CHANNEL_SOURCE_SHA256)).toBe(100n);
    expect(closeFeeBpsForSource(CHANNEL_LEGACY_SOURCE_SHA256_150BPS)).toBe(150n);
    expect(() => closeFeeBpsForSource("ab".repeat(32))).toThrow(ChannelProtocolError);
    expect(() => closeFee(1n, 125n)).toThrow(ChannelProtocolError);
  });

  it("refuses settled outside 0..MAX_FEE_BASE, but closable short-circuits non-positive values", () => {
    expect(closable(-1n)).toBe(false);
    expect(closable(0n)).toBe(false);
    expect(() => closeFee(-1n)).toThrow(ChannelProtocolError);
    expect(() => closeFee(-1n)).toThrow(/settled_sompi outside 0\.\.614891469123651653/);
    expect(() => closeFee(MAX_SCRIPT_INT + 1n)).toThrow(ChannelProtocolError);
    expect(() => closable(MAX_SCRIPT_INT + 1n)).toThrow(ChannelProtocolError);
    expect(closeFee(CHANNEL_MAX_FEE_BASE_SOMPI)).toBe(6_148_914_691_236_517n);
    expect(closeFee(CHANNEL_MAX_FEE_BASE_SOMPI, CHANNEL_LEGACY_CLOSE_FEE_BPS)).toBe(9_223_372_036_854_775n);
  });

  it("pins MAX_FEE_BASE = (2**63 - 1 - 999) / 15 and rejects one sompi above it (channel.sil overflow guard)", () => {
    expect(CHANNEL_MAX_FEE_BASE_SOMPI).toBe(614_891_469_123_651_653n);
    expect(CHANNEL_MAX_FEE_BASE_SOMPI).toBe((MAX_SCRIPT_INT - 999n) / 15n);
    // the largest settled whose settled * 15 + 999 stays inside int64 ...
    expect(CHANNEL_MAX_FEE_BASE_SOMPI * 15n + 999n <= MAX_SCRIPT_INT).toBe(true);
    // ... and the next one overflows, so the covenant (and the helpers) refuse it
    expect((CHANNEL_MAX_FEE_BASE_SOMPI + 1n) * 15n + 999n > MAX_SCRIPT_INT).toBe(true);
    expect(() => closeFee(CHANNEL_MAX_FEE_BASE_SOMPI + 1n)).toThrow(ChannelProtocolError);
    expect(() => closable(CHANNEL_MAX_FEE_BASE_SOMPI + 1n)).toThrow(ChannelProtocolError);
    expect(closable(CHANNEL_MAX_FEE_BASE_SOMPI)).toBe(true);
  });

  it("exposes the all-zero covenant id the contract rejects", () => {
    expect(CHANNEL_ZERO_COVENANT_ID).toBe("0".repeat(64));
  });
});

describe("fitsCapacity", () => {
  it("matches the Python fits_capacity vectors, including the 40_000_000 / 82_000_000 boundary", () => {
    for (const row of FITS_VECTORS) {
      expect(fitsCapacity(row.settled, row.capacity), `${row.settled} in ${row.capacity}`).toBe(
        row.fits,
      );
    }
  });

  it("rejects an out-of-range settled the same way close_fee does", () => {
    expect(() => fitsCapacity(-1n, 1_000_000_000n)).toThrow(ChannelProtocolError);
  });

  it("never fits a settled above MAX_FEE_BASE (the covenant refuses it), whatever the capacity", () => {
    expect(fitsCapacity(CHANNEL_MAX_FEE_BASE_SOMPI + 1n, MAX_SCRIPT_INT)).toBe(false);
    expect(fitsCapacity(MAX_SCRIPT_INT, MAX_SCRIPT_INT)).toBe(false);
    expect(fitsCapacity(CHANNEL_MAX_FEE_BASE_SOMPI, MAX_SCRIPT_INT)).toBe(true);
  });
});

describe("clampFeerate", () => {
  it("matches the Python clamp_feerate / fee_mass / network_fee vectors", () => {
    for (const row of CLAMP_VECTORS) {
      expect(feeMass(row.mass, row.budget)).toBe(row.fee_mass);
      if (row.error === "mass") {
        expect(() =>
          clampFeerate(row.estimate, row.mass, row.budget, row.cap, row.relay),
        ).toThrow(ChannelTransactionError);
        expect(() =>
          clampFeerate(row.estimate, row.mass, row.budget, row.cap, row.relay),
        ).toThrow(/standard relay limit 100000/);
        continue;
      }
      if (row.error === "cap") {
        expect(() =>
          clampFeerate(row.estimate, row.mass, row.budget, row.cap, row.relay),
        ).toThrow(ChannelTransactionError);
        expect(() =>
          clampFeerate(row.estimate, row.mass, row.budget, row.cap, row.relay),
        ).toThrow(
          new RegExp(
            `the minimum relay fee ${row.min_fee} sompi \\(compute mass ${row.relay}\\) exceeds the fee cap ${row.cap}`,
          ),
        );
        continue;
      }
      const rate = clampFeerate(row.estimate, row.mass, row.budget, row.cap, row.relay);
      expect(rate, `rate estimate=${row.estimate}`).toBe(row.rate);
      expect(networkFee(row.mass, rate, row.budget)).toBe(row.network_fee);
      expect(networkFee(row.mass, rate, row.budget) <= row.cap).toBe(true);
    }
  });

  it("prices the fee on fee_mass and the floor on relay mass (storage excluded)", () => {
    // Python: fee_mass = mass + 100*budget + 200; min_fee = 100 * (relay + 200).
    // A storage-dominated SDK mass (51_375) is used for the cap, while the lower relay
    // mass (8_086) sets the floor. 100*(8086+200)/57575 = 14.4 -> floor 15, not 100*(51375+200)/57575.
    const mass = 51_375n;
    const budget = CONTRACT_BUDGET;
    const relay = 8_086n;
    const weight = feeMass(mass, budget);
    expect(weight).toBe(57_575n);
    const storageFloor = (100n * (mass + 200n) + weight - 1n) / weight;
    expect(storageFloor).toBe(90n);
    expect(clampFeerate(1n, mass, budget, 2_000_000n, relay)).toBe(15n);
  });
});

describe("protocol types and pinned constants", () => {
  it("pins the gateway params defaults from the Python / covenant source", () => {
    expect(CHANNEL_PARAMS_DEFAULTS).toEqual({
      network: "testnet-10",
      timeout_daa: 864_000n,
      min_capacity_sompi: 500_000_000n,
      max_miner_fee_sompi: 2_000_000n,
      source_sha256: "239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338",
      compiler_version:
        "kaspa==2.1.0 bundled SilverScript (byte-identical to silverc v1.0.2 @7eb0463)",
      voucher_tag: "KasGate-Channel-Voucher-v1",
    });
    expect(CHANNEL_SOURCE_SHA256).toBe(CHANNEL_PARAMS_DEFAULTS.source_sha256);
    expect(CHANNEL_COMPILER_VERSION).toBe(CHANNEL_PARAMS_DEFAULTS.compiler_version);
    expect(CHANNEL_VOUCHER_TAG).toBe(CHANNEL_PARAMS_DEFAULTS.voucher_tag);
    expect(CHANNEL_TIMEOUT_DAA).toBe(CHANNEL_PARAMS_DEFAULTS.timeout_daa);
    expect(CHANNEL_MIN_CAPACITY_SOMPI).toBe(5n * 100_000_000n);
    expect(CHANNEL_MAX_MINER_FEE_SOMPI).toBe(2_000_000n);
  });

  it("describes ChannelParams, ChannelVoucher and ClosePlan with the gateway / Python field set", () => {
    const params: ChannelParams = {
      network: "testnet-10",
      merchant_pubkey: "ab".repeat(32),
      treasury_address: "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqhx6m8y3p",
      timeout_daa: CHANNEL_TIMEOUT_DAA,
      min_capacity_sompi: CHANNEL_MIN_CAPACITY_SOMPI,
      max_miner_fee_sompi: CHANNEL_MAX_MINER_FEE_SOMPI,
      price_sompi: 60_000_000n,
      source_sha256: CHANNEL_SOURCE_SHA256,
      compiler_version: CHANNEL_COMPILER_VERSION,
      voucher_tag: CHANNEL_VOUCHER_TAG,
    };
    const voucher: ChannelVoucher = {
      covenant_id: "cd".repeat(32),
      sequence: 3n,
      settled_sompi: 75_000_000n,
      sig: "ef".repeat(64),
    };
    const three: ClosePlan = {
      tx_id: "11".repeat(32),
      outputs: 3,
      merchant_sompi: 55_000_000n,
      treasury_fee_sompi: closeFee(voucher.settled_sompi),
      buyer_change_sompi: 400_000_000n,
      miner_fee_sompi: 1_957_550n,
      feerate: 34n,
      dust_to_miner: closeDustToMiner(1_957_550n),
    };
    const two: ClosePlan = {
      ...three,
      outputs: 2,
      buyer_change_sompi: 0n,
      miner_fee_sompi: 21_000_000n,
      dust_to_miner: closeDustToMiner(21_000_000n),
    };
    expect(params.network).toBe("testnet-10");
    expect(voucher.sig).toHaveLength(128);
    expect(three.dust_to_miner).toBe(false);
    expect(two.dust_to_miner).toBe(true);
    expect(three.treasury_fee_sompi).toBe(20_000_000n);
  });
});

describe("fee helper input guards", () => {
  it("rejects non-bigint inputs instead of returning a Number", () => {
    const loose = 20 as unknown as bigint;
    expect(() => clampFeerate(loose, 51375n, 0n, 2_000_000n, 3000n)).toThrow(TypeError);
    expect(() => feeMass(loose, 0n)).toThrow(TypeError);
    expect(() => networkFee(1000n, loose, 0n)).toThrow(TypeError);
  });

  it("rejects negative inputs", () => {
    expect(() => clampFeerate(-1n, 1000n, 0n, 2_000_000n, 1000n)).toThrow(RangeError);
    expect(() => clampFeerate(10n, 1000n, 0n, -1n, 1000n)).toThrow(RangeError);
    expect(() => clampFeerate(10n, 1000n, 0n, 2_000_000n, -1n)).toThrow(RangeError);
    expect(() => feeMass(-1n, 0n)).toThrow(RangeError);
    expect(() => feeMass(1000n, -1n)).toThrow(RangeError);
    expect(() => networkFee(1000n, -1n, 0n)).toThrow(RangeError);
  });
});

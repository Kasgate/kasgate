/** kasgate-channels-v1 protocol types and clamp helpers (testnet-10; mainnet behind the `allowMainnet` opt-in).
 *
 * Parity with packages/buyer-sdk `channel_protocol.close_fee` / `closable` / `fits_capacity`
 * and `channel_chain.clamp_feerate` / `fee_mass` / `network_fee` (PRs #41, #46, #47).
 * Open, voucher signing, close construction and network access are intentionally omitted
 * (those land in p2b–p2d).
 *
 * Sompi amounts are bigint. Mass, budget, relay grams and feerate are also bigint so the
 * clamp uses only integer division, matching the Python (`//` and ceil via `-(-a // b)`).
 */

import {
  BPS_DENOMINATOR,
  CHANNEL_COMPILER_VERSION,
  CHANNEL_MAX_FEE_BASE_SOMPI,
  CHANNEL_MAX_MINER_FEE_SOMPI,
  CHANNEL_MIN_CAPACITY_SOMPI,
  CHANNEL_SOURCE_SHA256,
  CHANNEL_TIMEOUT_DAA,
  CHANNEL_VOUCHER_TAG,
  DEFAULT_MIN_OUTPUT_SOMPI,
  FEE_MASS_SLACK,
  GRAMS_PER_BUDGET_UNIT,
  MAX_STANDARD_MASS,
  type ChannelNetwork,
  MIN_RELAY_FEERATE,
  NETWORK_ID_TESTNET,
  PLATFORM_FEE_BPS,
} from "./constants.js";
import { ChannelProtocolError, ChannelTransactionError } from "./errors.js";

/** Response of `GET /v1/channels/params?slug=` (`ChannelParamsOut` in the gateway). */
export interface ChannelParams {
  /** `testnet-10`, or `mainnet` (parsed, but refused by `verifyChannelParams` unless `allowMainnet` is set). */
  network: ChannelNetwork;
  merchant_pubkey: string;
  treasury_address: string;
  timeout_daa: bigint;
  min_capacity_sompi: bigint;
  max_miner_fee_sompi: bigint;
  price_sompi: bigint;
  source_sha256: string;
  compiler_version: string;
  voucher_tag: string;
}

/** Buyer-signed cumulative voucher: `{covenant_id, sequence, settled_sompi, sig}`. */
export interface ChannelVoucher {
  covenant_id: string;
  sequence: bigint;
  settled_sompi: bigint;
  sig: string;
}

/**
 * Figures of a close transaction (Python `ClosePlan` minus the signed `tx`, which is built in p2d).
 * `dust_to_miner` is true when `miner_fee_sompi` exceeds the contract `max_miner_fee` (a 2-output close).
 */
export interface ClosePlan {
  tx_id: string;
  outputs: 2 | 3;
  merchant_sompi: bigint;
  treasury_fee_sompi: bigint;
  buyer_change_sompi: bigint;
  miner_fee_sompi: bigint;
  feerate: bigint;
  dust_to_miner: boolean;
}

/** Pinned values a params response is expected to carry on testnet-10. */
export const CHANNEL_PARAMS_DEFAULTS = {
  network: NETWORK_ID_TESTNET,
  timeout_daa: CHANNEL_TIMEOUT_DAA,
  min_capacity_sompi: CHANNEL_MIN_CAPACITY_SOMPI,
  max_miner_fee_sompi: CHANNEL_MAX_MINER_FEE_SOMPI,
  source_sha256: CHANNEL_SOURCE_SHA256,
  compiler_version: CHANNEL_COMPILER_VERSION,
  voucher_tag: CHANNEL_VOUCHER_TAG,
} as const;

/**
 * Treasury fee of a close: `max(ceil(settled * 15 / 1000), 20_000_000)` sompi.
 * 15/1000 is the same 1.5% as `PLATFORM_FEE_BPS / BPS_DENOMINATOR`; the floor is `DEFAULT_MIN_OUTPUT_SOMPI`.
 */
export function closeFee(settledSompi: bigint): bigint {
  if (settledSompi < 0n || settledSompi > CHANNEL_MAX_FEE_BASE_SOMPI) {
    throw new ChannelProtocolError(`settled_sompi outside 0..${CHANNEL_MAX_FEE_BASE_SOMPI} (channel.sil MAX_FEE_BASE)`);
  }
  const percentage = (settledSompi * PLATFORM_FEE_BPS + BPS_DENOMINATOR - 1n) / BPS_DENOMINATOR;
  return percentage > DEFAULT_MIN_OUTPUT_SOMPI ? percentage : DEFAULT_MIN_OUTPUT_SOMPI;
}

/** The contract needs `settled - fee >= 0.2 KAS` (i.e. settled >= 0.4 KAS under the current floor). */
export function closable(settledSompi: bigint): boolean {
  return settledSompi > 0n && settledSompi - closeFee(settledSompi) >= DEFAULT_MIN_OUTPUT_SOMPI;
}

/** The gateway's pay rule: `settled + fee(settled) + 0.2 KAS + max_miner_fee <= capacity`. */
export function fitsCapacity(settledSompi: bigint, capacitySompi: bigint): boolean {
  // The covenant rejects a settled above MAX_FEE_BASE (int64 overflow guard), so it never fits any capacity.
  if (settledSompi > CHANNEL_MAX_FEE_BASE_SOMPI) return false;
  return (
    settledSompi + closeFee(settledSompi) + DEFAULT_MIN_OUTPUT_SOMPI + CHANNEL_MAX_MINER_FEE_SOMPI <=
    capacitySompi
  );
}

/** True when a close sends more than `max_miner_fee` to the miner (Python `ClosePlan.dust_to_miner`). */
export function closeDustToMiner(minerFeeSompi: bigint): boolean {
  return minerFeeSompi > CHANNEL_MAX_MINER_FEE_SOMPI;
}

function requireSompi(name: string, value: bigint): void {
  if (typeof value !== "bigint") {
    throw new TypeError(`${name} must be a bigint, got ${typeof value}`);
  }
  if (value < 0n) {
    throw new RangeError(`${name} must be non-negative, got ${value}`);
  }
}

/**
 * Mass the fee is priced on: SDK mass (which may be dominated by storage mass) plus
 * `100 * budget` compute grams plus 200 grams of slack. Same as Python `fee_mass`.
 */
export function feeMass(mass: bigint, budget: bigint): bigint {
  requireSompi("mass", mass);
  requireSompi("budget", budget);
  return mass + GRAMS_PER_BUDGET_UNIT * budget + FEE_MASS_SLACK;
}

export function networkFee(mass: bigint, feerate: bigint, budget: bigint): bigint {
  requireSompi("feerate", feerate);
  return feeMass(mass, budget) * feerate;
}

/**
 * Rate to pay, in sompi per fee-mass gram: `min(estimate, cap // fee_mass)`, raised if needed so the
 * fee is at least `MIN_RELAY_FEERATE * (relay + slack)` (the node's relay floor).
 *
 * `relay` is the mempool compute/transient mass (`relay_mass` in Python): compute mass including
 * 100 grams per budget unit, storage mass excluded. Do not pass the SDK's storage-dominated mass
 * here. Refuses when the floor cannot be met under the cap, or when `mass` exceeds the 100_000
 * standard relay limit. The resulting fee is `fee_mass * rate <= capSompi`.
 */
export function clampFeerate(
  estimate: bigint,
  mass: bigint,
  budget: bigint,
  capSompi: bigint,
  relay: bigint,
): bigint {
  requireSompi("estimate", estimate);
  requireSompi("mass", mass);
  requireSompi("budget", budget);
  requireSompi("capSompi", capSompi);
  requireSompi("relay", relay);
  if (mass > MAX_STANDARD_MASS) {
    throw new ChannelTransactionError(
      `transaction mass ${mass} exceeds the standard relay limit ${MAX_STANDARD_MASS}; the node would not relay it`,
    );
  }
  const weight = feeMass(mass, budget);
  const ceiling = capSompi / weight;
  const minFee = MIN_RELAY_FEERATE * (relay + FEE_MASS_SLACK);
  const floor = (minFee + weight - 1n) / weight;
  if (ceiling < 1n || floor > ceiling) {
    throw new ChannelTransactionError(
      `the minimum relay fee ${minFee} sompi (compute mass ${relay}) exceeds the fee cap ${capSompi} ` +
        "(max_network_fee_sompi / max_miner_fee is too low for this transaction)",
    );
  }
  const limited = estimate < ceiling ? estimate : ceiling;
  return floor > limited ? floor : limited;
}

export const close_fee = closeFee;
export const fits_capacity = fitsCapacity;
export const fee_mass = feeMass;
export const network_fee = networkFee;
export const clamp_feerate = clampFeerate;
export const close_dust_to_miner = closeDustToMiner;

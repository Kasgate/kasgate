/** Decode and validate a 402 challenge before anything is signed. */

import {
  DEFAULT_MIN_OUTPUT_SOMPI,
  FEE_BPS_V1,
  FEE_VERSION,
  MAX_ADVERTISED_FEE_BPS,
  NETWORK_MAINNET,
  HEADER_PAYMENT_REQUIRED,
  MIN_CHALLENGE_TTL_SECONDS,
  NETWORK_ADDRESS_PREFIX,
  NETWORK_TESTNET,
  isKasGateNetwork,
  X402_ASSET,
  X402_SCHEME,
  X402_VERSION,
} from "./constants.js";
import {
  ChallengeExpiredError,
  FeeSplitMismatchError,
  InvalidChallengeError,
  NetworkMismatchError,
  PriceCapExceededError,
  ProtocolMismatchError,
  UnexpectedRecipientError,
} from "./errors.js";
import {
  computeFeeSplit,
  paymentRequiredFromBody,
  paymentRequiredFromHeader,
  totalSompi,
  feeSompi,
  type PaymentRequired,
} from "./protocol.js";

export interface ChallengeSource {
  status: number;
  headers: Headers;
  body?: unknown;
}

export function decodeChallenge(source: ChallengeSource): PaymentRequired | undefined {
  const raw = source.headers.get(HEADER_PAYMENT_REQUIRED);
  if (raw !== null) {
    try {
      return paymentRequiredFromHeader(raw);
    } catch (err) {
      const detail = err instanceof Error ? err.message : String(err);
      throw new InvalidChallengeError(`PAYMENT-REQUIRED header cannot be decoded: ${detail}`);
    }
  }
  if (source.status === 402 && source.body !== undefined) {
    const fromBody = paymentRequiredFromBody(source.body);
    if (fromBody !== undefined) return fromBody;
  }
  return undefined;
}

export async function decodeChallengeFromResponse(response: Response): Promise<PaymentRequired | undefined> {
  let body: unknown;
  if (response.status === 402 && !response.headers.has(HEADER_PAYMENT_REQUIRED)) {
    try {
      body = await response.clone().json();
    } catch {
      body = undefined;
    }
  }
  return decodeChallenge({ status: response.status, headers: response.headers, body });
}

export interface ValidateChallengeOptions {
  /** The payer's network: `kaspa:testnet-10` (default) or `kaspa:mainnet`. The challenge must be for exactly this one. */
  network?: string;
  capSompi: bigint;
  minOutputSompi?: bigint;
  now?: Date;
  pinnedFeeTo?: string;
  expectedPayTo?: string;
}

/**
 * Validate the challenge and return [merchantSompi, feeSompi] recomputed locally.
 * The cap is enforced on the recomputed total, never on a field the server could have forged
 * independently of `amount`.
 */
/**
 * The rate to validate a challenge's fee split against (dual-rate 402 handshake, fail closed):
 * extra.feeVersion === 2 requires an integer extra.feeBps in 0..150; any other fee version, or feeBps without
 * feeVersion, is refused. No fee version (legacy v1): 150 bps on testnet-10; refused on mainnet (v2-only).
 */
export function advertisedFeeBps(challenge: PaymentRequired, network: string): bigint {
  const version = challenge.extra?.feeVersion;
  const bps = challenge.extra?.feeBps;
  if (version === undefined || version === null) {
    if (bps !== undefined && bps !== null) {
      throw new FeeSplitMismatchError("extra.feeBps is advertised without extra.feeVersion");
    }
    if (network === NETWORK_MAINNET) {
      throw new ProtocolMismatchError(
        "mainnet challenges must be fee version 2 (extra.feeVersion = 2); there is no 1.5 % fallback",
      );
    }
    return FEE_BPS_V1;
  }
  if (version !== FEE_VERSION) {
    throw new ProtocolMismatchError(`unsupported extra.feeVersion ${JSON.stringify(version)}; expected ${FEE_VERSION}`);
  }
  if (typeof bps !== "number" || !Number.isInteger(bps) || bps < 0 || BigInt(bps) > MAX_ADVERTISED_FEE_BPS) {
    throw new FeeSplitMismatchError(
      `extra.feeBps ${JSON.stringify(bps)} is outside 0..${MAX_ADVERTISED_FEE_BPS}; refusing to pay`,
    );
  }
  return BigInt(bps);
}

export function validateChallenge(
  challenge: PaymentRequired,
  options: ValidateChallengeOptions,
): [bigint, bigint] {
  const network = options.network ?? NETWORK_TESTNET;
  if (!isKasGateNetwork(network)) {
    throw new NetworkMismatchError(`unsupported network ${network}; expected kaspa:testnet-10 or kaspa:mainnet`);
  }
  if (challenge.x402Version !== X402_VERSION) {
    throw new ProtocolMismatchError(
      `unsupported x402Version ${challenge.x402Version}; expected ${X402_VERSION}`,
    );
  }
  if (challenge.scheme !== X402_SCHEME) {
    throw new ProtocolMismatchError(`unsupported scheme ${JSON.stringify(challenge.scheme)}; expected ${JSON.stringify(X402_SCHEME)}`);
  }
  if (challenge.asset !== X402_ASSET) {
    throw new ProtocolMismatchError(`unsupported asset ${challenge.asset}; expected ${X402_ASSET}`);
  }
  if (challenge.network !== network) {
    throw new NetworkMismatchError(
      `challenge network ${challenge.network} differs from client network ${network}`,
    );
  }

  const prefix = `${NETWORK_ADDRESS_PREFIX[network]}:`;
  for (const [label, address] of [
    ["payTo", challenge.payTo],
    ["feeTo", challenge.platformFee.feeTo],
  ] as const) {
    if (!address.startsWith(prefix)) {
      throw new NetworkMismatchError(`${label} must use the '${prefix}' prefix on ${network}`);
    }
  }

  const current = options.now ?? new Date();
  const expires = Date.parse(challenge.expiresAt);
  if (Number.isNaN(expires)) {
    throw new InvalidChallengeError("challenge expiresAt cannot be parsed");
  }
  const remaining = (expires - current.getTime()) / 1000;
  if (remaining < MIN_CHALLENGE_TTL_SECONDS) {
    throw new ChallengeExpiredError(
      `challenge expires at ${challenge.expiresAt} (${remaining.toFixed(1)}s left); refusing to pay`,
    );
  }

  const minOutputSompi = options.minOutputSompi ?? DEFAULT_MIN_OUTPUT_SOMPI;
  const total = totalSompi(challenge);
  let merchant: bigint;
  let fee: bigint;
  const bps = advertisedFeeBps(challenge, network);
  try {
    [merchant, fee] = computeFeeSplit(total, minOutputSompi, bps);
  } catch (err) {
    const detail = err instanceof Error ? err.message : String(err);
    throw new FeeSplitMismatchError(
      `amount ${total} cannot be split (fee >= ${minOutputSompi}, merchant >= ${2n * minOutputSompi} sompi): ${detail}`,
    );
  }
  if (feeSompi(challenge) !== fee) {
    throw new FeeSplitMismatchError(
      `platformFee.feeAmount=${feeSompi(challenge)} but max(ceil(${total} * ${bps} / 10000), ${minOutputSompi}) = ${fee}`,
    );
  }
  if (merchant < 2n * minOutputSompi || fee < minOutputSompi) {
    throw new FeeSplitMismatchError(
      `split ${merchant}/${fee} puts an output below the minimum ` +
        `(merchant ${2n * minOutputSompi}, fee ${minOutputSompi} sompi)`,
    );
  }
  if (challenge.payTo === challenge.platformFee.feeTo) {
    throw new FeeSplitMismatchError("payTo and feeTo are identical; the split would collapse into one recipient");
  }

  if (options.pinnedFeeTo !== undefined && challenge.platformFee.feeTo !== options.pinnedFeeTo.trim().toLowerCase()) {
    throw new UnexpectedRecipientError("feeTo differs from the pinned platform treasury address");
  }
  if (options.expectedPayTo !== undefined && challenge.payTo !== options.expectedPayTo.trim().toLowerCase()) {
    throw new UnexpectedRecipientError("payTo differs from the expected merchant address");
  }

  if (total > options.capSompi) {
    throw new PriceCapExceededError(total, options.capSompi);
  }
  return [merchant, fee];
}

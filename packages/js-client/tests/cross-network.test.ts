/**
 * Offline cross-network replay matrix (testnet-10 <-> mainnet), both directions, for the JS SDK:
 * channel vouchers / open signatures / params, signed receipts (v1 + v2, on-chain + channel), and the 402 challenge.
 * Receipt vectors are signed by apps/gateway/app/receipts.py (tests/vectors/receipt-v2-cross-network.json).
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { schnorr } from "@noble/curves/secp256k1.js";
import { bytesToHex, hexToBytes } from "@noble/hashes/utils.js";
import { describe, expect, it, vi } from "vitest";
import type { ChannelParams, ChannelVoucher } from "../src/channel.js";
import {
  channelNetworkByte,
  channelOpenDigest,
  channelVoucherDigest,
  parseChannelParams,
  resolveChannelNetwork,
  verifyChannelParams,
  verifyChannelVoucher,
} from "../src/channel-params.js";
import { p2shAddress, renderChannelRedeem } from "../src/channel-script.js";
import { deriveChannelAddress } from "../src/channel-buyer.js";
import { validateChallenge } from "../src/challenge.js";
import { KasGateClient } from "../src/client.js";
import {
  CHANNEL_COMPILER_VERSION,
  CHANNEL_LEGACY_SOURCE_SHA256_150BPS,
  CHANNEL_MAX_MINER_FEE_SOMPI,
  CHANNEL_MIN_CAPACITY_SOMPI,
  CHANNEL_SOURCE_SHA256,
  CHANNEL_TIMEOUT_DAA,
  CHANNEL_VOUCHER_TAG,
} from "../src/constants.js";
import { ChannelNetworkError, ChannelProtocolError, NetworkMismatchError, ReceiptInvalid, TransactionBuildError } from "../src/errors.js";
import { BuyerKey, p2pkAddress } from "../src/keys.js";
import { payerNetwork } from "../src/payment.js";
import { verifyReceipt } from "../src/receipt.js";
import {
  FEE_SOMPI,
  MERCHANT_KEY,
  PAYER_KEY,
  TREASURY_KEY,
  challenge,
  fakePaymentBuilder,
  jsonResponse,
  requiredHeader,
  utxo,
} from "./helpers.js";

const TN10 = "kaspa:testnet-10";
const MAINNET = "kaspa:mainnet";
type Net = typeof TN10 | typeof MAINNET;
const CHANNEL_NET = { [TN10]: "testnet-10", [MAINNET]: "mainnet" } as const;
const PREFIX = { [TN10]: "kaspatest:", [MAINNET]: "kaspa:" } as const;
const OTHER = { [TN10]: MAINNET, [MAINNET]: TN10 } as const;
const DIRECTIONS: [Net, Net][] = [
  [TN10, MAINNET],
  [MAINNET, TN10],
];

const BUYER_SECRET = hexToBytes("41".repeat(32));
const BUYER_PUB = schnorr.getPublicKey(BUYER_SECRET);
const BUYER_PUB_HEX = bytesToHex(BUYER_PUB);
const COVENANT = "ef".repeat(32);

// Python kasgate_client.channel_protocol.voucher_digest(bytes.fromhex("ef"*32), 3, 180000000, network_byte(n)).
const PY_VOUCHER_DIGEST = {
  "testnet-10": "68e89ceb4d9b586ee87c4b42319ab53d159d5c7c57a22e9bb8fbda22ac2c8f61",
  mainnet: "9fcf1c3f069c401fd5fb08404269d5b597d9daeeb54df8de213d0c6940689c73",
} as const;
// Python channel_open_digest("kas-price", "ab"*32, 0, "cd"*32, 600000000, "12"*32, network=n).
const PY_OPEN_DIGEST = {
  "testnet-10": "134f5b7a93bd4fa639cf15788fc9cabdd2db5b4634afda875376d50bf9203fc8",
  mainnet: "53202cae59af4027c59a02aa9d1a5e70382ad97cad5fa280aac5ddd9a85227a1",
} as const;

function voucherOn(net: Net): ChannelVoucher {
  const digest = channelVoucherDigest(COVENANT, 3n, 180_000_000n, channelNetworkByte(CHANNEL_NET[net]));
  return { covenant_id: COVENANT, sequence: 3n, settled_sompi: 180_000_000n, sig: bytesToHex(schnorr.sign(digest, BUYER_SECRET)) };
}

describe("cross-network: channel vouchers and open signatures", () => {
  it("voucher digests match the Python SDK byte for byte on both networks", () => {
    for (const net of ["testnet-10", "mainnet"] as const) {
      const digest = channelVoucherDigest(COVENANT, 3n, 180_000_000n, channelNetworkByte(net));
      expect(bytesToHex(digest)).toBe(PY_VOUCHER_DIGEST[net]);
    }
    expect(PY_VOUCHER_DIGEST["testnet-10"]).not.toBe(PY_VOUCHER_DIGEST.mainnet);
    expect(() => channelVoucherDigest(COVENANT, 3n, 1n, 0x03)).toThrow(ChannelNetworkError);
  });

  it.each(DIRECTIONS)("a voucher signed on %s never verifies on %s", (from, to) => {
    const voucher = voucherOn(from);
    const own = { network: CHANNEL_NET[from], allowMainnet: true };
    const other = { network: CHANNEL_NET[to], allowMainnet: true };
    expect(verifyChannelVoucher(voucher, BUYER_PUB_HEX, own)).toBe(true);
    expect(verifyChannelVoucher(voucher, BUYER_PUB_HEX, other)).toBe(false);
  });

  it("mainnet voucher verification fails closed without the opt-in", () => {
    const voucher = voucherOn(MAINNET);
    expect(() => verifyChannelVoucher(voucher, BUYER_PUB_HEX, { network: "mainnet" })).toThrow(ChannelNetworkError);
    expect(() => verifyChannelVoucher(voucher, BUYER_PUB_HEX, { network: "mainnet" })).toThrow(/opt-in/);
    // The default network is testnet-10: a mainnet voucher is simply invalid there.
    expect(verifyChannelVoucher(voucher, BUYER_PUB_HEX)).toBe(false);
  });

  it.each(DIRECTIONS)("a channel-open signature made on %s never verifies on %s (and matches Python)", (from, to) => {
    const fields = {
      slug: "kas-price",
      fundingTxid: "ab".repeat(32),
      outputIndex: 0,
      buyerPubkey: "cd".repeat(32),
      capacitySompi: 600_000_000n,
      merchantPubkey: "12".repeat(32),
    };
    const fromDigest = channelOpenDigest({ ...fields, network: CHANNEL_NET[from] });
    const toDigest = channelOpenDigest({ ...fields, network: CHANNEL_NET[to] });
    expect(bytesToHex(fromDigest)).toBe(PY_OPEN_DIGEST[CHANNEL_NET[from]]);
    const sig = schnorr.sign(fromDigest, BUYER_SECRET);
    expect(schnorr.verify(sig, fromDigest, BUYER_PUB)).toBe(true);
    expect(schnorr.verify(sig, toDigest, BUYER_PUB)).toBe(false);
  });

  it("the default open message is the testnet-10 one (backward compatible)", () => {
    const fields = {
      slug: "kas-price",
      fundingTxid: "ab".repeat(32),
      outputIndex: 0,
      buyerPubkey: "cd".repeat(32),
      capacitySompi: 600_000_000n,
      merchantPubkey: "12".repeat(32),
    };
    expect(bytesToHex(channelOpenDigest(fields))).toBe(PY_OPEN_DIGEST["testnet-10"]);
  });
});

const MERCHANT_PUB = bytesToHex(schnorr.getPublicKey(hexToBytes("52".repeat(32))));
const TREASURY_PUB = schnorr.getPublicKey(hexToBytes("53".repeat(32)));

function paramsFor(net: Net, treasuryNet: Net = net): ChannelParams {
  return parseChannelParams(
    JSON.stringify({
      network: CHANNEL_NET[net],
      merchant_pubkey: MERCHANT_PUB,
      treasury_address: p2pkAddress(PREFIX[treasuryNet], TREASURY_PUB),
      timeout_daa: Number(CHANNEL_TIMEOUT_DAA),
      min_capacity_sompi: Number(CHANNEL_MIN_CAPACITY_SOMPI),
      max_miner_fee_sompi: Number(CHANNEL_MAX_MINER_FEE_SOMPI),
      price_sompi: 60_000_000,
      source_sha256: CHANNEL_SOURCE_SHA256,
      compiler_version: CHANNEL_COMPILER_VERSION,
      voucher_tag: CHANNEL_VOUCHER_TAG,
    }),
  );
}

describe("cross-network: channel params and covenant", () => {
  it.each(DIRECTIONS)("params for %s are refused by a buyer on %s", (from, to) => {
    const params = paramsFor(from);
    expect(verifyChannelParams(params, { network: CHANNEL_NET[from], allowMainnet: true }).params.network).toBe(CHANNEL_NET[from]);
    expect(() => verifyChannelParams(params, { network: CHANNEL_NET[to], allowMainnet: true })).toThrow(ChannelNetworkError);
  });

  it.each(DIRECTIONS)("%s params naming a treasury on %s are refused", (net, other) => {
    expect(() => verifyChannelParams(paramsFor(net, other), { allowMainnet: true })).toThrow(ChannelNetworkError);
  });

  it("mainnet params fail closed without allowMainnet (default false)", () => {
    expect(() => verifyChannelParams(paramsFor(MAINNET))).toThrow(/opt-in/);
    expect(() => resolveChannelNetwork("mainnet")).toThrow(ChannelNetworkError);
    expect(() => resolveChannelNetwork("kaspa:mainnet", { allowMainnet: false })).toThrow(ChannelNetworkError);
    expect(resolveChannelNetwork("kaspa:mainnet", { allowMainnet: true })).toBe("mainnet");
    expect(resolveChannelNetwork("kaspa:testnet-10")).toBe("testnet-10");
    expect(() => resolveChannelNetwork("testnet-11", { allowMainnet: true })).toThrow(ChannelNetworkError);
  });

  it("the covenant binds the network byte: the same keys give different redeem scripts and P2SH addresses", () => {
    const tn = verifyChannelParams(paramsFor(TN10));
    const mn = verifyChannelParams(paramsFor(MAINNET), { allowMainnet: true });
    const args = (v: typeof tn, byte: number) => ({
      buyer: BUYER_PUB,
      seller: v.merchantPubkey,
      treasurySpk: v.treasurySpk,
      network: byte,
      timeoutDaa: v.params.timeout_daa,
      maxMinerFee: v.params.max_miner_fee_sompi,
    });
    const tnRedeem = renderChannelRedeem(args(tn, 0x02));
    const mnRedeem = renderChannelRedeem(args(mn, 0x01), { allowMainnet: true });
    expect(bytesToHex(tnRedeem)).not.toBe(bytesToHex(mnRedeem));
    expect(p2shAddress(tnRedeem)).toMatch(/^kaspatest:p/);
    expect(p2shAddress(mnRedeem, "kaspa:")).toMatch(/^kaspa:p/);
    expect(() => renderChannelRedeem(args(mn, 0x01))).toThrow(/opt-in/);
  });
});

interface Vectors {
  body: string;
  pubkey: string;
  request: { method: string; target: string; body: string };
  receipts: Record<string, Record<string, unknown>>;
}
const VECTORS = JSON.parse(
  readFileSync(fileURLToPath(new URL("./vectors/receipt-v2-cross-network.json", import.meta.url)), "utf8"),
) as Vectors;
const CHANNEL_BIND = {
  channelId: COVENANT,
  sequence: 3,
  settledSompi: 180_000_000n,
  requestMethod: VECTORS.request.method,
  requestTarget: VECTORS.request.target,
  requestBody: VECTORS.request.body,
};
const KEY = { tn10: TN10, mainnet: MAINNET } as const;

function check(name: string, network: string, extra: Record<string, unknown> = {}) {
  const receipt = VECTORS.receipts[name]!;
  const bind = name.includes("channel") ? { ...CHANNEL_BIND, network, ...extra } : { network, ...extra };
  return verifyReceipt(JSON.stringify(receipt), VECTORS.body, VECTORS.pubkey, bind);
}

describe("cross-network: signed receipts (gateway-signed vectors)", () => {
  for (const kind of ["v2", "channel_v2"] as const) {
    for (const [from, to] of [
      ["tn10", "mainnet"],
      ["mainnet", "tn10"],
    ] as const) {
      it(`a ${from} ${kind} receipt verifies on ${from} and is refused on ${to}`, () => {
        const parsed = check(`${from}_${kind}`, KEY[from]);
        expect(parsed.scheme).toBe("kasgate-receipt-v2");
        expect(parsed.network).toBe(KEY[from]);
        expect(() => check(`${from}_${kind}`, KEY[to])).toThrow(ReceiptInvalid);
        expect(() => check(`${from}_${kind}`, KEY[to])).toThrow(/differs from the expected network/);
      });
    }
  }

  it.each(["tn10_v1", "tn10_channel_v1"])("v1 receipt %s stays valid on testnet-10 but never on mainnet", (name) => {
    expect(check(name, TN10).scheme).toBe("kasgate-receipt-v1");
    // Default network is testnet-10 (backward compatible).
    const receipt = VECTORS.receipts[name]!;
    if (!name.includes("channel")) expect(verifyReceipt(JSON.stringify(receipt), VECTORS.body, VECTORS.pubkey).scheme).toBe("kasgate-receipt-v1");
    expect(() => check(name, MAINNET)).toThrow(/valid on kaspa:testnet-10 only/);
  });

  it("rewriting the signed network (or origin) of a v2 receipt breaks the signature", () => {
    for (const name of ["tn10_v2", "mainnet_channel_v2"]) {
      const original = VECTORS.receipts[name]!;
      const flipped = original.network === TN10 ? MAINNET : TN10;
      const forged = { ...original, network: flipped };
      const bind = name.includes("channel") ? { ...CHANNEL_BIND, network: flipped } : { network: flipped };
      expect(() => verifyReceipt(JSON.stringify(forged), VECTORS.body, VECTORS.pubkey, bind)).toThrow(/not a valid BIP-340/);
      const moved = { ...original, gateway_origin: "https://evil.example" };
      const ownBind = name.includes("channel") ? { ...CHANNEL_BIND, network: original.network as string } : { network: original.network as string };
      expect(() => verifyReceipt(JSON.stringify(moved), VECTORS.body, VECTORS.pubkey, ownBind)).toThrow(/not a valid BIP-340/);
    }
  });

  it("a v1 receipt relabelled as v2 (or given a network field) is refused", () => {
    const v1 = VECTORS.receipts.tn10_v1!;
    expect(() => verifyReceipt(JSON.stringify({ ...v1, network: MAINNET }), VECTORS.body, VECTORS.pubkey, { network: MAINNET })).toThrow(
      /carries no network/,
    );
    expect(() =>
      verifyReceipt(JSON.stringify({ ...v1, scheme: "kasgate-receipt-v2", network: MAINNET }), VECTORS.body, VECTORS.pubkey, {
        network: MAINNET,
      }),
    ).toThrow(/not a valid BIP-340/);
    expect(() =>
      verifyReceipt(JSON.stringify({ ...VECTORS.receipts.tn10_v2!, network: "kaspa:testnet-11" }), VECTORS.body, VECTORS.pubkey),
    ).toThrow(/requires network/);
  });

  it("a pinned gatewayOrigin must match the signed origin", () => {
    expect(check("mainnet_v2", MAINNET, { gatewayOrigin: "https://gw.kasgate.example" }).gateway_origin).toBe("https://gw.kasgate.example");
    expect(() => check("mainnet_v2", MAINNET, { gatewayOrigin: "http://gateway.test" })).toThrow(/gateway_origin/);
    expect(() => check("mainnet_v2", "kaspa:testnet-11")).toThrow(/unsupported verifier network/);
  });
});

function addressOn(net: Net, secret: string): string {
  return BuyerKey.fromHex(secret, PREFIX[net]).address;
}

function challengeOn(net: Net, addressNet: Net = net) {
  return challenge({
    network: net,
    payTo: addressOn(addressNet, MERCHANT_KEY),
    platformFee: { feeTo: addressOn(addressNet, TREASURY_KEY), feeAmount: FEE_SOMPI.toString() },
    // Mainnet is fee version 2 only (no 1.5 % fallback); the 0.2 KAS floor fee is the same at 100 and 150 bps here.
    ...(net === MAINNET ? { extra: { feeVersion: 2, feeBps: 100 } } : {}),
  });
}

describe("cross-network: 402 challenge and payment", () => {
  it.each(DIRECTIONS)("a %s challenge is refused by a %s payer", (from, to) => {
    expect(validateChallenge(challengeOn(from), { network: from, capSompi: 10n ** 12n })).toHaveLength(2);
    expect(() => validateChallenge(challengeOn(from), { network: to, capSompi: 10n ** 12n })).toThrow(NetworkMismatchError);
  });

  it.each(DIRECTIONS)("a %s challenge naming %s addresses is refused", (net, other) => {
    expect(() => validateChallenge(challengeOn(net, other), { network: net, capSompi: 10n ** 12n })).toThrow(/prefix/);
  });

  it.each(DIRECTIONS)("a %s wallet never builds a payment to %s addresses", (from, to) => {
    const key = { address: addressOn(from, PAYER_KEY) };
    expect(payerNetwork(key, { payTo: addressOn(from, MERCHANT_KEY), feeTo: addressOn(from, TREASURY_KEY) })).toBe(from);
    expect(() => payerNetwork(key, { payTo: addressOn(to, MERCHANT_KEY), feeTo: addressOn(from, TREASURY_KEY) })).toThrow(
      TransactionBuildError,
    );
    expect(() => payerNetwork(key, { payTo: addressOn(from, MERCHANT_KEY), feeTo: addressOn(to, TREASURY_KEY) })).toThrow(
      TransactionBuildError,
    );
  });

  it.each(DIRECTIONS)("a %s client refuses a %s 402 before signing anything", async (clientNet, challengeNet) => {
    const header = requiredHeader({
      network: challengeNet,
      payTo: addressOn(challengeNet, MERCHANT_KEY),
      platformFee: { feeTo: addressOn(challengeNet, TREASURY_KEY), feeAmount: FEE_SOMPI.toString() },
    });
    const fetchImpl = vi.fn(async () => jsonResponse(402, { error: "payment_required" }, { "PAYMENT-REQUIRED": header })) as unknown as typeof fetch;
    const built = vi.fn(fakePaymentBuilder);
    const client = new KasGateClient(PAYER_KEY, {
      network: clientNet,
      useFreeTrials: false,
      unavailableRetryDelayMs: 0,
      fetch: fetchImpl,
      utxoProvider: async () => [utxo(10n * 100_000_000n)],
      paymentBuilder: built,
    });
    expect(client.address.startsWith(PREFIX[clientNet])).toBe(true);
    await expect(client.get("https://gateway.test/p/demo")).rejects.toBeInstanceOf(NetworkMismatchError);
    expect(built).not.toHaveBeenCalled();
    expect(
      vi.mocked(fetchImpl).mock.calls.every(([, init]) => new Headers(init?.headers).get("PAYMENT-SIGNATURE") === null),
    ).toBe(true);
  });

  it("the other network of each direction is distinct", () => {
    expect(OTHER[TN10]).toBe(MAINNET);
    expect(OTHER[MAINNET]).toBe(TN10);
  });
});


interface RedeemVectors {
  buyer: string;
  merchant: string;
  "testnet-10": { treasury: string; redeem: string; address: string };
  mainnet: { treasury: string; redeem: string; address: string };
  legacy_150bps: Record<"testnet-10" | "mainnet", { treasury: string; redeem: string; address: string }>;
  mainnet_ecdsa_treasury: { treasury: string; redeem: string; address: string };
}
const REDEEM = JSON.parse(
  readFileSync(fileURLToPath(new URL("./vectors/channel-redeem-networks.json", import.meta.url)), "utf8"),
) as RedeemVectors;

describe("cross-network: covenant parity with the Python SDK (kaspa SilverScript compile)", () => {
  it.each(["testnet-10", "mainnet"] as const)("the %s redeem script and P2SH address match Python byte for byte", (net) => {
    const vector = REDEEM[net];
    const params = parseChannelParams(
      JSON.stringify({
        network: net,
        merchant_pubkey: REDEEM.merchant,
        treasury_address: vector.treasury,
        timeout_daa: Number(CHANNEL_TIMEOUT_DAA),
        min_capacity_sompi: Number(CHANNEL_MIN_CAPACITY_SOMPI),
        max_miner_fee_sompi: Number(CHANNEL_MAX_MINER_FEE_SOMPI),
        price_sompi: 60_000_000,
        source_sha256: CHANNEL_SOURCE_SHA256,
        compiler_version: CHANNEL_COMPILER_VERSION,
        voucher_tag: CHANNEL_VOUCHER_TAG,
      }),
    );
    const verified = verifyChannelParams(params, { network: net, allowMainnet: true });
    const derived = deriveChannelAddress(verified, hexToBytes(REDEEM.buyer), { allowMainnet: true });
    expect(bytesToHex(derived.redeem)).toBe(vector.redeem);
    expect(derived.address).toBe(vector.address);
    if (net === "mainnet") {
      expect(() => deriveChannelAddress(verified, hexToBytes(REDEEM.buyer))).toThrow(ChannelNetworkError);
    }
  });

  it("the two networks' covenants differ only in the network byte push", () => {
    const tn = hexToBytes(REDEEM["testnet-10"].redeem);
    const mn = hexToBytes(REDEEM.mainnet.redeem);
    expect(tn.length).toBe(mn.length);
    const diffs = [...tn].map((b, i) => (b === mn[i] ? -1 : i)).filter((i) => i >= 0);
    // Same buyer, merchant and treasury keys on both networks: only the covenant network byte differs.
    expect(diffs).toHaveLength(1);
    expect(tn[diffs[0]!]).toBe(0x02);
    expect(mn[diffs[0]!]).toBe(0x01);
  });
});

describe("channel close fee covenants: 1.0 % for new channels, 1.5 % kept for channels opened earlier", () => {
  const paramsFor = (net: "testnet-10" | "mainnet", treasury: string, sourceSha256: string) =>
    verifyChannelParams(
      parseChannelParams(
        JSON.stringify({
          network: net,
          merchant_pubkey: REDEEM.merchant,
          treasury_address: treasury,
          timeout_daa: Number(CHANNEL_TIMEOUT_DAA),
          min_capacity_sompi: Number(CHANNEL_MIN_CAPACITY_SOMPI),
          max_miner_fee_sompi: Number(CHANNEL_MAX_MINER_FEE_SOMPI),
          price_sompi: 60_000_000,
          source_sha256: sourceSha256,
          compiler_version: CHANNEL_COMPILER_VERSION,
          voucher_tag: CHANNEL_VOUCHER_TAG,
        }),
      ),
      { network: net, allowMainnet: true },
    );

  it.each(["testnet-10", "mainnet"] as const)("a %s channel on the legacy 1.5 %% covenant renders its original script", (net) => {
    const vector = REDEEM.legacy_150bps[net];
    const derived = deriveChannelAddress(
      paramsFor(net, vector.treasury, CHANNEL_LEGACY_SOURCE_SHA256_150BPS),
      hexToBytes(REDEEM.buyer),
      { allowMainnet: true },
    );
    expect(bytesToHex(derived.redeem)).toBe(vector.redeem);
    expect(derived.address).toBe(vector.address);
    expect(vector.redeem).not.toBe(REDEEM[net].redeem);
  });

  it("a mainnet version-1 ECDSA treasury address (kaspa:qyp...) renders the same script as Python", () => {
    const vector = REDEEM.mainnet_ecdsa_treasury;
    expect(vector.treasury.startsWith("kaspa:qyp")).toBe(true);
    const derived = deriveChannelAddress(
      paramsFor("mainnet", vector.treasury, CHANNEL_SOURCE_SHA256),
      hexToBytes(REDEEM.buyer),
      { allowMainnet: true },
    );
    expect(bytesToHex(derived.redeem)).toBe(vector.redeem);
    expect(derived.address).toBe(vector.address);
  });

  it("accepts a version-1 ECDSA treasury and still refuses a script-hash (P2SH) treasury", () => {
    const ecdsa = paramsFor("mainnet", REDEEM.mainnet_ecdsa_treasury.treasury, CHANNEL_SOURCE_SHA256);
    expect(ecdsa.treasurySpk.length).toBe(37);
    expect(bytesToHex(ecdsa.treasurySpk).slice(0, 6)).toBe("000021");
    const p2sh = p2shAddress(hexToBytes(REDEEM["testnet-10"].redeem), "kaspatest:");
    expect(() => paramsFor("testnet-10", p2sh, CHANNEL_SOURCE_SHA256)).toThrow(ChannelProtocolError);
  });

  it("refuses an unknown covenant source", () => {
    expect(() => paramsFor("testnet-10", REDEEM["testnet-10"].treasury, "ab".repeat(32))).toThrow();
  });
});

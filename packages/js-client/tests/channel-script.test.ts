import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { hexToBytes, bytesToHex } from "@noble/hashes/utils.js";
import { describe, expect, it } from "vitest";
import {
  CHANNEL_NETWORK_BYTE_TESTNET,
  CHANNEL_SOURCE_SHA256,
  ConfigurationError,
  addressFromPayload,
  p2pkAddress,
  p2shAddress,
  p2shScriptPublicKeyHex,
  pushData,
  pushInt,
  renderChannelRedeem,
} from "../src/index.js";
import {
  ADDRESS_VERSION_PUBKEY,
  ADDRESS_VERSION_PUBKEY_ECDSA,
  ADDRESS_VERSION_SCRIPT_HASH,
  BuyerKey,
  decodeP2pkAddress,
  p2pkScript,
} from "../src/keys.js";

const PINNED_SOURCE_SHA256 = "16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221";
const FIXTURE = fileURLToPath(new URL("../../../tests/fixtures/channel-script/gateway_vectors.json", import.meta.url));

type GatewayVector = {
  buyer: string;
  merchant: string;
  treasury_address: string;
  timeout_daa: number;
  network: number;
  max_miner_fee: number;
  redeem: string;
  p2sh_spk: string;
  p2sh_address: string;
};

const VECTORS = JSON.parse(readFileSync(FIXTURE, "utf8")) as GatewayVector[];

function treasurySpk(address: string): Uint8Array {
  const { publicKey } = decodeP2pkAddress(address);
  return hexToBytes(`0000${p2pkScript(publicKey)}`);
}

function redeemOf(v: GatewayVector): Uint8Array {
  return renderChannelRedeem({
    buyer: hexToBytes(v.buyer),
    seller: hexToBytes(v.merchant),
    treasurySpk: treasurySpk(v.treasury_address),
    network: v.network,
    timeoutDaa: BigInt(v.timeout_daa),
    maxMinerFee: BigInt(v.max_miner_fee),
  });
}

describe("channel redeem-script template", () => {
  it("pins the locked channel.sil sha256", () => {
    expect(CHANNEL_SOURCE_SHA256).toBe(PINNED_SOURCE_SHA256);
    expect(CHANNEL_NETWORK_BYTE_TESTNET).toBe(0x02);
  });

  it("has a 300-vector testnet-only gateway fixture", () => {
    expect(VECTORS).toHaveLength(300);
    expect(new Set(VECTORS.map((v) => v.p2sh_address)).size).toBe(300);
    for (const v of VECTORS) {
      expect(v.network).toBe(0x02);
      expect(v.max_miner_fee).toBe(2_000_000);
      expect(v.treasury_address.startsWith("kaspatest:")).toBe(true);
      expect(v.p2sh_address.startsWith("kaspatest:p")).toBe(true);
    }
  });

  it("matches the gateway redeem, P2SH script public key and address on every vector", () => {
    for (const v of VECTORS) {
      const redeem = redeemOf(v);
      expect(bytesToHex(redeem)).toBe(v.redeem);
      expect(p2shScriptPublicKeyHex(redeem)).toBe(v.p2sh_spk);
      expect(p2shAddress(redeem)).toBe(v.p2sh_address);
    }
  });

  it("encodes the pinned 550-byte layout (timeout 864000, max_miner_fee 2_000_000, P2PK treasury)", () => {
    const v = VECTORS.find((row) => row.timeout_daa === 864000);
    expect(v).toBeDefined();
    const redeem = redeemOf(v!);
    expect(redeem.length).toBe(550);
    // seller @ 41, network @ 172, buyer @ 191, seller @ 276, treasury @ 335,
    // mmf @ 380, buyer @ 396, mmf @ 441, timeout @ 493, buyer @ 509
    expect(bytesToHex(redeem.subarray(172, 174))).toBe("0102");
    expect(bytesToHex(redeem.subarray(380, 384))).toBe("0380841e");
    expect(bytesToHex(redeem.subarray(493, 497))).toBe("03002f0d");
    expect(bytesToHex(redeem.subarray(41, 74))).toBe(`20${v!.merchant}`);
    expect(bytesToHex(redeem.subarray(191, 224))).toBe(`20${v!.buyer}`);
  });
});

describe("push encodings", () => {
  it("encodes byte args with a length prefix and never OP_N (network 0x02 is 01 02)", () => {
    expect(bytesToHex(pushData(new Uint8Array()))).toBe("00");
    expect(bytesToHex(pushData(Uint8Array.of(0x02)))).toBe("0102");
    expect(bytesToHex(pushData(new Uint8Array(32).fill(0xaa)))).toBe(`20${"aa".repeat(32)}`);
    expect(bytesToHex(pushData(new Uint8Array(76).fill(0x01)))).toBe(`4c4c${"01".repeat(76)}`);
  });

  it("encodes script-nums with OP_N, 1/2/3/4-byte pushes and 0x80 sign-bit padding", () => {
    const cases: [bigint, string][] = [
      [0n, "00"],
      [-1n, "4f"],
      [1n, "51"],
      [16n, "60"],
      [17n, "0111"],
      [127n, "017f"],
      [128n, "028000"],
      [255n, "02ff00"],
      [256n, "020001"],
      [32767n, "02ff7f"],
      [32768n, "03008000"],
      [8388607n, "03ffff7f"],
      [8388608n, "0400008000"],
      [864000n, "03002f0d"],
      [2_000_000n, "0380841e"],
      [2147483647n, "04ffffff7f"],
      [2147483648n, "050000008000"],
      [4294967295n, "05ffffffff00"],
    ];
    for (const [value, hex] of cases) {
      expect(bytesToHex(pushInt(value)), `pushInt(${value})`).toBe(hex);
    }
  });
});

describe("rejections and mainnet guards", () => {
  const buyer = new Uint8Array(32).fill(0xa1);
  const seller = new Uint8Array(32).fill(0xb1);
  const treasurySpkBytes = hexToBytes(`000020${"cc".repeat(32)}ac`);
  const base = {
    buyer,
    seller,
    treasurySpk: treasurySpkBytes,
    network: CHANNEL_NETWORK_BYTE_TESTNET,
    timeoutDaa: 864000n,
    maxMinerFee: 2_000_000n,
  };

  it("rejects illegal constructor arguments the same way silverc does", () => {
    expect(() => renderChannelRedeem({ ...base, timeoutDaa: 2n ** 32n })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, timeoutDaa: -1n })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, maxMinerFee: 2n ** 63n })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, maxMinerFee: -(2n ** 63n) })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, buyer: new Uint8Array(31) })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, seller: new Uint8Array(33) })).toThrow(ConfigurationError);
  });

  it("rejects mistyped constructor arguments with ConfigurationError", () => {
    const asBytes = (value: unknown) => value as Uint8Array;
    const asBig = (value: unknown) => value as bigint;
    expect(() => renderChannelRedeem({ ...base, timeoutDaa: asBig(864000) })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, timeoutDaa: asBig(Number.NaN) })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, maxMinerFee: asBig(2_000_000) })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, maxMinerFee: asBig(Number.NaN) })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, buyer: asBytes("a".repeat(32)) })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, buyer: asBytes(Array(32).fill(0xa1)) })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, seller: asBytes("b".repeat(32)) })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, seller: asBytes(Array(32).fill(0xb1)) })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, treasurySpk: asBytes(Array.from(treasurySpkBytes)) })).toThrow(
      ConfigurationError,
    );
  });

  it("refuses any network byte other than testnet-10 0x02, including mainnet 0x01", () => {
    expect(() => renderChannelRedeem({ ...base, network: 0x01 })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, network: 0 })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, network: 3 })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, network: 256 })).toThrow(ConfigurationError);
    expect(() => renderChannelRedeem({ ...base, network: 2.5 })).toThrow(ConfigurationError);
  });

  it("encodes kaspa: (mainnet) and kaspatest: addresses and refuses any other prefix", () => {
    expect(p2pkAddress("kaspa:", buyer)).toMatch(/^kaspa:q/);
    expect(addressFromPayload("kaspa:", ADDRESS_VERSION_SCRIPT_HASH, buyer)).toMatch(/^kaspa:p/);
    const redeem = renderChannelRedeem(base);
    expect(p2shAddress(redeem, "kaspa:")).toMatch(/^kaspa:p/);
    expect(BuyerKey.fromHex("11".repeat(32), "kaspa:").address).toMatch(/^kaspa:q/);
    const mainnetAddress = p2pkAddress("kaspa:", buyer);
    expect(decodeP2pkAddress(mainnetAddress).publicKey).toEqual(buyer);
    for (const prefix of ["kaspasim:", "kaspadev:", "bitcoin:"]) {
      expect(() => p2pkAddress(prefix, buyer)).toThrow(ConfigurationError);
      expect(() => addressFromPayload(prefix, ADDRESS_VERSION_PUBKEY, buyer)).toThrow(/kaspatest/);
      expect(() => BuyerKey.fromHex("11".repeat(32), prefix)).toThrow(ConfigurationError);
    }
  });

  it("refuses the mainnet network byte 0x01 unless allowMainnet is set", () => {
    expect(() => renderChannelRedeem({ ...base, network: 0x01 })).toThrow(/opt-in/);
    const mainnet = renderChannelRedeem({ ...base, network: 0x01 }, { allowMainnet: true });
    const testnet = renderChannelRedeem(base);
    expect(mainnet.length).toBe(testnet.length);
    expect(bytesToHex(mainnet)).not.toBe(bytesToHex(testnet));
    expect(() => renderChannelRedeem({ ...base, network: 0x03 }, { allowMainnet: true })).toThrow(ConfigurationError);
  });
});

describe("addressFromPayload versions and payload lengths", () => {
  const schnorr = new Uint8Array(32).fill(0xa1);
  const ecdsa = new Uint8Array(33).fill(0x02);
  ecdsa[0] = 0x02;
  const scriptHash = new Uint8Array(32).fill(0xc3);
  const prefix = "kaspatest:";

  it("encodes the three known versions with matching payload lengths", () => {
    expect(addressFromPayload(prefix, ADDRESS_VERSION_PUBKEY, schnorr)).toBe(p2pkAddress(prefix, schnorr));
    const ecdsaAddr = addressFromPayload(prefix, ADDRESS_VERSION_PUBKEY_ECDSA, ecdsa);
    expect(ecdsaAddr.startsWith(prefix)).toBe(true);
    expect(addressFromPayload(prefix, ADDRESS_VERSION_PUBKEY_ECDSA, ecdsa)).toBe(ecdsaAddr);
    const p2shAddr = addressFromPayload(prefix, ADDRESS_VERSION_SCRIPT_HASH, scriptHash);
    expect(p2shAddr.startsWith("kaspatest:p")).toBe(true);
    expect(addressFromPayload(prefix, ADDRESS_VERSION_SCRIPT_HASH, scriptHash)).toBe(p2shAddr);
  });

  it("rejects a payload of the wrong length or type, and any unknown version", () => {
    expect(() => addressFromPayload(prefix, ADDRESS_VERSION_PUBKEY, new Uint8Array(31))).toThrow(ConfigurationError);
    expect(() => addressFromPayload(prefix, ADDRESS_VERSION_PUBKEY, new Uint8Array(33))).toThrow(ConfigurationError);
    expect(() => addressFromPayload(prefix, ADDRESS_VERSION_PUBKEY_ECDSA, new Uint8Array(32))).toThrow(
      ConfigurationError,
    );
    expect(() => addressFromPayload(prefix, ADDRESS_VERSION_PUBKEY_ECDSA, new Uint8Array(34))).toThrow(
      ConfigurationError,
    );
    expect(() => addressFromPayload(prefix, ADDRESS_VERSION_SCRIPT_HASH, new Uint8Array(31))).toThrow(
      ConfigurationError,
    );
    expect(() => addressFromPayload(prefix, ADDRESS_VERSION_SCRIPT_HASH, new Uint8Array(33))).toThrow(
      ConfigurationError,
    );
    expect(() => addressFromPayload(prefix, 2, schnorr)).toThrow(/unsupported address version/);
    expect(() => addressFromPayload(prefix, 7, schnorr)).toThrow(/unsupported address version/);
    expect(() => addressFromPayload(prefix, 9, schnorr)).toThrow(ConfigurationError);
    const plain = Array(32).fill(0xa1) as unknown as Uint8Array;
    expect(() => addressFromPayload(prefix, ADDRESS_VERSION_PUBKEY, plain)).toThrow(ConfigurationError);
  });
});

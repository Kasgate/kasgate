/**
 * Signed channel registration (`POST /v1/channels` `buyer_sig`) and the registration-answer checks.
 *
 * The first half needs no Kaspa WASM: the shared vector (tests/vectors/channel_open_v1.json, a copy of the Python
 * SDK's packages/buyer-sdk/tests/vectors/channel_open_v1.json) and the message/digest/signature helpers.
 * The second half drives ChannelBuyer (needs the official kaspa-wasm 2.1.0 via KASPA_WASM_PATH, like channel-open.test.ts).
 */
import { readFileSync } from "node:fs";
import { schnorr } from "@noble/curves/secp256k1.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, concatBytes, hexToBytes, utf8ToBytes } from "@noble/hashes/utils.js";
import { describe, expect, it } from "vitest";
import {
  BuyerKey,
  ChannelBuyer,
  type ChannelBuyerOptions,
  ChannelGatewayError,
  ChannelProtocolError,
  ChannelStateError,
  ConfigurationError,
  type ChannelOpenRecord,
  type ChannelSigner,
  type ChannelStore,
  type KaspaChannelWasm,
  channelOpenDigest,
  channelOpenIn,
  channelOpenMessage,
  createKeySigner,
  parseChannelOpenAnswer,
  parseRecordedChannelEcho,
  serializeChannelOpenIn,
  signChannelOpenIn,
} from "../src/index.js";
import {
  FakeChain,
  FakeGateway,
  LoggingStore,
  SLUG,
  VECTOR,
  type VectorCase,
  loadWasm,
  onCI,
  paramsBody,
  walletEntries,
  walletKey,
  wasmPath,
} from "./channel-helpers.js";

interface OpenVectorCase {
  name: string;
  digest: string;
  message_hex: string;
  message_utf8: string;
  signature: string;
  request_fields: {
    slug: string;
    funding_txid: string;
    output_index: number;
    buyer_pubkey: string;
    capacity_sompi: number;
    merchant_pubkey?: string;
  };
}

interface SignedOpenVector {
  aux_rand: string;
  buyer_private_key: string;
  buyer_pubkey: string;
  merchant_pubkey: string;
  merchant_private_key: string;
  tag: string;
  tag_hash: string;
  domain_line: string;
  network_line: string;
  cases: OpenVectorCase[];
}

const OPEN = JSON.parse(readFileSync(new URL("./vectors/channel_open_v1.json", import.meta.url), "utf8")) as SignedOpenVector;

function fieldsOf(c: OpenVectorCase) {
  const f = c.request_fields;
  return {
    slug: f.slug,
    fundingTxid: f.funding_txid,
    outputIndex: f.output_index,
    buyerPubkey: f.buyer_pubkey,
    capacitySompi: BigInt(f.capacity_sompi),
    ...(f.merchant_pubkey === undefined ? {} : { merchantPubkey: f.merchant_pubkey }),
  };
}

const GOOD = {
  slug: "slug-one",
  fundingTxid: "ab".repeat(32),
  outputIndex: 1,
  buyerPubkey: OPEN.buyer_pubkey,
  capacitySompi: 600_000_000n,
};

/** A signer over the vector's buyer key that needs no WASM (the transaction signing is never used here). */
function vectorSigner(): ChannelSigner {
  return createKeySigner({} as KaspaChannelWasm, BuyerKey.fromHex(OPEN.buyer_private_key));
}

describe("channel_open_v1 shared vector (Python SDK parity)", () => {
  it("has the pinned tag, domain and network lines and the three cases", () => {
    expect(OPEN.tag).toBe("KasGate-Channel-Open-v1");
    expect(bytesToHex(sha256(utf8ToBytes(OPEN.tag)))).toBe(OPEN.tag_hash);
    expect(OPEN.domain_line).toBe("kasgate-channel-open-v1");
    expect(OPEN.network_line).toBe("testnet-10");
    expect(OPEN.cases.map((c) => c.name)).toEqual([
      "without-merchant-pubkey",
      "with-merchant-pubkey",
      "output-index-zero-without-merchant-pubkey",
    ]);
    expect(bytesToHex(schnorr.getPublicKey(hexToBytes(OPEN.buyer_private_key)))).toBe(OPEN.buyer_pubkey);
    expect(bytesToHex(schnorr.getPublicKey(hexToBytes(OPEN.merchant_private_key)))).toBe(OPEN.merchant_pubkey);
  });

  for (const c of OPEN_CASES()) {
    describe(c.name, () => {
      it("builds the exact message bytes (8 LF-joined lines)", () => {
        const message = channelOpenMessage(fieldsOf(c));
        expect(bytesToHex(message)).toBe(c.message_hex);
        expect(new TextDecoder().decode(message)).toBe(c.message_utf8);
        const lines = c.message_utf8.split("\n");
        expect(lines).toHaveLength(8);
        expect(lines[0]).toBe("kasgate-channel-open-v1");
        expect(lines[1]).toBe("testnet-10");
        expect(lines[7]).toBe(c.request_fields.merchant_pubkey ?? "");
        // no merchant_pubkey: the message ends with exactly one LF (the empty 8th line); with one it ends with the key
        expect(c.message_utf8.endsWith("\n")).toBe(c.request_fields.merchant_pubkey === undefined);
        expect(c.message_utf8.endsWith("\n\n")).toBe(false);
      });

      it("computes the tagged digest SHA256(SHA256(tag)||SHA256(tag)||message)", () => {
        const tagHash = sha256(utf8ToBytes(OPEN.tag));
        expect(bytesToHex(sha256(concatBytes(tagHash, tagHash, hexToBytes(c.message_hex))))).toBe(c.digest);
        expect(bytesToHex(channelOpenDigest(fieldsOf(c)))).toBe(c.digest);
      });

      it("verifies the vector's BIP-340 signature over the digest, and only that digest", () => {
        const pub = hexToBytes(OPEN.buyer_pubkey);
        expect(c.signature).toMatch(/^[0-9a-f]{128}$/);
        expect(schnorr.verify(hexToBytes(c.signature), hexToBytes(c.digest), pub)).toBe(true);
        const other = OPEN.cases.find((o) => o.name !== c.name)!;
        expect(schnorr.verify(hexToBytes(c.signature), hexToBytes(other.digest), pub)).toBe(false);
      });

      it("reproduces the vector signature with the all-zero aux_rand", () => {
        const sig = schnorr.sign(hexToBytes(c.digest), hexToBytes(OPEN.buyer_private_key), hexToBytes(OPEN.aux_rand));
        expect(bytesToHex(sig)).toBe(c.signature);
      });

      it("a fresh signature from the SDK signer verifies and the body carries exactly the signed fields", async () => {
        const body = await signChannelOpenIn(vectorSigner(), fieldsOf(c));
        expect(body.buyer_sig).toMatch(/^[0-9a-f]{128}$/);
        expect(schnorr.verify(hexToBytes(body.buyer_sig), hexToBytes(c.digest), hexToBytes(OPEN.buyer_pubkey))).toBe(true);
        const json = JSON.parse(serializeChannelOpenIn(body)) as Record<string, unknown>;
        expect(json.merchant_pubkey).toBe(c.request_fields.merchant_pubkey);
        expect("merchant_pubkey" in json).toBe(c.request_fields.merchant_pubkey !== undefined);
        expect("expected_price_sompi" in json).toBe(false);
        expect(json.slug).toBe(c.request_fields.slug);
        expect(json.output_index).toBe(c.request_fields.output_index);
        expect(json.capacity_sompi).toBe(c.request_fields.capacity_sompi);
      });
    });
  }

  it("signing with and without merchant_pubkey gives different messages and digests, and signatures do not transfer", async () => {
    const without = OPEN.cases[0]!;
    const withKey = OPEN.cases[1]!;
    expect(without.message_hex).not.toBe(withKey.message_hex);
    expect(without.digest).not.toBe(withKey.digest);
    const pub = hexToBytes(OPEN.buyer_pubkey);
    // a signature made with the line empty must not verify for a request that names a key (and the reverse)
    expect(schnorr.verify(hexToBytes(without.signature), hexToBytes(withKey.digest), pub)).toBe(false);
    expect(schnorr.verify(hexToBytes(withKey.signature), hexToBytes(without.digest), pub)).toBe(false);
    const a = await signChannelOpenIn(vectorSigner(), fieldsOf(without));
    const b = await signChannelOpenIn(vectorSigner(), fieldsOf(withKey));
    expect(schnorr.verify(hexToBytes(a.buyer_sig), channelOpenDigest(fieldsOf(withKey)), pub)).toBe(false);
    expect(schnorr.verify(hexToBytes(b.buyer_sig), channelOpenDigest(fieldsOf(without)), pub)).toBe(false);
    // any other merchant key changes the digest too
    expect(bytesToHex(channelOpenDigest({ ...fieldsOf(withKey), merchantPubkey: "11".repeat(32) }))).not.toBe(withKey.digest);
  });
});

function OPEN_CASES(): OpenVectorCase[] {
  return OPEN.cases;
}

describe("channel open message validation (fail closed, nothing signed)", () => {
  it("rejects a malformed slug", () => {
    for (const slug of ["", "a", "ab\n", "a\nb-c", "Abc", "-abc", "abc-", "a b c", "a/b/c", "x".repeat(65), "ünï-code", 5 as unknown as string]) {
      expect(() => channelOpenMessage({ ...GOOD, slug }), JSON.stringify(slug)).toThrow(ChannelProtocolError);
    }
    expect(() => channelOpenMessage({ ...GOOD, slug: "abc" })).not.toThrow();
    expect(() => channelOpenMessage({ ...GOOD, slug: "a".repeat(64) })).not.toThrow();
    expect(() => channelOpenMessage({ ...GOOD, slug: "a-b" })).not.toThrow();
  });

  it("rejects malformed funding_txid, buyer_pubkey and merchant_pubkey hex (uppercase, short, long, LF, non-hex, empty)", () => {
    const bads = ["AB".repeat(32), "ab".repeat(31), "ab".repeat(33), "ab".repeat(31) + "a\n", "zz".repeat(32), "", " " + "ab".repeat(32)];
    for (const bad of bads) {
      expect(() => channelOpenMessage({ ...GOOD, fundingTxid: bad }), "txid " + bad).toThrow(ChannelProtocolError);
      expect(() => channelOpenMessage({ ...GOOD, buyerPubkey: bad }), "buyer " + bad).toThrow(ChannelProtocolError);
      expect(() => channelOpenMessage({ ...GOOD, merchantPubkey: bad }), "merchant " + bad).toThrow(ChannelProtocolError);
    }
  });

  it("rejects non-integer, out-of-range and mistyped output_index and capacity_sompi", () => {
    for (const outputIndex of [-1, 1.5, 2 ** 32, Number.NaN, Number.POSITIVE_INFINITY, "1" as unknown as number, true as unknown as number, 1n as unknown as number]) {
      expect(() => channelOpenMessage({ ...GOOD, outputIndex }), String(outputIndex)).toThrow(ChannelProtocolError);
    }
    for (const capacitySompi of [0n, -1n, 2n ** 63n, 5 as unknown as bigint, "5" as unknown as bigint, true as unknown as bigint]) {
      expect(() => channelOpenMessage({ ...GOOD, capacitySompi }), String(capacitySompi)).toThrow(ChannelProtocolError);
    }
    expect(() => channelOpenMessage({ ...GOOD, outputIndex: 0 })).not.toThrow();
    expect(() => channelOpenMessage({ ...GOOD, outputIndex: 2 ** 32 - 1, capacitySompi: 2n ** 63n - 1n })).not.toThrow();
  });

  it("omitting merchantPubkey signs an empty 8th line; an explicit undefined is the same", () => {
    const a = channelOpenMessage(GOOD);
    expect(new TextDecoder().decode(a).split("\n")[7]).toBe("");
    expect(bytesToHex(channelOpenMessage({ ...GOOD, merchantPubkey: undefined }))).toBe(bytesToHex(a));
  });

  it("signChannelOpenIn refuses a signer that is not the buyer key, a bad signature and a throwing signer", async () => {
    const real = vectorSigner();
    const wrongKey = createKeySigner({} as KaspaChannelWasm, walletKey());
    await expect(signChannelOpenIn(wrongKey, GOOD)).rejects.toThrow(/not the public key of the signing key/);
    const impostor = { publicKey: real.publicKey, signChannelOpenDigest: (d: Uint8Array) => wrongKey.signChannelOpenDigest(d) };
    await expect(signChannelOpenIn(impostor, GOOD)).rejects.toThrow(/invalid BIP-340 signature/);
    const short = { publicKey: real.publicKey, signChannelOpenDigest: () => new Uint8Array(63) };
    await expect(signChannelOpenIn(short, GOOD)).rejects.toThrow(ChannelProtocolError);
    const zero = { publicKey: real.publicKey, signChannelOpenDigest: () => new Uint8Array(64) };
    await expect(signChannelOpenIn(zero, GOOD)).rejects.toThrow(ChannelProtocolError);
    const boom = { publicKey: real.publicKey, signChannelOpenDigest: (): Uint8Array => { throw new Error("wallet locked"); } };
    await expect(signChannelOpenIn(boom, GOOD)).rejects.toThrow(/could not sign/);
    const bad = await signChannelOpenIn(real, { ...GOOD, slug: "ok-slug" }); // sanity: the real signer works
    expect(bad.buyer_sig).toHaveLength(128);
  });

  it("channelOpenIn requires a 128-hex buyer_sig and a strict integer expected price", () => {
    const sig = "ab".repeat(64);
    expect(() => channelOpenIn({ ...GOOD, buyerSig: sig })).not.toThrow();
    expect(() => channelOpenIn({ ...GOOD, buyerSig: undefined as unknown as string })).toThrow(ChannelProtocolError);
    expect(() => channelOpenIn({ ...GOOD, buyerSig: sig, expectedPriceSompi: 1.5 as unknown as bigint })).toThrow(ChannelProtocolError);
    expect(() => channelOpenIn({ ...GOOD, buyerSig: sig, expectedPriceSompi: "1000000" as unknown as bigint })).toThrow(ChannelProtocolError);
    expect(() => channelOpenIn({ ...GOOD, buyerSig: sig, expectedPriceSompi: true as unknown as bigint })).toThrow(ChannelProtocolError);
    const body = serializeChannelOpenIn(channelOpenIn({ ...GOOD, buyerSig: sig, merchantPubkey: "cd".repeat(32), expectedPriceSompi: 1_000_000n }));
    expect(body).toBe(
      '{"slug":"slug-one","funding_txid":"' + "ab".repeat(32) + '","output_index":1,"buyer_pubkey":"' + OPEN.buyer_pubkey +
        '","capacity_sompi":600000000,"buyer_sig":"' + sig + '","merchant_pubkey":"' + "cd".repeat(32) + '","expected_price_sompi":1000000}',
    );
  });

  it("parses the 201 answer and the 409 echo without trusting them", () => {
    const id = "cd".repeat(32);
    expect(parseChannelOpenAnswer(JSON.stringify({ channel_id: id, slug: "s", price_sompi: 5 }))).toEqual({ channelId: id, slug: "s", priceSompi: 5 });
    expect(parseChannelOpenAnswer(JSON.stringify({ channel_id: id }))).toEqual({ channelId: id, slug: undefined, priceSompi: undefined });
    expect(() => parseChannelOpenAnswer(JSON.stringify({ channel_id: "AB".repeat(32) }))).toThrow(ChannelProtocolError);
    expect(() => parseChannelOpenAnswer("nope")).toThrow(ChannelProtocolError);
    expect(parseRecordedChannelEcho(JSON.stringify({ error: "channel_exists", slug: "s", price_sompi: 7 }))).toEqual({ slug: "s", priceSompi: 7 });
    expect(parseRecordedChannelEcho(JSON.stringify({ detail: { error: "channel_exists", slug: "s", price_sompi: 7 } }))).toEqual({ slug: "s", priceSompi: 7 });
    expect(parseRecordedChannelEcho("<html>")).toEqual({ slug: undefined, priceSompi: undefined });
    expect(parseRecordedChannelEcho("[1]")).toEqual({ slug: undefined, priceSompi: undefined });
  });
});

// ------------------------------------------------------------------------------------------ ChannelBuyer

const FIRST = VECTOR.cases[0] as VectorCase;
const CAPACITY = 600_000_000n;
const PRICE = VECTOR.params.price_sompi as number;
const STATIC_MERCHANT = VECTOR.params.merchant_pubkey as string;
const PRIVATE_MERCHANT = OPEN.merchant_pubkey; // a different, valid x-only key: the per-channel key of a Private 402 endpoint

interface Rig {
  kaspa: KaspaChannelWasm;
  chain: FakeChain;
  gateway: FakeGateway;
  store: LoggingStore;
  buyer: ChannelBuyer;
}

function rig(overrides: Partial<ChannelBuyerOptions> = {}, params?: Record<string, unknown>): Rig {
  const kaspa = loadWasm();
  const chain = new FakeChain(kaspa, walletEntries(FIRST.entries), BigInt(FIRST.feerate));
  const gateway = new FakeGateway();
  if (params !== undefined) gateway.params = { status: 200, body: params };
  gateway.channelId = FIRST.expected.covenant_id;
  const store = new LoggingStore();
  const buyer = new ChannelBuyer({
    gatewayUrl: "https://gateway.example",
    signer: createKeySigner(kaspa, walletKey()),
    chain,
    store,
    maxCapacitySompi: 5_000_000_000n,
    kaspa,
    fetch: gateway.fetch,
    sleep: () => Promise.resolve(),
    ...overrides,
  });
  return { kaspa, chain, gateway, store, buyer };
}

function postedBody(r: Rig, index = 0): Record<string, unknown> {
  return JSON.parse(r.gateway.posted[index]!.body ?? "") as Record<string, unknown>;
}

/** Recompute the digest from what the request body says and verify its buyer_sig with the buyer key. */
function bodySignatureVerifies(body: Record<string, unknown>, merchantLine?: string | undefined): boolean {
  const digest = channelOpenDigest({
    slug: body.slug as string,
    fundingTxid: body.funding_txid as string,
    outputIndex: body.output_index as number,
    buyerPubkey: body.buyer_pubkey as string,
    capacitySompi: BigInt(body.capacity_sompi as number),
    merchantPubkey: merchantLine === undefined ? (body.merchant_pubkey as string | undefined) : merchantLine === "" ? undefined : merchantLine,
  });
  return schnorr.verify(hexToBytes(body.buyer_sig as string), digest, hexToBytes(body.buyer_pubkey as string));
}

describe.skipIf(wasmPath === undefined && !onCI)("ChannelBuyer: signed registration and answer checks", () => {
  if (onCI && (wasmPath === undefined || wasmPath === "")) {
    throw new Error("CI must set KASPA_WASM_PATH to the official kaspa-wasm32-sdk v2.1.0 nodejs/kaspa folder");
  }

  describe("what open() sends", () => {
    it("ordinary endpoint: buyer_sig over the digest, the static params merchant_pubkey sent and signed last, expected price", async () => {
      const r = rig();
      await expect(r.buyer.open(SLUG, CAPACITY)).resolves.toMatchObject({ status: "open" });
      expect(r.gateway.posted).toHaveLength(1);
      const body = postedBody(r);
      expect(Object.keys(body)).toEqual(["slug", "funding_txid", "output_index", "buyer_pubkey", "capacity_sompi", "buyer_sig", "merchant_pubkey", "expected_price_sompi"]);
      expect(body.buyer_sig).toMatch(/^[0-9a-f]{128}$/);
      expect(body.merchant_pubkey).toBe(STATIC_MERCHANT);
      expect(body.expected_price_sompi).toBe(PRICE);
      expect(Number.isInteger(body.expected_price_sompi)).toBe(true);
      expect(body.buyer_pubkey).toBe(r.buyer.buyerPubkey);
      expect(bodySignatureVerifies(body)).toBe(true);
      // the signature covers the key as sent: it does not verify for an empty last line or another key
      expect(bodySignatureVerifies(body, "")).toBe(false);
      expect(bodySignatureVerifies(body, PRIVATE_MERCHANT)).toBe(false);
      // the signed message is exactly the 8 lines of the approved format
      const lines = new TextDecoder().decode(channelOpenMessage({
        slug: SLUG, fundingTxid: FIRST.expected.record.funding_txid, outputIndex: 0, buyerPubkey: r.buyer.buyerPubkey, capacitySompi: CAPACITY, merchantPubkey: STATIC_MERCHANT,
      })).split("\n");
      expect(lines).toEqual(["kasgate-channel-open-v1", "testnet-10", SLUG, FIRST.expected.record.funding_txid, "0", r.buyer.buyerPubkey, "600000000", STATIC_MERCHANT]);
    });

    it("Private 402 endpoint: the per-channel merchant_pubkey of the params is funded against, sent and signed last", async () => {
      const r = rig({}, paramsBody({ merchant_pubkey: PRIVATE_MERCHANT }));
      r.gateway.posts = [(req) => ({ status: 201, body: { channel_id: r.chain.mined!.covenantId, slug: req.slug, price_sompi: PRICE } })];
      const record = await r.buyer.open(SLUG, CAPACITY);
      expect(record.status).toBe("open");
      expect(record.covenant_id).not.toBe(FIRST.expected.covenant_id); // a different key is a different covenant
      expect(record.params.merchant_pubkey).toBe(PRIVATE_MERCHANT);
      const body = postedBody(r);
      expect(body.merchant_pubkey).toBe(PRIVATE_MERCHANT);
      expect(bodySignatureVerifies(body)).toBe(true);
      expect(bodySignatureVerifies(body, STATIC_MERCHANT)).toBe(false);
      expect(bodySignatureVerifies(body, "")).toBe(false);
    });

    it("the signature is made with the channel's buyer key, so another key's signature is refused before sending", async () => {
      const wallet = createKeySigner(loadWasm(), walletKey());
      const other = createKeySigner({} as KaspaChannelWasm, BuyerKey.fromHex(OPEN.buyer_private_key));
      const r = rig({ signer: { ...wallet, signChannelOpenDigest: (d: Uint8Array) => other.signChannelOpenDigest(d) } });
      const error = await r.buyer.open(SLUG, CAPACITY).catch((e: unknown) => e);
      expect(error).toBeInstanceOf(ChannelProtocolError);
      expect((error as Error).message).toMatch(/invalid BIP-340 signature/);
      expect(r.gateway.posted).toHaveLength(0);
      expect((await r.store.load(FIRST.expected.covenant_id))?.status).toBe("funded"); // refundable
    });

    it("a signer without signChannelOpenDigest is refused at construction (nothing can be funded)", () => {
      const wallet = createKeySigner(loadWasm(), walletKey());
      const { signChannelOpenDigest: _omit, ...legacy } = wallet;
      expect(() => rig({ signer: legacy as unknown as ChannelSigner })).toThrow(ConfigurationError);
    });

    it("sends the same signed body on every not_found_retry", async () => {
      const r = rig();
      const retry = { status: 409, body: { error: "not_found_retry", message: "" } };
      r.gateway.posts = [retry, retry, { status: 201, body: { channel_id: "auto" } }];
      await r.buyer.open(SLUG, CAPACITY);
      expect(new Set(r.gateway.posted.map((c) => c.body)).size).toBe(1);
    });
  });

  describe("malformed input is refused before anything is funded", () => {
    for (const slug of ["", "a", "ab\n", "Bad-Slug", "-abc", "abc-", "a b", "a/b", "x".repeat(65)]) {
      it("slug " + JSON.stringify(slug), async () => {
        const r = rig();
        await expect(r.buyer.open(slug, CAPACITY)).rejects.toBeInstanceOf(ConfigurationError);
        expect(r.gateway.calls).toHaveLength(0);
        expect(r.chain.submits).toHaveLength(0);
        expect(await r.store.list()).toEqual([]);
      });
    }

    it("a malformed merchant_pubkey in the params (uppercase, short) never funds or signs", async () => {
      for (const bad of [PRIVATE_MERCHANT.toUpperCase(), "AB".repeat(32), "22".repeat(31), "22".repeat(33), "", 5]) {
        const r = rig({}, paramsBody({ merchant_pubkey: bad }));
        await expect(r.buyer.open(SLUG, CAPACITY), String(bad)).rejects.toBeInstanceOf(ChannelProtocolError);
        expect(r.chain.submits).toHaveLength(0);
        expect(r.gateway.posted).toHaveLength(0);
        expect(await r.store.list()).toEqual([]);
      }
    });

    it("keeps the spend caps: a price above maxSpendPerCallSompi funds nothing", async () => {
      const r = rig({ maxSpendPerCallSompi: BigInt(PRICE) - 1n });
      await expect(r.buyer.open(SLUG, CAPACITY)).rejects.toThrow(/exceeds maxSpendPerCallSompi/);
      expect(r.chain.submits).toHaveLength(0);
      expect(r.gateway.posted).toHaveLength(0);
    });
  });

  describe("201 answer must echo the slug and the params price", () => {
    const id = FIRST.expected.covenant_id;
    const cases: [string, Record<string, unknown>][] = [
      ["missing slug", { channel_id: id, price_sompi: PRICE }],
      ["missing price_sompi", { channel_id: id, slug: SLUG }],
      ["only channel_id", { channel_id: id }],
      ["null slug", { channel_id: id, slug: null, price_sompi: PRICE }],
      ["null price", { channel_id: id, slug: SLUG, price_sompi: null }],
      ["another slug", { channel_id: id, slug: "other-slug", price_sompi: PRICE }],
      ["slug differing in case", { channel_id: id, slug: SLUG.toUpperCase(), price_sompi: PRICE }],
      ["non-string slug", { channel_id: id, slug: 5, price_sompi: PRICE }],
      ["lower price", { channel_id: id, slug: SLUG, price_sompi: PRICE - 1 }],
      ["higher price", { channel_id: id, slug: SLUG, price_sompi: PRICE + 1 }],
      ["string price", { channel_id: id, slug: SLUG, price_sompi: String(PRICE) }],
      ["float price", { channel_id: id, slug: SLUG, price_sompi: PRICE + 0.5 }],
      ["boolean price", { channel_id: id, slug: SLUG, price_sompi: true }],
      ["array price", { channel_id: id, slug: SLUG, price_sompi: [PRICE] }],
    ];
    for (const [name, answer] of cases) {
      it("fails closed on " + name + " and leaves the funded channel recorded for a refund", async () => {
        const r = rig();
        r.gateway.posts = [{ status: 201, body: answer }];
        const error = await r.buyer.open(SLUG, CAPACITY).catch((e: unknown) => e);
        expect(error).toBeInstanceOf(ChannelProtocolError);
        expect((error as Error).message).toMatch(/refusing to send vouchers/);
        expect((error as Error).message).toContain("recorded locally");
        const stored = await r.store.load(id);
        expect(stored?.status).toBe("funded"); // never marked open: no voucher can be signed on it
        expect(r.store.log).not.toContain("save:open");
        expect(r.gateway.posted).toHaveLength(1);
      });
    }

    it("accepts the matching answer and records the channel as open", async () => {
      const r = rig();
      r.gateway.posts = [{ status: 201, body: { channel_id: id, slug: SLUG, price_sompi: PRICE } }];
      await expect(r.buyer.open(SLUG, CAPACITY)).resolves.toMatchObject({ status: "open", covenant_id: id });
      expect(r.store.log).toEqual(["save:funded", "save:funded", "save:open"]);
    });

    it("a matching slug and price with a different channel_id is still refused", async () => {
      const r = rig();
      r.gateway.posts = [{ status: 201, body: { channel_id: "ff".repeat(32), slug: SLUG, price_sompi: PRICE } }];
      await expect(r.buyer.open(SLUG, CAPACITY)).rejects.toThrow(/differs from the covenant id/);
      expect((await r.store.load(id))?.status).toBe("funded");
    });
  });

  describe("409 channel_exists is success only when it reports the same slug and price", () => {
    const exists = (extra: Record<string, unknown>) => ({ status: 409, body: { error: "channel_exists", message: "already registered", ...extra } });

    it("accepts a matching echo, plain or under detail", async () => {
      const a = rig();
      a.gateway.posts = [exists({ slug: SLUG, price_sompi: PRICE })];
      await expect(a.buyer.open(SLUG, CAPACITY)).resolves.toMatchObject({ status: "open" });
      const b = rig();
      b.gateway.posts = [{ status: 409, body: { detail: { error: "channel_exists", message: "", slug: SLUG, price_sompi: PRICE } } }];
      await expect(b.buyer.open(SLUG, CAPACITY)).resolves.toMatchObject({ status: "open" });
    });

    const bad: [string, Record<string, unknown>][] = [
      ["no slug or price (an old gateway)", {}],
      ["missing slug", { price_sompi: PRICE }],
      ["missing price", { slug: SLUG }],
      ["another slug", { slug: "other-slug", price_sompi: PRICE }],
      ["another price", { slug: SLUG, price_sompi: PRICE * 2 }],
      ["string price", { slug: SLUG, price_sompi: String(PRICE) }],
      ["float price", { slug: SLUG, price_sompi: PRICE + 0.25 }],
      ["boolean price", { slug: SLUG, price_sompi: true }],
      ["null slug", { slug: null, price_sompi: PRICE }],
    ];
    for (const [name, extra] of bad) {
      it("fails closed on " + name, async () => {
        const r = rig();
        r.gateway.posts = [exists(extra)];
        const error = await r.buyer.open(SLUG, CAPACITY).catch((e: unknown) => e);
        expect(error).toBeInstanceOf(ChannelProtocolError);
        expect((error as Error).message).toMatch(/refusing to send vouchers/);
        expect((await r.store.load(FIRST.expected.covenant_id))?.status).toBe("funded");
        expect(r.gateway.posted).toHaveLength(1); // no retry, no second registration
      });
    }

    it("a non-JSON 409 channel_exists body is not an echo", async () => {
      const r = rig();
      r.gateway.posts = [{ status: 409, body: "channel_exists" }];
      await expect(r.buyer.open(SLUG, CAPACITY)).rejects.toBeInstanceOf(ChannelGatewayError);
      expect((await r.store.load(FIRST.expected.covenant_id))?.status).toBe("funded");
    });

    it("other 409 codes keep their meaning (not_found_retry is retried, bad ones are gateway errors)", async () => {
      const r = rig();
      r.gateway.posts = [{ status: 409, body: { error: "slug_mismatch", message: "x", slug: SLUG, price_sompi: PRICE } }];
      await expect(r.buyer.open(SLUG, CAPACITY)).rejects.toMatchObject({ code: "slug_mismatch" });
      expect((await r.store.load(FIRST.expected.covenant_id))?.status).toBe("funded");
    });
  });

  describe("recover() uses the same signed path and echo checks", () => {
    async function crashed(params?: Record<string, unknown>): Promise<Rig> {
      const r = rig({}, params);
      r.gateway.posts = [new Error("connection reset")];
      await expect(r.buyer.open(SLUG, CAPACITY)).rejects.toThrow("connection reset");
      r.gateway.posts = [];
      return r;
    }

    it("signs the registration with the merchant_pubkey and price stored with the record, not today's params", async () => {
      const r = await crashed(paramsBody({ merchant_pubkey: PRIVATE_MERCHANT }));
      const stored = (await r.store.load(r.chain.mined!.covenantId!))!;
      expect(stored.params.merchant_pubkey).toBe(PRIVATE_MERCHANT);
      r.gateway.channelId = stored.covenant_id;
      // the gateway now serves other params (a new key and price): recovery must still send what the channel was funded with
      r.gateway.params = { status: 200, body: paramsBody({ merchant_pubkey: STATIC_MERCHANT, price_sompi: PRICE * 3 }) };
      r.gateway.posts = [(req) => ({ status: 201, body: { channel_id: stored.covenant_id, slug: req.slug, price_sompi: PRICE } })];
      const record = await r.buyer.recover(stored.covenant_id);
      expect(record.status).toBe("open");
      expect(r.gateway.posted).toHaveLength(2); // the attempt before the crash, then the recovery
      const body = postedBody(r, 1);
      expect(body.merchant_pubkey).toBe(PRIVATE_MERCHANT);
      expect(body.expected_price_sompi).toBe(PRICE);
      expect(bodySignatureVerifies(body)).toBe(true);
      expect(r.gateway.calls.filter((c) => c.method === "GET")).toHaveLength(1); // only the one before the crash
    });

    it("recovery on an ordinary endpoint sends the static key and verifies", async () => {
      const r = await crashed();
      const record = await r.buyer.recover(FIRST.expected.covenant_id);
      expect(record.status).toBe("open");
      expect(r.gateway.posted).toHaveLength(2);
      const body = postedBody(r, 1);
      expect(body.merchant_pubkey).toBe(STATIC_MERCHANT);
      expect(bodySignatureVerifies(body)).toBe(true);
    });

    it("recovery refuses a mismatched 201 and a mismatched or bare 409, keeping the record funded", async () => {
      for (const reply of [
        { status: 201, body: { channel_id: FIRST.expected.covenant_id, slug: "other-slug", price_sompi: PRICE } },
        { status: 201, body: { channel_id: FIRST.expected.covenant_id } },
        { status: 409, body: { error: "channel_exists", message: "", slug: SLUG, price_sompi: PRICE + 1 } },
        { status: 409, body: { error: "channel_exists", message: "" } },
      ]) {
        const r = await crashed();
        r.gateway.posts = [reply];
        await expect(r.buyer.recover(FIRST.expected.covenant_id)).rejects.toBeInstanceOf(ChannelProtocolError);
        expect((await r.store.load(FIRST.expected.covenant_id))?.status).toBe("funded");
      }
    });

    it("recovery accepts a matching 409 channel_exists", async () => {
      const r = await crashed();
      r.gateway.posts = [exists409()];
      await expect(r.buyer.recover(FIRST.expected.covenant_id)).resolves.toMatchObject({ status: "open" });
    });

    it("recovery refuses a stored record whose merchant_pubkey is not 64 lowercase hex before signing or sending", async () => {
      const r = await crashed();
      const stored = (await r.store.load(FIRST.expected.covenant_id))!;
      await r.store.save({ ...stored, params: { ...stored.params, merchant_pubkey: PRIVATE_MERCHANT.toUpperCase() } });
      // the bundled stores parse records strictly on load
      await expect(r.buyer.recover(stored.covenant_id)).rejects.toBeInstanceOf(ChannelStateError);
      expect(r.gateway.posted).toHaveLength(1); // only the attempt before the crash
    });

    it("a custom store that does not validate cannot make the SDK sign a malformed merchant_pubkey", async () => {
      const kaspa = loadWasm();
      const records = new Map<string, ChannelOpenRecord>();
      const raw: ChannelStore = {
        save: (rec) => Promise.resolve(void records.set(rec.covenant_id, rec)),
        load: (id) => Promise.resolve(records.get(id)),
        list: () => Promise.resolve([...records.values()]),
      };
      const r = rig({ store: raw, kaspa });
      r.gateway.posts = [new Error("connection reset")];
      await expect(r.buyer.open(SLUG, CAPACITY)).rejects.toThrow("connection reset");
      const stored = records.get(FIRST.expected.covenant_id)!;
      records.set(stored.covenant_id, { ...stored, params: { ...stored.params, merchant_pubkey: PRIVATE_MERCHANT.toUpperCase() } });
      r.gateway.posts = [];
      await expect(r.buyer.recover(stored.covenant_id)).rejects.toBeInstanceOf(ChannelProtocolError);
      expect(r.gateway.posted).toHaveLength(1); // only the attempt before the crash
      expect(records.get(stored.covenant_id)?.status).toBe("funded");
    });
  });
});

function exists409(): { status: number; body: unknown } {
  return { status: 409, body: { error: "channel_exists", message: "already registered", slug: SLUG, price_sompi: PRICE } };
}

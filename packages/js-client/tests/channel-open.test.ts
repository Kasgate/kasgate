/**
 * p2b: the JS channel buyer (params, open, register, recovery). Needs the official kaspa-wasm 2.1.0 (KASPA_WASM_PATH);
 * locally the suite skips without it, on GitHub Actions a missing path fails the job. No network, no funds.
 */
import { describe, expect, it } from "vitest";
import {
  ChannelBuyer,
  type ChannelBuyerOptions,
  ChannelCapacityError,
  ChannelGatewayError,
  ChannelNetworkError,
  ChannelProtocolError,
  ChannelStateError,
  ConfigurationError,
  InsufficientFundsError,
  type KaspaChannelWasm,
  MemoryChannelStore,
  buildFundingTx,
  channelOpenIn,
  createKeySigner,
  deriveChannelAddress,
  parseChannelParams,
  parseChannelRecord,
  serializeChannelOpenIn,
  serializeChannelRecord,
  verifyChannelParams,
} from "../src/index.js";
import { ChannelTransactionError } from "../src/errors.js";
import { hexToBytes } from "@noble/hashes/utils.js";
import {
  FakeChain,
  FakeGateway,
  LoggingStore,
  SLUG,
  TREASURY,
  VECTOR,
  type VectorCase,
  loadWasm,
  onCI,
  paramsBody,
  walletEntries,
  walletKey,
  wasmPath,
} from "./channel-helpers.js";

interface Rig {
  kaspa: KaspaChannelWasm;
  chain: FakeChain;
  gateway: FakeGateway;
  store: LoggingStore;
  sleeps: number[];
  buyer: ChannelBuyer;
}

function rig(entriesRaw: unknown[], overrides: Partial<ChannelBuyerOptions> = {}, feerate = 1n): Rig {
  const kaspa = loadWasm();
  const chain = new FakeChain(kaspa, walletEntries(entriesRaw), feerate);
  const gateway = new FakeGateway();
  const store = new LoggingStore();
  const sleeps: number[] = [];
  const buyer = new ChannelBuyer({
    gatewayUrl: "https://gateway.example/",
    signer: createKeySigner(kaspa, walletKey()),
    chain,
    store,
    maxCapacitySompi: 5_000_000_000n,
    kaspa,
    fetch: gateway.fetch,
    sleep: (ms) => {
      sleeps.push(ms);
      return Promise.resolve();
    },
    ...overrides,
  });
  return { kaspa, chain, gateway, store, sleeps, buyer };
}

const FIRST: VectorCase = VECTOR.cases[0] as VectorCase;

/** The vector's `register_body` is the legacy five-field body; drop what the signed registration adds. */
function withoutSignedFields(body: Record<string, unknown>): Record<string, unknown> {
  const { buyer_sig: sig, merchant_pubkey: _m, expected_price_sompi: _p, ...rest } = body;
  expect(sig).toMatch(/^[0-9a-f]{128}$/);
  return rest;
}

function primary(overrides: Partial<ChannelBuyerOptions> = {}): Rig {
  const r = rig(FIRST.entries, overrides, BigInt(FIRST.feerate));
  r.gateway.channelId = FIRST.expected.covenant_id;
  return r;
}

describe.skipIf(wasmPath === undefined && !onCI)("p2b channel buyer", () => {
  if (onCI && (wasmPath === undefined || wasmPath === "")) {
    throw new Error("CI must set KASPA_WASM_PATH to the official kaspa-wasm32-sdk v2.1.0 nodejs/kaspa folder");
  }

  describe("Python parity (tests/integration/channel_open.vector.json)", () => {
    for (const c of VECTOR.cases) {
      it(`${c.name}: the JS open transaction equals the Python ChannelBuyer's`, async () => {
        const kaspa = loadWasm();
        const chain = new FakeChain(kaspa, walletEntries(c.entries), BigInt(c.feerate));
        const gateway = new FakeGateway();
        gateway.channelId = c.expected.covenant_id;
        const store = new LoggingStore();
        const buyer = new ChannelBuyer({
          gatewayUrl: "https://gateway.example",
          signer: createKeySigner(kaspa, walletKey()),
          chain,
          store,
          maxCapacitySompi: 10_000_000_000n,
          maxNetworkFeeSompi: BigInt(c.max_network_fee_sompi),
          kaspa,
          fetch: gateway.fetch,
          sleep: () => Promise.resolve(),
        });
        expect(buyer.buyerPubkey).toBe(c.expected.buyer_pubkey);
        const record = await buyer.open(SLUG, BigInt(c.capacity_sompi));

        const e = c.expected;
        const sent = chain.submits[0];
        expect(sent).toBeDefined();
        expect(chain.submits).toHaveLength(1);
        expect(sent!.txid).toBe(e.txid);
        expect(record.covenant_id).toBe(e.covenant_id);
        expect(record.funding_txid).toBe(e.record.funding_txid);
        expect(record.output_index).toBe(e.record.output_index);
        expect(record.capacity_sompi).toBe(BigInt(e.record.capacity_sompi));
        expect(record.price_sompi).toBe(BigInt(e.record.price_sompi));
        expect(record.open_daa).toBe(BigInt(e.record.open_daa));
        expect(record.status).toBe(e.record.status);

        // the redeem script and channel address
        const verified = verifyChannelParams(parseChannelParams(JSON.stringify(VECTOR.params)));
        const derived = deriveChannelAddress(verified, hexToBytes(e.buyer_pubkey));
        expect(Buffer.from(derived.redeem).toString("hex")).toBe(e.redeem);
        expect(derived.address).toBe(e.channel_address);

        // every non-signature byte of the transaction, via the SDK's object form
        const tx = kaspa.Transaction.deserializeFromSafeJSON(sent!.serialized);
        const data = tx.serializeToObject() as unknown as Record<string, unknown>;
        const expectedTx = e.tx_without_signatures as {
          version: number;
          lockTime: number;
          subnetworkId: string;
          gas: number;
          payload: string;
          mass: number;
          inputs: { previousOutpoint: { transactionId: string; index: number }; sequence: number; sigOpCount: number; computeBudget: number; utxo: { amount: number } }[];
          outputs: { value: number; scriptPublicKey: { version: number; script: string }; covenant: { authorizingInput: number; covenantId: string } | null }[];
        };
        const got = data as unknown as {
          version: number;
          lockTime: bigint | number | string;
          subnetworkId: string;
          gas: bigint | number | string;
          payload: string;
          inputs: { transactionId: string; index: number; sequence: bigint | number | string; sigOpCount: number; computeBudget: number; signatureScript: string; utxo: { amount: bigint | number | string } }[];
          outputs: { value: bigint | number | string; scriptPublicKey: string; covenant: { authorizingInput: number; covenantId: unknown } | null }[];
        };
        expect(got.version).toBe(expectedTx.version);
        expect(BigInt(got.lockTime)).toBe(BigInt(expectedTx.lockTime));
        expect(got.subnetworkId).toBe(expectedTx.subnetworkId);
        expect(BigInt(got.gas)).toBe(BigInt(expectedTx.gas));
        expect(got.payload).toBe(expectedTx.payload);
        expect(got.inputs).toHaveLength(expectedTx.inputs.length);
        got.inputs.forEach((input, i) => {
          const want = expectedTx.inputs[i]!;
          expect(input.transactionId).toBe(want.previousOutpoint.transactionId);
          expect(input.index).toBe(want.previousOutpoint.index);
          expect(BigInt(input.sequence)).toBe(BigInt(want.sequence));
          expect(input.sigOpCount).toBe(want.sigOpCount);
          expect(input.computeBudget).toBe(want.computeBudget);
          expect(BigInt(input.utxo.amount)).toBe(BigInt(want.utxo.amount));
          const shape = e.signature_shape.inputs[i]!;
          expect(input.signatureScript.length / 2).toBe(shape.length);
          expect(input.signatureScript.slice(0, 2)).toBe(shape.prefix);
          expect(input.signatureScript.slice(-2)).toBe(shape.suffix);
        });
        expect(got.outputs).toHaveLength(expectedTx.outputs.length);
        got.outputs.forEach((output, i) => {
          const want = expectedTx.outputs[i]!;
          expect(BigInt(output.value)).toBe(BigInt(want.value));
          expect(String(output.scriptPublicKey)).toBe(want.scriptPublicKey.version.toString(16).padStart(4, "0") + want.scriptPublicKey.script);
          if (want.covenant === null) {
            expect(output.covenant ?? null).toBeNull();
          } else {
            expect(output.covenant?.authorizingInput).toBe(want.covenant.authorizingInput);
            expect(String(output.covenant?.covenantId)).toBe(want.covenant.covenantId);
          }
        });
        expect(tx.id.toString()).toBe(e.txid);

        // fee, change, mass and the register body
        const total = walletEntries(c.entries)
          .filter((u) => u.covenantId === null)
          .sort((a, b) => (a.amount === b.amount ? 0 : a.amount > b.amount ? -1 : 1))
          .slice(0, got.inputs.length)
          .reduce((s, u) => s + u.amount, 0n);
        const change = BigInt(got.outputs[1]!.value);
        expect(change).toBe(BigInt(e.change_sompi));
        expect(total - BigInt(c.capacity_sompi) - change).toBe(BigInt(e.fee_sompi));
        expect(BigInt(kaspa.calculateTransactionMass("testnet-10", tx))).toBe(BigInt(e.mass));
        expect(gateway.posted).toHaveLength(1);
        const body = JSON.parse(gateway.posted[0]!.body ?? "") as Record<string, unknown>;
        // the five legacy fields are the vector's register_body; the signed registration adds buyer_sig, the params
        // merchant_pubkey and expected_price_sompi (checked in channel-open-signed.test.ts; the vector file is unchanged)
        expect(withoutSignedFields(body)).toEqual(e.register_body);
        expect(body.merchant_pubkey).toBe(VECTOR.params.merchant_pubkey);
        expect(body.expected_price_sompi).toBe(VECTOR.params.price_sompi);
        expect(gateway.posted[0]!.body).toBe(
          `{"slug":"${SLUG}","funding_txid":"${e.txid}","output_index":0,"buyer_pubkey":"${e.buyer_pubkey}","capacity_sompi":${c.capacity_sompi},` +
            `"buyer_sig":"${String(body.buyer_sig)}","merchant_pubkey":"${String(VECTOR.params.merchant_pubkey)}","expected_price_sompi":${String(VECTOR.params.price_sompi)}}`,
        );
        // write-ahead record, then the located output, then the registered record
        expect(store.log).toEqual(["save:funded", "save:funded", "save:open"]);
      });
    }

    it("the fee cap case really clamps the feerate (fee at the cap, not at the estimate)", () => {
      const c = VECTOR.cases[2]!;
      expect(c.expected.fee_sompi).toBeLessThanOrEqual(c.max_network_fee_sompi);
      expect(c.expected.fee_sompi).toBeLessThan(c.feerate * c.expected.mass);
    });
  });

  describe("params: every pin is enforced before a sompi moves", () => {
    const negatives: [string, Record<string, unknown>, RegExp][] = [
      ["source_sha256", { source_sha256: "00".repeat(32) }, /source_sha256/],
      ["compiler_version", { compiler_version: "other-compiler" }, /compiler_version/],
      ["voucher_tag", { voucher_tag: "evil-tag" }, /voucher_tag/],
      ["timeout_daa (shorter)", { timeout_daa: 1000 }, /timeout_daa/],
      ["timeout_daa (longer)", { timeout_daa: 864_001 }, /timeout_daa/],
      ["max_miner_fee_sompi (higher)", { max_miner_fee_sompi: 2_000_001 }, /max_miner_fee_sompi/],
      ["max_miner_fee_sompi (lower)", { max_miner_fee_sompi: 1 }, /max_miner_fee_sompi/],
      ["mainnet network", { network: "mainnet" }, /mainnet/],
      ["unknown network", { network: "devnet" }, /testnet-10/],
      ["mainnet treasury", { treasury_address: "kaspa:qrsdls4p7fh6a59z75dsutyhm85akj87ylw6g9hx876a7ej7gnwz6h9n6ffl9" }, /mainnet|checksum|kaspatest/],
      ["garbage treasury", { treasury_address: "kaspatest:notanaddress" }, /treasury_address/],
      ["foreign prefix", { treasury_address: "bitcoin:abc" }, /kaspatest/],
      ["off-curve merchant key", { merchant_pubkey: "00".repeat(31) + "05" }, /merchant_pubkey/],
      ["short merchant key", { merchant_pubkey: "22".repeat(31) }, /merchant_pubkey/],
      ["uppercase merchant key", { merchant_pubkey: "AB".repeat(32) }, /merchant_pubkey/],
    ];
    for (const [name, override, message] of negatives) {
      it(`refuses ${name}: nothing is signed, stored or broadcast`, async () => {
        const r = primary();
        r.gateway.params = { status: 200, body: paramsBody(override) };
        await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow(message);
        await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toBeInstanceOf(ChannelProtocolError);
        expect(r.chain.submits).toHaveLength(0);
        expect(r.chain.utxoCalls).toHaveLength(0);
        expect(await r.store.list()).toHaveLength(0);
        expect(r.gateway.posted).toHaveLength(0);
      });
    }

    it("mainnet params parse but fail closed without the opt-in; unknown networks raise ChannelNetworkError", () => {
      const mainnet = parseChannelParams(JSON.stringify(paramsBody({ network: "mainnet" })));
      expect(mainnet.network).toBe("mainnet");
      expect(() => verifyChannelParams(mainnet)).toThrow(/opt-in/);
      expect(() => verifyChannelParams(mainnet)).toThrow(ChannelNetworkError);
      expect(() => parseChannelParams(JSON.stringify(paramsBody({ network: "kaspa:mainnet" })))).toThrow(ChannelNetworkError);
      expect(() => parseChannelParams(JSON.stringify(paramsBody({ network: "testnet-11" })))).toThrow(ChannelNetworkError);
      expect(() => verifyChannelParams({ ...parseChannelParams(JSON.stringify(paramsBody())), treasury_address: "kaspa:qq" })).toThrow(ChannelNetworkError);
    });

    it("the mainnet option is refused at construction unless allowMainnet is set", () => {
      expect(() => primary({ network: "mainnet" })).toThrow(ChannelNetworkError);
      expect(() => primary({ network: "kaspa:mainnet" })).toThrow(ChannelNetworkError);
      expect(() => primary({ network: "testnet-11" })).toThrow(ChannelNetworkError);
      expect(() => primary({ network: "testnet-10" })).not.toThrow();
    });

    it("a pinned expectedTreasuryAddress must match the gateway's", async () => {
      const other = "kaspatest:qp8n2k7uklxq4aegau7vawtptkgxsja4kt99lpv6krctwpq8tpc655cyvcmd3";
      const r = primary({ expectedTreasuryAddress: other });
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow(/pinned/);
      expect(r.chain.submits).toHaveLength(0);
      const ok = primary({ expectedTreasuryAddress: TREASURY });
      await expect(ok.buyer.open(SLUG, 600_000_000n)).resolves.toMatchObject({ status: "open" });
    });

    it("refuses a script-hash (non-P2PK) treasury", async () => {
      const r = primary();
      const p2sh = deriveChannelAddress(verifyChannelParams(parseChannelParams(JSON.stringify(paramsBody()))), hexToBytes("22".repeat(32))).address;
      r.gateway.params = { status: 200, body: paramsBody({ treasury_address: p2sh }) };
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toBeInstanceOf(ChannelProtocolError);
      expect(r.chain.submits).toHaveLength(0);
    });

    it("rejects malformed params: not JSON, wrong types, floats, unsafe or non-positive integers, missing fields", () => {
      expect(() => parseChannelParams("not json")).toThrow(ChannelProtocolError);
      expect(() => parseChannelParams("[]")).toThrow(ChannelProtocolError);
      for (const bad of [
        { timeout_daa: "864000" },
        { timeout_daa: 864000.5 },
        { timeout_daa: 0 },
        { timeout_daa: -1 },
        { price_sompi: 9007199254740993 },
        { price_sompi: null },
        { min_capacity_sompi: undefined },
        { merchant_pubkey: 5 },
        { treasury_address: undefined },
        { voucher_tag: undefined },
      ]) {
        expect(() => parseChannelParams(JSON.stringify(paramsBody(bad))), JSON.stringify(bad)).toThrow(ChannelProtocolError);
      }
      expect(parseChannelParams(JSON.stringify({ ...paramsBody(), extra_field: 1 })).timeout_daa).toBe(864_000n);
    });

    it("maps a non-200 params answer to ChannelGatewayError with status, code and detail", async () => {
      const r = primary();
      r.gateway.params = { status: 404, body: { detail: { error: "channels_disabled", message: "channels are off" } } };
      const error = await r.buyer.open(SLUG, 600_000_000n).catch((e: unknown) => e);
      expect(error).toBeInstanceOf(ChannelGatewayError);
      expect(error).toMatchObject({ status: 404, code: "channels_disabled", detail: "channels are off" });
      r.gateway.params = { status: 502, body: "<html>bad gateway</html>" };
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toMatchObject({ status: 502, code: "unknown" });
    });

    it("requests the params with the url-encoded slug", async () => {
      const r = primary();
      await r.buyer.fetchParams("a b/c");
      expect(r.gateway.calls[0]?.url).toBe("https://gateway.example/v1/channels/params?slug=a%20b%2Fc");
    });
  });

  describe("capacity checks and the caller's circuit breaker", () => {
    it("requires maxCapacitySompi (a positive bigint)", () => {
      for (const bad of [undefined, 0n, -1n, 5, 2n ** 63n]) {
        expect(() => primary({ maxCapacitySompi: bad as unknown as bigint })).toThrow(ConfigurationError);
      }
    });

    it("refuses a capacity above the cap before any request", async () => {
      const r = primary({ maxCapacitySompi: 599_999_999n });
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toBeInstanceOf(ChannelCapacityError);
      expect(r.gateway.calls).toHaveLength(0);
      expect(r.chain.utxoCalls).toHaveLength(0);
    });

    it("accepts a capacity exactly at the cap", async () => {
      const r = primary({ maxCapacitySompi: 600_000_000n });
      await expect(r.buyer.open(SLUG, 600_000_000n)).resolves.toMatchObject({ status: "open" });
    });

    it("refuses a capacity below the gateway minimum", async () => {
      const r = primary();
      await expect(r.buyer.open(SLUG, 499_999_999n)).rejects.toThrow(/at least 500000000/);
      expect(r.chain.submits).toHaveLength(0);
    });

    it("refuses a price above maxSpendPerCallSompi, and a capacity that cannot pay one call", async () => {
      const r = primary({ maxSpendPerCallSompi: 999_999n });
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toBeInstanceOf(ChannelCapacityError);
      const huge = primary();
      huge.gateway.params = { status: 200, body: paramsBody({ price_sompi: 599_000_000, min_capacity_sompi: 500_000_000 }) };
      await expect(huge.buyer.open(SLUG, 600_000_000n)).rejects.toThrow(ConfigurationError);
      expect(huge.chain.submits).toHaveLength(0);
    });

    it("validates capacity and slug types", async () => {
      const r = primary();
      await expect(r.buyer.open(SLUG, 6e8 as unknown as bigint)).rejects.toThrow(ConfigurationError);
      await expect(r.buyer.open(SLUG, 0n)).rejects.toThrow(ConfigurationError);
      await expect(r.buyer.open("", 600_000_000n)).rejects.toThrow(ConfigurationError);
      await expect(r.buyer.open("x".repeat(65), 600_000_000n)).rejects.toThrow(ConfigurationError);
    });

    it("an insufficient wallet raises InsufficientFundsError and commits nothing", async () => {
      const r = primary();
      await expect(r.buyer.open(SLUG, 1_990_000_000n)).rejects.toBeInstanceOf(InsufficientFundsError);
      expect(r.chain.submits).toHaveLength(0);
      expect(await r.store.list()).toHaveLength(0);
    });

    it("refuses a signer that is not testnet or whose key differs from its address", () => {
      const kaspa = loadWasm();
      const signer = createKeySigner(kaspa, walletKey());
      const base = { gatewayUrl: "https://g", chain: new FakeChain(kaspa, []), store: new MemoryChannelStore(), maxCapacitySompi: 1n, kaspa };
      expect(() => new ChannelBuyer({ ...base, signer: { ...signer, address: signer.address.replace("kaspatest:", "kaspa:") } })).toThrow(ConfigurationError);
      expect(() => new ChannelBuyer({ ...base, signer: { ...signer, publicKey: new Uint8Array(32).fill(7) } })).toThrow(ConfigurationError);
      expect(() => new ChannelBuyer({ ...base, signer: { ...signer, publicKey: new Uint8Array(31) } })).toThrow(ConfigurationError);
    });
  });

  describe("funding transaction", () => {
    const channel = () => deriveChannelAddress(verifyChannelParams(parseChannelParams(JSON.stringify(paramsBody()))), hexToBytes(FIRST.expected.buyer_pubkey));

    it("excludes covenant-bound wallet outputs", async () => {
      const kaspa = loadWasm();
      const entries = walletEntries(VECTOR.cases[1]!.entries);
      const plan = await buildFundingTx(kaspa, entries, createKeySigner(kaspa, walletKey()), channel().scriptPublicKey, 1_500_000_000n, 5n);
      const spent = plan.tx.serializeToObject().inputs.map((i) => `${i.transactionId}:${i.index}`);
      expect(spent).not.toContain(`${"03".repeat(32)}:2`);
      expect(plan.outputIndex).toBe(0);
    });

    it("uses finalize() for the txid: tx.id is stale before it", async () => {
      const kaspa = loadWasm();
      const plan = await buildFundingTx(kaspa, walletEntries(FIRST.entries), createKeySigner(kaspa, walletKey()), channel().scriptPublicKey, 600_000_000n, 1n);
      expect(plan.txId).toBe(FIRST.expected.txid);
      expect(plan.covenantId).toBe(FIRST.expected.covenant_id);
      expect(plan.mass).toBe(BigInt(FIRST.expected.mass));
      expect(plan.feeSompi).toBe(BigInt(FIRST.expected.fee_sompi));
    });

    it("refuses when the fee cannot fit under the cap", async () => {
      const kaspa = loadWasm();
      await expect(
        buildFundingTx(kaspa, walletEntries(FIRST.entries), createKeySigner(kaspa, walletKey()), channel().scriptPublicKey, 600_000_000n, 1n, { maxNetworkFeeSompi: 1000n }),
      ).rejects.toBeInstanceOf(ChannelTransactionError);
    });

    it("refuses a non-positive capacity and empty wallets", async () => {
      const kaspa = loadWasm();
      const signer = createKeySigner(kaspa, walletKey());
      await expect(buildFundingTx(kaspa, [], signer, channel().scriptPublicKey, 600_000_000n, 1n)).rejects.toBeInstanceOf(InsufficientFundsError);
      await expect(buildFundingTx(kaspa, [], signer, channel().scriptPublicKey, 0n, 1n)).rejects.toBeInstanceOf(ConfigurationError);
    });
  });

  describe("register: not_found_retry and rejection mapping", () => {
    const retry = { status: 409, body: { error: "not_found_retry", message: "not indexed yet" } };

    it("retries not_found_retry 409 up to 4 tries, 3 s apart", async () => {
      const r = primary();
      r.gateway.posts = [retry, retry, retry, { status: 201, body: { channel_id: "auto" } }];
      const record = await r.buyer.open(SLUG, 600_000_000n);
      expect(record.status).toBe("open");
      expect(r.gateway.posted).toHaveLength(4);
      expect(r.sleeps.filter((ms) => ms === 3000)).toHaveLength(3);
      expect(new Set(r.gateway.posted.map((c) => c.body)).size).toBe(1);
    });

    it("gives up after 4 tries, keeps the record funded and tells how to recover", async () => {
      const r = primary();
      r.gateway.posts = [retry];
      const error = await r.buyer.open(SLUG, 600_000_000n).catch((e: unknown) => e);
      expect(error).toBeInstanceOf(ChannelGatewayError);
      expect(error).toMatchObject({ status: 409, code: "not_found_retry" });
      expect((error as Error).message).toContain(`recover("${FIRST.expected.covenant_id}")`);
      expect(r.gateway.posted).toHaveLength(4);
      expect(r.sleeps.filter((ms) => ms === 3000)).toHaveLength(3);
      expect((await r.store.load(FIRST.expected.covenant_id))?.status).toBe("funded");
    });

    for (const [status, code] of [
      [422, "script_mismatch"],
      [422, "amount_mismatch"],
      [422, "below_min_capacity"],
      [422, "no_covenant_id"],
      [404, "channels_disabled"],
      [429, "rate_limited"],
    ] as const) {
      it(`maps ${status} ${code} to ChannelGatewayError without retrying`, async () => {
        const r = primary();
        r.gateway.posts = [{ status, body: { detail: { error: code, message: `m-${code}` } } }];
        const error = await r.buyer.open(SLUG, 600_000_000n).catch((e: unknown) => e);
        expect(error).toBeInstanceOf(ChannelGatewayError);
        expect(error).toMatchObject({ status, code, detail: `m-${code}` });
        expect(r.gateway.posted).toHaveLength(1);
        expect((await r.store.load(FIRST.expected.covenant_id))?.status).toBe("funded");
      });
    }

    it("treats 409 channel_exists as an idempotent success", async () => {
      const r = primary();
      r.gateway.posts = [{ status: 409, body: { error: "channel_exists", message: "already registered", slug: SLUG, price_sompi: 1_000_000 } }];
      await expect(r.buyer.open(SLUG, 600_000_000n)).resolves.toMatchObject({ status: "open" });
    });

    it("refuses a 201 whose channel_id differs, and a malformed 201", async () => {
      const a = primary();
      a.gateway.posts = [{ status: 201, body: { channel_id: "ff".repeat(32), slug: SLUG, price_sompi: 1_000_000 } }];
      await expect(a.buyer.open(SLUG, 600_000_000n)).rejects.toThrow(/differs from the covenant id/);
      const b = primary();
      b.gateway.posts = [{ status: 201, body: { channel_id: 5 } }];
      await expect(b.buyer.open(SLUG, 600_000_000n)).rejects.toThrow(/malformed POST/);
      const c = primary();
      c.gateway.posts = [{ status: 201, body: "nope" }];
      await expect(c.buyer.open(SLUG, 600_000_000n)).rejects.toThrow(/malformed POST/);
    });
  });

  describe("on-chain verification of the funded output", () => {
    it("polls until the output is accepted, then times out with a recover hint", async () => {
      const slow = primary();
      slow.chain.visibleAfterPolls = 3;
      await expect(slow.buyer.open(SLUG, 600_000_000n)).resolves.toMatchObject({ status: "open" });
      expect(slow.sleeps.filter((ms) => ms === 1000)).toHaveLength(3);

      const never = primary({ confirmTimeoutMs: 2500 });
      never.chain.neverMined = true;
      await expect(never.buyer.open(SLUG, 600_000_000n)).rejects.toThrow(/not seen at .* recover\(/);
      expect(never.gateway.posted).toHaveLength(0);
      expect((await never.store.load(FIRST.expected.covenant_id))?.status).toBe("funded");
    });

    it("refuses an output whose script or amount differs from the local compile", async () => {
      const a = primary();
      const realSubmit = a.chain.submit.bind(a.chain);
      a.chain.submit = async (s) => {
        const id = await realSubmit(s);
        a.chain.mined = { ...a.chain.mined!, scriptPublicKey: { version: 0, script: "aa20" + "00".repeat(32) + "87" } };
        return id;
      };
      await expect(a.buyer.open(SLUG, 600_000_000n)).rejects.toThrow(/script_public_key differs/);
      expect(a.gateway.posted).toHaveLength(0);

      const b = primary();
      const submitB = b.chain.submit.bind(b.chain);
      b.chain.submit = async (s) => {
        const id = await submitB(s);
        b.chain.mined = { ...b.chain.mined!, amount: 599_999_999n };
        return id;
      };
      await expect(b.buyer.open(SLUG, 600_000_000n)).rejects.toThrow(/amount differs/);
      expect(b.gateway.posted).toHaveLength(0);
    });

    it("refuses two UTXOs of the same covenant", async () => {
      const r = primary();
      const realUtxos = r.chain.utxos.bind(r.chain);
      r.chain.utxos = async (address) => {
        const list = await realUtxos(address);
        return address === walletKey().address ? list : [...list, ...list];
      };
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toBeInstanceOf(ChannelStateError);
    });
  });

  describe("crash recovery never double-funds", () => {
    it("crash before the broadcast: a second open is refused, recover rebroadcasts the SAME transaction", async () => {
      const r = primary();
      r.chain.failNextSubmit = new Error("process died");
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow("process died");
      expect(r.chain.submits).toHaveLength(0);
      const stored = await r.store.load(FIRST.expected.covenant_id);
      expect(stored?.status).toBe("funded");
      expect(stored?.funding_txid).toBe(FIRST.expected.txid);

      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toBeInstanceOf(ChannelStateError);
      expect(r.chain.submits).toHaveLength(0);
      expect(r.gateway.calls.filter((c) => c.method === "GET")).toHaveLength(1);

      const record = await r.buyer.recover(FIRST.expected.covenant_id);
      expect(record.status).toBe("open");
      expect(r.chain.submits.map((s) => s.txid)).toEqual([FIRST.expected.txid]);
      expect(r.gateway.posted).toHaveLength(1);
      await expect(r.buyer.open(SLUG, 600_000_000n)).resolves.toBeDefined();
    });

    it("a fresh process (new buyer, same store) recovers after a crash between broadcast and register", async () => {
      const r = primary();
      r.gateway.posts = [new Error("connection reset")];
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow("connection reset");
      expect(r.chain.submits).toHaveLength(1);
      expect((await r.store.load(FIRST.expected.covenant_id))?.status).toBe("funded");

      const gateway2 = new FakeGateway();
      gateway2.channelId = FIRST.expected.covenant_id;
      const buyer2 = new ChannelBuyer({
        gatewayUrl: "https://gateway.example",
        signer: createKeySigner(r.kaspa, walletKey()),
        chain: r.chain,
        store: r.store,
        maxCapacitySompi: 5_000_000_000n,
        kaspa: r.kaspa,
        fetch: gateway2.fetch,
        sleep: () => Promise.resolve(),
      });
      await expect(buyer2.open(SLUG, 600_000_000n)).rejects.toBeInstanceOf(ChannelStateError);
      const record = await buyer2.recover(FIRST.expected.covenant_id);
      expect(record).toMatchObject({ status: "open", funding_txid: FIRST.expected.txid, output_index: 0, open_daa: 5000n });
      expect(r.chain.submits).toHaveLength(1); // the UTXO was found: no rebroadcast
      expect(gateway2.posted).toHaveLength(1);
      expect(withoutSignedFields(JSON.parse(gateway2.posted[0]!.body ?? "") as Record<string, unknown>)).toEqual(FIRST.expected.register_body);
    });

    it("recover is idempotent: an open record is returned without any request", async () => {
      const r = primary();
      const opened = await r.buyer.open(SLUG, 600_000_000n);
      const calls = r.gateway.calls.length;
      const utxoCalls = r.chain.utxoCalls.length;
      await expect(r.buyer.recover(opened.covenant_id)).resolves.toEqual(opened);
      expect(r.gateway.calls).toHaveLength(calls);
      expect(r.chain.utxoCalls).toHaveLength(utxoCalls);
      expect(r.chain.submits).toHaveLength(1);
    });

    it("recover of an unknown channel and of another buyer's record is refused", async () => {
      const r = primary();
      await expect(r.buyer.recover("ab".repeat(32))).rejects.toBeInstanceOf(ChannelStateError);
      const opened = await r.buyer.open(SLUG, 600_000_000n);
      await r.store.save({ ...opened, status: "funded", buyer_pubkey: "cd".repeat(32) });
      await expect(r.buyer.recover(opened.covenant_id)).rejects.toThrow(/different buyer/);
    });

    it("recover repeats not_found_retry and tolerates channel_exists", async () => {
      const r = primary();
      r.gateway.posts = [new Error("down")];
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow("down");
      r.gateway.posts = [{ status: 409, body: { error: "not_found_retry", message: "" } }, { status: 409, body: { error: "channel_exists", message: "", slug: SLUG, price_sompi: 1_000_000 } }];
      await expect(r.buyer.recover(FIRST.expected.covenant_id)).resolves.toMatchObject({ status: "open" });
      expect(r.sleeps).toContain(3000);
    });

    it("a node txid that differs from the signed one is recorded and recover finishes the open", async () => {
      const r = primary();
      r.chain.submitIdOverride = "ee".repeat(32);
      const error = await r.buyer.open(SLUG, 600_000_000n).catch((e: unknown) => e);
      expect(error).toBeInstanceOf(ChannelTransactionError);
      expect((error as Error).message).toContain("recover(");
      expect((await r.store.load(FIRST.expected.covenant_id))?.funding_txid).toBe("ee".repeat(32));
      r.chain.submitIdOverride = undefined;
      const record = await r.buyer.recover(FIRST.expected.covenant_id);
      expect(record).toMatchObject({ status: "open", funding_txid: FIRST.expected.txid });
    });

    it("recover refuses a stored record whose params were tampered with", async () => {
      const r = primary();
      r.chain.failNextSubmit = new Error("died");
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toThrow("died");
      const stored = (await r.store.load(FIRST.expected.covenant_id))!;
      await r.store.save({ ...stored, params: { ...stored.params, timeout_daa: 1n } });
      await expect(r.buyer.recover(stored.covenant_id)).rejects.toThrow(/timeout_daa/);
      expect(r.chain.submits).toHaveLength(0);
    });

    it("never runs two opens at once on one buyer", async () => {
      const r = primary();
      const first = r.buyer.open(SLUG, 600_000_000n);
      await expect(r.buyer.open(SLUG, 600_000_000n)).rejects.toBeInstanceOf(ChannelStateError);
      await first;
      expect(r.chain.submits).toHaveLength(1);
    });
  });

  describe("ChannelOpenIn and the store codec", () => {
    const good = { slug: "slug-1", fundingTxid: "ab".repeat(32), outputIndex: 0, buyerPubkey: "cd".repeat(32), capacitySompi: 600_000_000n };

    it("is strict: the five fields plus the required buyer_sig, validated", () => {
      const withSig = { ...good, buyerSig: "ef".repeat(64) };
      expect(Object.keys(channelOpenIn(withSig))).toEqual(["slug", "funding_txid", "output_index", "buyer_pubkey", "capacity_sompi", "buyer_sig"]);
      for (const bad of [
        { slug: "" },
        { slug: "x".repeat(65) },
        { slug: "s" },
        { slug: "Bad-Slug" },
        { slug: "-bad-slug" },
        { slug: "bad-slug\n" },
        { buyerSig: "" },
        { buyerSig: "EF".repeat(64) },
        { buyerSig: "ef".repeat(63) },
        { merchantPubkey: "AB".repeat(32) },
        { merchantPubkey: "" },
        { expectedPriceSompi: 0n },
        { expectedPriceSompi: 5 as unknown as bigint },
        { fundingTxid: "AB".repeat(32) },
        { fundingTxid: "ab" },
        { outputIndex: -1 },
        { outputIndex: 1.5 },
        { outputIndex: 2 ** 32 },
        { buyerPubkey: "cd" },
        { capacitySompi: 0n },
        { capacitySompi: 2n ** 63n },
        { capacitySompi: 5 as unknown as bigint },
      ]) {
        expect(() => channelOpenIn({ ...withSig, ...bad }), JSON.stringify(bad, (_k, v: unknown) => (typeof v === "bigint" ? v.toString() : v))).toThrow(ChannelProtocolError);
      }
    });

    it("serializes the capacity as an exact integer literal", () => {
      const big = channelOpenIn({ ...good, buyerSig: "ef".repeat(64), capacitySompi: 2n ** 62n + 1n, expectedPriceSompi: 2n ** 62n + 3n });
      expect(serializeChannelOpenIn(big)).toContain('"capacity_sompi":4611686018427387905,');
      expect(serializeChannelOpenIn(big)).toMatch(/"expected_price_sompi":4611686018427387907\}$/);
    });

    it("round-trips a record and rejects corrupt ones", async () => {
      const r = primary();
      const record = await r.buyer.open(SLUG, 600_000_000n);
      const text = serializeChannelRecord(record);
      expect(parseChannelRecord(text)).toEqual(record);
      const body = JSON.parse(text) as Record<string, unknown>;
      for (const bad of [
        "nope",
        JSON.stringify({ ...body, version: 2 }),
        JSON.stringify({ ...body, status: "closed" }),
        JSON.stringify({ ...body, covenant_id: "xyz" }),
        JSON.stringify({ ...body, capacity_sompi: "0" }),
        JSON.stringify({ ...body, capacity_sompi: 600000000 }),
        JSON.stringify({ ...body, output_index: -1 }),
        JSON.stringify({ ...body, signed_tx: 5 }),
        JSON.stringify({ ...body, params: { ...(body.params as object), network: "testnet-11" } }),
        JSON.stringify({ ...body, params: { ...(body.params as object), network: "kaspa:mainnet" } }),
      ]) {
        expect(() => parseChannelRecord(bad)).toThrow(ChannelStateError);
      }
    });
  });
});

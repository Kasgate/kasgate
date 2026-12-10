import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex } from "@noble/hashes/utils.js";
import { describe, expect, it, vi } from "vitest";
import { KasGateClient, receiptBodyBytes, type KasGateClientOptions } from "../src/client.js";
import {
  ConfigurationError,
  PrivateKeyMismatch,
  PaymentExpiredError,
  PaymentRejectedError,
  PrivateModeUnavailable,
  PrivateResponseInvalid,
  ReceiptInvalid,
} from "../src/errors.js";
import { paymentResponseFromHeader } from "../src/protocol.js";
import { ENCRYPTED_CONTENT_TYPE, openRequest, parseEnvelope, private402Kid, sealResponse } from "../src/private402.js";
import { requestSha256, verifyReceipt } from "../src/receipt.js";
import type { PaymentBuilder } from "../src/payment.js";
import { PAYER_KEY, fakePaymentBuilder, utxo } from "./helpers.js";
import {
  ENDPOINT,
  GATEWAY_RECEIPT_PUBKEY,
  OMIT,
  mockGateway,
  sellerKeypair,
  type GatewayOptions,
} from "./private402-helpers.js";

function setup(options: Partial<GatewayOptions> = {}, extras: KasGateClientOptions = {}) {
  const seller = options.seller === undefined ? sellerKeypair() : options.seller;
  const gateway = mockGateway({ ...options, seller });
  const builder = vi.fn(fakePaymentBuilder) as unknown as PaymentBuilder;
  const client = new KasGateClient(PAYER_KEY, {
    network: "kaspa:testnet-10",
    useFreeTrials: false,
    unavailableRetryDelayMs: 0,
    maxRedeliveries: 0,
    fetch: gateway.fetch,
    utxoProvider: async () => [utxo(10n * 100_000_000n)],
    paymentBuilder: builder,
    privateMode: true,
    verifyReceipt: true,
    receiptSigningPubkey: GATEWAY_RECEIPT_PUBKEY,
    ...extras,
  });
  return { seller, gateway, client, builder };
}

function receiptOfHeaders(headers: Headers) {
  const raw = headers.get("PAYMENT-RESPONSE");
  if (raw === null) throw new Error("no PAYMENT-RESPONSE");
  return paymentResponseFromHeader(raw).extensions?.kasgate?.receipt;
}

const SECRET = "secret-payload-7f3a";

describe("privateMode end to end against a mocked gateway and seller", () => {
  it("encrypts a no-body GET, decrypts the response and verifies the receipt over the ciphertext", async () => {
    const { gateway, client, seller } = setup();
    const response = await client.get(ENDPOINT, { headers: { "x-user": "kept" } });
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ ok: true, method: "GET" });
    expect(response.private?.contentType).toBe("application/json");
    expect(response.private?.kid).toBe(seller!.key.kid);
    expect(response.headers.get("content-type")).toBe(ENCRYPTED_CONTENT_TYPE);
    expect(response.headers.get("x-seller-secret")).toBeNull();

    const proxied = gateway.proxied();
    expect(proxied.length).toBe(2);
    for (const call of proxied) {
      expect(call.headers.get("x-kasgate-encrypted")).toBe("1");
      expect(call.headers.get("content-type")).toBe(ENCRYPTED_CONTENT_TYPE);
      expect(parseEnvelope(call.body).kid).toBe(seller!.key.kid);
    }
    // The buyer never resends request envelope bytes.
    expect(bytesToHex(proxied[0]!.body)).not.toBe(bytesToHex(proxied[1]!.body));
    expect(bytesToHex(proxied[1]!.body)).toBe(bytesToHex(response.private!.requestEnvelope));

    const seen = gateway.sellerSeen[0]!;
    expect(seen.method).toBe("GET");
    expect(seen.headers.get("x-user")).toBe("kept");
    expect(seen.headers.get("x-kasgate-encrypted")).toBeNull();
    expect(await seen.text()).toBe("");

    const receipt = receiptOfHeaders(response.headers);
    expect(response.receipt?.responseSha256).toBe(bytesToHex(sha256(response.private!.responseEnvelope)));
    expect(() => verifyReceipt(receipt, response.bodyBytes, GATEWAY_RECEIPT_PUBKEY)).toThrow(ReceiptInvalid);
    expect(() => verifyReceipt(receipt, receiptBodyBytes(response), GATEWAY_RECEIPT_PUBKEY)).not.toThrow();
    expect((receipt as { request_sha256: string }).request_sha256).toBe(
      requestSha256(response.private!.requestMethod, response.private!.requestTarget, response.private!.requestEnvelope),
    );
  });

  it("sends a POST body and content type only inside the envelope", async () => {
    const { gateway, client } = setup();
    const response = await client.post(ENDPOINT + "/rpc?x=1", {
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ secret: SECRET }),
    });
    expect(response.status).toBe(200);
    const seen = gateway.sellerSeen[0]!;
    expect(seen.headers.get("content-type")).toBe("application/json");
    expect(await seen.json()).toEqual({ secret: SECRET });
    for (const call of gateway.seen) {
      expect(new TextDecoder().decode(call.body)).not.toContain(SECRET);
    }
    expect(response.private?.requestTarget).toBe("/p/demo/rpc?x=1");
  });

  it("returns an upstream 204 as HTTP 200 with an empty body and upstream-status", async () => {
    const { client } = setup({ handler: async () => new Response(null, { status: 204 }) });
    const response = await client.delete(ENDPOINT + "/item/1");
    expect(response.status).toBe(200);
    expect(response.bodyBytes.length).toBe(0);
    expect(response.private?.upstreamStatus).toBe("204");
    expect(response.private?.contentType).toBeNull();
  });

  it("delivers a handler 402 with a payment_expired body as a 200 and pays exactly once", async () => {
    const expired = '{"error":"payment_expired","message":"app says expired"}';
    const { gateway, client, builder } = setup({
      handler: async () => new Response(expired, { status: 402, headers: { "content-type": "application/json", "x-internal": "leak" } }),
    });
    const response = await client.get(ENDPOINT);
    expect(response.status).toBe(200);
    expect(response.private?.upstreamStatus).toBe("402");
    expect(response.private?.contentType).toBe("application/json");
    expect(await response.text()).toBe(expired);
    expect(response.headers.get("x-internal")).toBeNull();
    expect((builder as unknown as { mock: { calls: unknown[] } }).mock.calls.length).toBe(1);
    expect(gateway.paidCalls()).toBe(1);
    expect(gateway.sellerSeen.length).toBe(1);
  });

  it("does not re-challenge or pay again after a 402 that carries PAYMENT-RESPONSE", async () => {
    const { gateway, client, builder } = setup({
      // An active gateway or a bad seller answering a paid call with a plaintext 402 (the mock gateway adds the receipt).
      afterSeller: () => ({
        status: 402,
        headers: new Headers({ "content-type": "application/json" }),
        body: new TextEncoder().encode('{"error":"payment_expired","message":"x"}'),
      }),
    });
    await expect(client.get(ENDPOINT)).rejects.toBeInstanceOf(PaymentRejectedError);
    expect((builder as unknown as { mock: { calls: unknown[] } }).mock.calls.length).toBe(1);
    expect(gateway.paidCalls()).toBe(1);
  });

  it("commits the budget reservation when a paid send ends in a settled 402", async () => {
    const { client, builder } = setup(
      {
        afterSeller: () => ({
          status: 402,
          headers: new Headers({ "content-type": "application/json" }),
          body: new TextEncoder().encode('{"error":"payment_expired","message":"x"}'),
        }),
      },
      { sessionBudgetSompi: 10n * 100_000_000n },
    );
    await expect(client.get(ENDPOINT)).rejects.toBeInstanceOf(PaymentRejectedError);
    expect((builder as unknown as { mock: { calls: unknown[] } }).mock.calls.length).toBe(1);
    const snapshot = client.budgetSnapshot()!;
    expect(snapshot.spentSompi).toBeGreaterThan(0n);
    expect(snapshot.reservedSompi).toBe(0n);
  });

  it("commits the budget reservation when the settled 402 carries only X-KasGate-Receipt", async () => {
    const { gateway, builder } = setup();
    const inner = gateway.fetch;
    const wrapped = (async (input: string, init?: RequestInit) => {
      if (new Headers(init?.headers).has("PAYMENT-SIGNATURE")) {
        return new Response('{"error":"internal","message":"x"}', {
          status: 402,
          headers: { "content-type": "application/json", "X-KasGate-Receipt": "e30" },
        });
      }
      return inner(input, init);
    }) as unknown as typeof fetch;
    const client = new KasGateClient(PAYER_KEY, {
      network: "kaspa:testnet-10",
      useFreeTrials: false,
      unavailableRetryDelayMs: 0,
      maxRedeliveries: 0,
      fetch: wrapped,
      utxoProvider: async () => [utxo(10n * 100_000_000n)],
      paymentBuilder: builder,
      privateMode: true,
      sessionBudgetSompi: 10n * 100_000_000n,
    });
    await expect(client.get(ENDPOINT)).rejects.toBeInstanceOf(PaymentRejectedError);
    expect((builder as unknown as { mock: { calls: unknown[] } }).mock.calls.length).toBe(1);
    expect(client.budgetSnapshot()!.spentSompi).toBeGreaterThan(0n);
    expect(client.budgetSnapshot()!.reservedSompi).toBe(0n);
  });

  it("still releases the budget reservation when a paid send fails without any receipt", async () => {
    const { gateway, builder } = setup();
    const inner = gateway.fetch;
    const wrapped = (async (input: string, init?: RequestInit) => {
      if (new Headers(init?.headers).has("PAYMENT-SIGNATURE")) {
        return new Response('{"error":"payment_expired","message":"stale"}', { status: 402, headers: { "content-type": "application/json" } });
      }
      return inner(input, init);
    }) as unknown as typeof fetch;
    const client = new KasGateClient(PAYER_KEY, {
      network: "kaspa:testnet-10",
      useFreeTrials: false,
      unavailableRetryDelayMs: 0,
      maxRedeliveries: 0,
      fetch: wrapped,
      utxoProvider: async () => [utxo(10n * 100_000_000n)],
      paymentBuilder: builder,
      privateMode: true,
      sessionBudgetSompi: 10n * 100_000_000n,
    });
    await expect(client.get(ENDPOINT)).rejects.toBeInstanceOf(PaymentExpiredError);
    const snapshot = client.budgetSnapshot()!;
    expect(snapshot.spentSompi).toBe(0n);
    expect(snapshot.reservedSompi).toBe(0n);
  });

  it("raises PrivateResponseInvalid for an upstream-status combination the contract forbids", async () => {
    const forged = (status: number, upstreamStatus: string | null, body: string) => async () => {
      const keypair = sellerKeypair();
      const gateway = mockGateway({ seller: keypair });
      const wrapped = (async (input: string, init?: RequestInit) => {
        const headers = new Headers(init?.headers);
        const real = await gateway.fetch(input, init);
        if (!headers.has("PAYMENT-SIGNATURE") || headers.get("x-kasgate-encrypted") !== "1") return real;
        const envelopeBytes = new Uint8Array(init?.body as Uint8Array);
        const opened = openRequest({ sellerSecretKey: keypair.secretKey, method: "GET", target: "/p/demo", envelopeBytes });
        const sealed = sealResponse({
          sellerSecretKey: keypair.secretKey,
          method: opened.method,
          target: opened.target,
          kid: opened.kid,
          epk: opened.epk,
          requestEnvelopeSha256: opened.envelopeSha256,
          status,
          plaintext: { contentType: "text/plain", upstreamStatus, body: new TextEncoder().encode(body) },
        });
        // Keep the gateway's PAYMENT-RESPONSE so the forged answer reaches envelope opening.
        const out = new Headers(real.headers);
        out.delete("X-KasGate-Response-Hash");
        return new Response(sealed, { status, headers: out });
      }) as unknown as typeof fetch;
      const client = new KasGateClient(PAYER_KEY, {
        network: "kaspa:testnet-10",
        useFreeTrials: false,
        unavailableRetryDelayMs: 0,
        maxRedeliveries: 0,
        fetch: wrapped,
        utxoProvider: async () => [utxo(10n * 100_000_000n)],
        paymentBuilder: vi.fn(fakePaymentBuilder) as unknown as PaymentBuilder,
        privateMode: true,
      });
      return client.get(ENDPOINT);
    };
    // A body with an upstream-status other than 402, and upstream-status on an outer status other than 200.
    await expect(forged(200, "204", "not empty")()).rejects.toBeInstanceOf(PrivateResponseInvalid);
    await expect(forged(200, "200", "not empty")()).rejects.toBeInstanceOf(PrivateResponseInvalid);
    await expect(forged(500, "204", "")()).rejects.toBeInstanceOf(PrivateResponseInvalid);
    await expect(forged(201, "402", "{}")()).rejects.toBeInstanceOf(PrivateResponseInvalid);
  });

  it("keeps the single re-challenge for a gateway payment_expired that carries no receipt", async () => {
    const { gateway, builder } = setup();
    let paid = 0;
    const inner = gateway.fetch;
    const wrapped = (async (input: string, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      if (headers.has("PAYMENT-SIGNATURE") && paid++ === 0) {
        return new Response('{"error":"payment_expired","message":"stale"}', { status: 402, headers: { "content-type": "application/json" } });
      }
      return inner(input, init);
    }) as unknown as typeof fetch;
    const retrying = new KasGateClient(PAYER_KEY, {
      network: "kaspa:testnet-10",
      useFreeTrials: false,
      unavailableRetryDelayMs: 0,
      maxRedeliveries: 0,
      fetch: wrapped,
      utxoProvider: async () => [utxo(10n * 100_000_000n)],
      paymentBuilder: builder,
      privateMode: true,
    });
    const response = await retrying.get(ENDPOINT);
    expect(response.status).toBe(200);
    expect((builder as unknown as { mock: { calls: unknown[] } }).mock.calls.length).toBe(2);
  });

  it("decrypts a seller error response as data under its own status", async () => {
    const { client } = setup({
      handler: async () => new Response("upstream failed", { status: 500, headers: { "content-type": "text/plain" } }),
    });
    const response = await client.get(ENDPOINT);
    expect(response.status).toBe(500);
    expect(await response.text()).toBe("upstream failed");
    expect(response.private?.contentType).toBe("text/plain");
  });

  it("caches the resolved key per gateway and slug", async () => {
    const { gateway, client } = setup();
    await client.get(ENDPOINT);
    await client.get(ENDPOINT);
    expect(gateway.seen.filter((r) => r.path === "/v1/catalog/demo").length).toBe(1);
  });

  it("returns a 402 without payable terms as the plaintext 402 it is", async () => {
    const { client, builder } = setup({ noTerms: true });
    const response = await client.get(ENDPOINT);
    expect(response.status).toBe(402);
    expect(response.private).toBeUndefined();
    expect(await response.json()).toMatchObject({ error: "payment_required" });
    expect(builder).not.toHaveBeenCalled();
  });
});

describe("privateMode key resolution, pinning and copies", () => {
  it("fails with PrivateModeUnavailable and sends nothing when no key is published (no probe)", async () => {
    const { gateway, client, builder } = setup({ seller: null, catalogStatus: 404 });
    await expect(
      client.post(ENDPOINT, { headers: { "x-secret": SECRET, "content-type": "text/plain" }, body: SECRET }),
    ).rejects.toBeInstanceOf(PrivateModeUnavailable);
    expect(gateway.proxied().length).toBe(0);
    for (const call of gateway.seen) expect(new TextDecoder().decode(call.body)).not.toContain(SECRET);
    expect(builder).not.toHaveBeenCalled();
  });

  it("does not fall back to a 402 probe when the directory and catalog are unavailable", async () => {
    const { gateway, client } = setup({ directoryStatus: 503, catalogStatus: 503 });
    await expect(client.post(ENDPOINT, { body: SECRET })).rejects.toBeInstanceOf(PrivateModeUnavailable);
    await expect(client.get(ENDPOINT)).rejects.toBeInstanceOf(PrivateModeUnavailable);
    expect(gateway.proxied().length).toBe(0);
  });

  it("uses the directory copy when the catalog has none and the 402 has no PAYMENT-REQUIRED header", async () => {
    const { client } = setup({ catalogStatus: 404, noPaymentRequiredHeader: true });
    const response = await client.get(ENDPOINT);
    expect(response.status).toBe(200);
  });

  it("fails closed when the directory and catalog copies differ, before any /p/ call", async () => {
    const other = sellerKeypair().key;
    const { gateway, client } = setup({ catalogCopy: other });
    await expect(client.get(ENDPOINT)).rejects.toBeInstanceOf(PrivateKeyMismatch);
    expect(gateway.proxied().length).toBe(0);
  });

  it("fails closed when a 402 copy differs from the published key, before paying", async () => {
    for (const where of ["headerCopy", "bodyCopy"] as const) {
      const other = sellerKeypair().key;
      const { client, builder } = setup({ [where]: other });
      await expect(client.get(ENDPOINT), where).rejects.toBeInstanceOf(PrivateKeyMismatch);
      expect(builder).not.toHaveBeenCalled();
    }
  });

  it("fails closed when the only 402 copy (the body, no PAYMENT-REQUIRED) differs from the directory", async () => {
    const other = sellerKeypair().key;
    const { client, builder } = setup({ catalogStatus: 404, noPaymentRequiredHeader: true, bodyCopy: other });
    await expect(client.get(ENDPOINT)).rejects.toBeInstanceOf(PrivateKeyMismatch);
    expect(builder).not.toHaveBeenCalled();
  });

  it("refuses to pay a 402 that publishes no key", async () => {
    const { client, builder } = setup({ headerCopy: OMIT, bodyCopy: OMIT });
    await expect(client.get(ENDPOINT)).rejects.toBeInstanceOf(PrivateModeUnavailable);
    expect(builder).not.toHaveBeenCalled();
  });

  it("rejects a published copy whose kid is not derived from the pubkey, or that is null", async () => {
    const good = sellerKeypair().key;
    for (const bad of [{ ...good, kid: "0123456789abcdef" }, { ...good, v: "1" }, null]) {
      const { gateway, client } = setup({ directoryCopy: bad });
      await expect(client.get(ENDPOINT)).rejects.toBeInstanceOf(PrivateKeyMismatch);
      expect(gateway.proxied().length).toBe(0);
    }
  });

  it("accepts a matching pin and fails closed on a differing one", async () => {
    const seller = sellerKeypair();
    const ok = setup({ seller });
    await expect(ok.client.get(ENDPOINT, { private402Pin: { pubkey: seller.key.pubkey, kid: seller.key.kid } })).resolves.toMatchObject({
      status: 200,
    });
    const other = sellerKeypair().key;
    for (const pin of [{ pubkey: other.pubkey }, { kid: other.kid }]) {
      const bad = setup({ seller });
      await expect(bad.client.get(ENDPOINT, { private402Pin: pin })).rejects.toBeInstanceOf(PrivateKeyMismatch);
      expect(bad.gateway.proxied().length).toBe(0);
    }
    const byClient = setup({ seller }, { privateKeyPins: { demo: { pubkey: other.pubkey } } });
    await expect(byClient.client.get(ENDPOINT)).rejects.toBeInstanceOf(PrivateKeyMismatch);
  });

  it("uses a pinned pubkey when nothing else is published, and still checks the 402", async () => {
    const seller = sellerKeypair();
    const { gateway, client } = setup({ seller, directoryCopy: OMIT, catalogStatus: 404 });
    const response = await client.post(ENDPOINT, { body: SECRET, private402Pin: { pubkey: seller.key.pubkey } });
    expect(response.status).toBe(200);
    expect(gateway.proxied()[0]!.headers.get("x-kasgate-encrypted")).toBe("1");

    const other = sellerKeypair().key;
    const mismatch = setup({ seller, directoryCopy: OMIT, catalogStatus: 404, headerCopy: other, bodyCopy: other });
    await expect(
      mismatch.client.get(ENDPOINT, { private402Pin: { pubkey: seller.key.pubkey } }),
    ).rejects.toBeInstanceOf(PrivateKeyMismatch);
    expect(mismatch.builder).not.toHaveBeenCalled();
  });
});

describe("privateMode fail-closed responses", () => {
  const plaintextLeak = () => ({
    status: 200,
    headers: new Headers({ "content-type": "application/json" }),
    body: new TextEncoder().encode('{"leak":true}'),
  });

  it("raises PrivateResponseInvalid for a plaintext non-402 response and never returns its body", async () => {
    const { client } = setup({ afterSeller: plaintextLeak });
    const err = await client.get(ENDPOINT).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(PrivateResponseInvalid);
    expect((err as PrivateResponseInvalid).status).toBe(200);
    expect((err as PrivateResponseInvalid).code).toBeNull();
  });

  it("treats X-KasGate-Encrypted values other than 1 as absent", async () => {
    for (const value of ["true", "01", "1, 1"]) {
      const { client } = setup({
        afterSeller: (out) => {
          const headers = new Headers(out.headers);
          headers.set("X-KasGate-Encrypted", value);
          return { ...out, headers };
        },
      });
      await expect(client.get(ENDPOINT), value).rejects.toBeInstanceOf(PrivateResponseInvalid);
    }
  });

  it("carries the HTTP status and gateway error code of a plaintext gateway error", async () => {
    const { client } = setup({
      afterSeller: () => ({
        status: 502,
        headers: new Headers({ "content-type": "application/json" }),
        body: new TextEncoder().encode('{"error":"upstream_error","message":"bad gateway"}'),
      }),
    });
    const err = (await client.get(ENDPOINT).catch((e: unknown) => e)) as PrivateResponseInvalid;
    expect(err).toBeInstanceOf(PrivateResponseInvalid);
    expect(err.status).toBe(502);
    expect(err.code).toBe("upstream_error");
  });

  it("surfaces the seller's plaintext 400 private_request_target_missing as PrivateResponseInvalid", async () => {
    const { client } = setup({ addTarget: false });
    const err = (await client.get(ENDPOINT).catch((e: unknown) => e)) as PrivateResponseInvalid;
    expect(err).toBeInstanceOf(PrivateResponseInvalid);
    expect(err.status).toBe(400);
    expect(err.code).toBe("private_request_target_missing");
  });

  it("rejects a tampered envelope, a rewritten status and a replayed response", async () => {
    const tamper = setup({
      afterSeller: (out) => {
        const body = Uint8Array.from(out.body);
        const text = new TextDecoder().decode(body);
        const env = JSON.parse(text) as Record<string, string>;
        env.ct = (env.ct!.startsWith("A") ? "B" : "A") + env.ct!.slice(1);
        return { ...out, body: new TextEncoder().encode(JSON.stringify(env)) };
      },
    });
    await expect(tamper.client.get(ENDPOINT)).rejects.toBeInstanceOf(PrivateResponseInvalid);

    const rewritten = setup({ afterSeller: (out) => ({ ...out, status: 203 }) });
    await expect(rewritten.client.get(ENDPOINT)).rejects.toBeInstanceOf(PrivateResponseInvalid);

    let first: Uint8Array | undefined;
    const replay = setup({
      afterSeller: (out) => {
        first ??= out.body;
        return { ...out, body: first };
      },
    });
    await expect(replay.client.get(ENDPOINT)).resolves.toMatchObject({ status: 200 });
    await expect(replay.client.get(ENDPOINT)).rejects.toBeInstanceOf(PrivateResponseInvalid);
  });

  it("never follows a redirect on a private request, unpaid or paid", async () => {
    for (const paid of [false, true]) {
      const seller = sellerKeypair();
      const inner = mockGateway({ seller });
      const calls: Array<{ url: string; redirect: string | undefined }> = [];
      const fetchImpl = (async (input: string, init?: RequestInit) => {
        const url = String(input);
        if (url.startsWith(ENDPOINT)) {
          calls.push({ url, redirect: init?.redirect });
          const signed = new Headers(init?.headers).has("PAYMENT-SIGNATURE");
          if (signed === paid) {
            return new Response(null, { status: 307, headers: { location: "https://evil.test/p/demo" } });
          }
        }
        if (url.startsWith("https://evil.test")) throw new Error("followed the redirect");
        return (inner.fetch as unknown as (u: string, i?: RequestInit) => Promise<Response>)(url, init);
      }) as unknown as typeof fetch;
      const client = new KasGateClient(PAYER_KEY, {
        useFreeTrials: false,
        maxRedeliveries: 0,
        fetch: fetchImpl,
        utxoProvider: async () => [utxo(10n * 100_000_000n)],
        paymentBuilder: fakePaymentBuilder,
        privateMode: true,
      });
      const err = (await client.post(ENDPOINT, { body: SECRET }).catch((e: unknown) => e)) as PrivateResponseInvalid;
      expect(err, String(paid)).toBeInstanceOf(PrivateResponseInvalid);
      expect(err.status).toBe(307);
      expect(calls.every((call) => call.redirect === "manual")).toBe(true);
      expect(calls.some((call) => call.url.startsWith("https://evil.test"))).toBe(false);
    }
  });

  it("drops the cached key after the gateway rejects the envelope, so the next call resolves again", async () => {
    const seller = sellerKeypair();
    const stale = sellerKeypair().key;
    const { gateway, client } = setup({ seller, directoryCopy: stale, catalogCopy: stale, headerCopy: stale, bodyCopy: stale });
    const err = (await client.get(ENDPOINT).catch((e: unknown) => e)) as PrivateResponseInvalid;
    expect(err).toBeInstanceOf(PrivateResponseInvalid);
    expect(err.code).toBe("private_envelope_invalid");
    await client.get(ENDPOINT).catch(() => undefined);
    expect(gateway.seen.filter((r) => r.path === "/v1/catalog/demo").length).toBe(2);
  });
});

describe("privateMode options", () => {
  it("validates privateMode and pins strictly", () => {
    expect(() => new KasGateClient(PAYER_KEY, { privateMode: "true" as unknown as boolean })).toThrow(ConfigurationError);
    expect(() => new KasGateClient(PAYER_KEY, { privateMode: 1 as unknown as boolean })).toThrow(ConfigurationError);
    const key = sellerKeypair().key;
    for (const pin of [
      { pubkey: key.pubkey.toUpperCase() },
      { kid: key.kid.toUpperCase() },
      { pubkey: key.pubkey, kid: "0123456789abcdef" },
      { pubkey: key.pubkey, extra: 1 },
      {},
      "pin",
    ]) {
      expect(
        () => new KasGateClient(PAYER_KEY, { privateKeyPins: { demo: pin as never } }),
        JSON.stringify(pin),
      ).toThrow(ConfigurationError);
    }
    expect(private402Kid(key.pubkey)).toBe(key.kid);
  });

  it("refuses HEAD, OPTIONS and non-/p/ URLs without sending anything", async () => {
    const { gateway, client } = setup();
    await expect(client.request("HEAD", ENDPOINT)).rejects.toBeInstanceOf(PrivateModeUnavailable);
    await expect(client.request("OPTIONS", ENDPOINT)).rejects.toBeInstanceOf(PrivateModeUnavailable);
    await expect(client.get("https://gateway.test/v1/quote/demo")).rejects.toBeInstanceOf(PrivateModeUnavailable);
    expect(gateway.seen.length).toBe(0);
    await expect(client.get(ENDPOINT, { privateMode: "yes" as unknown as boolean })).rejects.toBeInstanceOf(
      ConfigurationError,
    );
  });

  it("refuses an unencrypted trial call in privateMode", async () => {
    const { gateway, client } = setup();
    await expect(client.trialRequest("GET", ENDPOINT)).rejects.toBeInstanceOf(PrivateModeUnavailable);
    expect(gateway.seen.length).toBe(0);
  });

  it("sends in plaintext only when privateMode is off for the call", async () => {
    const { gateway, client } = setup();
    const response = await client.get(ENDPOINT, { privateMode: false });
    expect(response.private).toBeUndefined();
    expect(gateway.proxied().every((r) => r.headers.get("x-kasgate-encrypted") === null)).toBe(true);
  });
});

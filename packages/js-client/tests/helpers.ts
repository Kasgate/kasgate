import { BuyerKey } from "../src/keys.js";
import type { PaymentBuilder } from "../src/payment.js";
import { computeFeeSplit, encodeHeader, type PaymentRequired } from "../src/protocol.js";

export const PAYER_KEY = "11".repeat(32);
export const MERCHANT_KEY = "22".repeat(32);
export const TREASURY_KEY = "33".repeat(32);

export const payer = BuyerKey.fromHex(PAYER_KEY);
export const merchant = BuyerKey.fromHex(MERCHANT_KEY);
export const treasury = BuyerKey.fromHex(TREASURY_KEY);

export const PRICE = 60_000_000n;
export const [MERCHANT_SOMPI, FEE_SOMPI] = computeFeeSplit(PRICE);
export const NONCE = "ab".repeat(16);
export const TX_ID = "cd".repeat(32);

export function futureExpiry(seconds = 120): string {
  return new Date(Date.now() + seconds * 1000).toISOString().replace(/Z$/, "+00:00");
}

export function challenge(overrides: Partial<PaymentRequired> = {}): PaymentRequired {
  return {
    x402Version: 2,
    scheme: "kaspa-exact-v1",
    network: "kaspa:testnet-10",
    asset: "KAS",
    amount: PRICE.toString(),
    payTo: merchant.address,
    platformFee: { feeTo: treasury.address, feeAmount: FEE_SOMPI.toString() },
    nonce: NONCE,
    expiresAt: futureExpiry(),
    ...overrides,
  };
}

export function requiredHeader(overrides: Partial<PaymentRequired> = {}): string {
  const body = challenge(overrides);
  return encodeHeader({
    x402Version: body.x402Version,
    scheme: body.scheme,
    network: body.network,
    asset: body.asset,
    amount: body.amount,
    payTo: body.payTo,
    platformFee: body.platformFee,
    nonce: body.nonce,
    expiresAt: body.expiresAt,
    ...(body.extra === undefined ? {} : { extra: body.extra }),
  });
}

export function envelopeHeader(overrides: Partial<PaymentRequired> = {}): string {
  const body = challenge(overrides);
  const entry = {
    scheme: body.scheme,
    network: body.network,
    asset: body.asset,
    amount: body.amount,
    payTo: body.payTo,
    platformFee: body.platformFee,
    nonce: body.nonce,
    expiresAt: body.expiresAt,
  };
  return encodeHeader({
    x402Version: 2,
    resource: { url: "https://gateway.test/p/demo", description: "" },
    accepts: [entry],
    ...entry,
  });
}

export function receiptHeader(txId = TX_ID, network = "kaspa:testnet-10"): string {
  return encodeHeader({
    txId,
    settled: true,
    network,
    usdValueAtSettlement: "1.23456789",
  });
}

export function jsonResponse(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
}

export function textResponse(status: number, body: string, headers: Record<string, string> = {}): Response {
  return new Response(body, { status, headers });
}

export function utxo(amount: bigint, index = 0) {
  return {
    outpoint: { transactionId: "aa".repeat(32), index },
    amount,
    address: payer.address,
  };
}

/** Test-only payment builder: a deterministic fake with the real output layout (no Kaspa SDK needed). */
export const fakePaymentBuilder: PaymentBuilder = (params) => {
  const txId = "ef".repeat(32);
  const rawTx = JSON.stringify({
    id: txId,
    outputs: [
      { value: params.merchantSompi.toString() },
      { value: params.feeSompi.toString() },
    ],
  });
  return {
    txId,
    rawTx,
    payerAddress: payer.address,
    merchantSompi: params.merchantSompi,
    feeSompi: params.feeSompi,
    networkFeeSompi: 2_000n,
    changeSompi: 0n,
    spentOutpoints: [],
  };
};

import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import {
  parseBuyerCreditStatus,
  parseCreditHeader,
  parseCreditStatusChallenge,
} from "../src/credit.js";
import {
  encodeHeader,
  parsePaymentRequired,
  parsePlatformFee,
  paymentRequiredFromHeader,
  paymentResponseFromHeader,
} from "../src/protocol.js";
import { parseDeliveryReceipt, verifyReceipt, type DeliveryReceipt } from "../src/receipt.js";
import { merchant, treasury, requiredHeader, NONCE, TX_ID, PRICE } from "./helpers.js";

const FIXTURE = fileURLToPath(new URL("../../../tests/fixtures/kasgate-receipt-v1/", import.meta.url));
const BODY = readFileSync(`${FIXTURE}body`);
const RECEIPT = JSON.parse(readFileSync(`${FIXTURE}receipt.json`, "utf8")) as DeliveryReceipt;
const PUBKEY = (JSON.parse(readFileSync(`${FIXTURE}keypair.json`, "utf8")) as { pubkey: string }).pubkey;

const CREDIT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa";
const MERCHANT_ID = "11111111-2222-3333-4444-555555555555";

const hint = {
  creditId: CREDIT_ID,
  kind: "failed_delivery_credit",
  txId: TX_ID,
  merchantId: MERCHANT_ID,
  creditSompi: "40000000",
  balanceSompi: "40000000",
  reason: "attempts_exhausted",
};

const creditItem = {
  credit_id: CREDIT_ID,
  tx_id: TX_ID,
  slug: "demo",
  credit_sompi: "40000000",
  shortfall_sompi: "0",
  reason: "attempts_exhausted",
  created_at: "2026-12-03T09:15:00+00:00",
};

const creditStatus = {
  merchant_id: MERCHANT_ID,
  credited_sompi: "0",
  credit_balance_sompi: "0",
  refundable_sompi: "0",
  credit_count: 0,
  credits: [],
  next_cursor: null,
};

const creditChallenge = {
  nonce: NONCE,
  message: "m",
  action: "credits",
  slug: "demo",
  merchant_id: MERCHANT_ID,
  payer_address: merchant.address,
  amount_sompi: "0",
  refund_id: null,
  expires_at: new Date(Date.now() + 60_000).toISOString(),
};

function b64(value: unknown): string {
  return Buffer.from(JSON.stringify(value), "utf8").toString("base64");
}

describe("response parsers ignore unknown keys and keep fields strict", () => {
  it("parsePlatformFee", () => {
    const fee = parsePlatformFee({ feeTo: treasury.address, feeAmount: "20000000", unexpected_field: "x" });
    expect(fee).toEqual({ feeTo: treasury.address, feeAmount: "20000000" });
    expect(() => parsePlatformFee({ feeAmount: "20000000" })).toThrow();
    expect(() => parsePlatformFee({ feeTo: treasury.address, feeAmount: 20000000 })).toThrow();
  });

  it("parsePaymentRequired", () => {
    const header = requiredHeader();
    const payload = JSON.parse(Buffer.from(header, "base64").toString("utf8")) as Record<string, unknown>;
    const parsed = parsePaymentRequired({ ...payload, unexpected_field: "x" });
    expect(parsed.nonce).toBe(NONCE);
    expect(parsed.amount).toBe(PRICE.toString());
    expect("unexpected_field" in parsed).toBe(false);
    expect(paymentRequiredFromHeader(encodeHeader({ ...payload, unexpected_field: "x" })).nonce).toBe(NONCE);
    expect(() => parsePaymentRequired({ ...payload, amount: undefined })).toThrow(/amount/);
    expect(() => parsePaymentRequired({ ...payload, amount: 60000000 })).toThrow(/amount/);
  });

  it("paymentResponseFromHeader", () => {
    const payload = {
      txId: TX_ID,
      settled: true,
      network: "kaspa:testnet-10",
      usdValueAtSettlement: "1.23456789",
      unexpected_field: "x",
    };
    const parsed = paymentResponseFromHeader(encodeHeader(payload));
    expect(parsed.txId).toBe(TX_ID);
    expect("unexpected_field" in parsed).toBe(false);
    expect(() => paymentResponseFromHeader(encodeHeader({ settled: true, network: "kaspa:testnet-10", usdValueAtSettlement: "1" }))).toThrow();
    expect(() => paymentResponseFromHeader(encodeHeader({ ...payload, settled: false }))).toThrow(/settled/);
  });

  it("parseCreditHeader / FailedDeliveryCreditHint", () => {
    const parsed = parseCreditHeader(b64({ ...hint, unexpected_field: true }));
    expect(parsed.error).toBeNull();
    expect(parsed.hint?.creditId).toBe(CREDIT_ID);
    expect(parsed.hint && "unexpected_field" in parsed.hint).toBe(false);
    expect(parseCreditHeader(b64({ ...hint, creditId: undefined })).hint).toBeNull();
    expect(parseCreditHeader(b64({ ...hint, creditSompi: 5 })).hint).toBeNull();
  });

  it("parseCreditStatusChallenge", () => {
    const parsed = parseCreditStatusChallenge({ ...creditChallenge, hold_sompi: "1", unexpected_field: "x" });
    expect(parsed.action).toBe("credits");
    expect("hold_sompi" in parsed).toBe(false);
    expect("unexpected_field" in parsed).toBe(false);
    expect(() => parseCreditStatusChallenge({ ...creditChallenge, nonce: undefined })).toThrow();
    expect(() => parseCreditStatusChallenge({ ...creditChallenge, amount_sompi: "5" })).toThrow();
  });

  it("parseBuyerCreditStatus and credit items", () => {
    const parsed = parseBuyerCreditStatus({ ...creditStatus, unexpected_field: 1 });
    expect(parsed.credit_count).toBe(0);
    expect("unexpected_field" in parsed).toBe(false);
    const withItem = parseBuyerCreditStatus({
      ...creditStatus,
      credit_count: 1,
      credits: [{ ...creditItem, unexpected_field: 1 }],
    });
    expect(withItem.credits[0]?.credit_id).toBe(CREDIT_ID);
    expect(withItem.credits[0] && "unexpected_field" in withItem.credits[0]).toBe(false);
    const { merchant_id: _missing, ...statusWithoutMerchant } = creditStatus;
    expect(() => parseBuyerCreditStatus(statusWithoutMerchant)).toThrow(/missing fields/);
    expect(() => parseBuyerCreditStatus({ ...creditStatus, credit_count: "1" })).toThrow();
    expect(() =>
      parseBuyerCreditStatus({
        ...creditStatus,
        credit_count: 1,
        credits: [{ ...creditItem, credit_sompi: 5 }],
      }),
    ).toThrow();
  });

  it("parseDeliveryReceipt and verifyReceipt use only canonical fields", () => {
    const inflated = { ...RECEIPT, unexpected_field: "x" };
    const parsed = parseDeliveryReceipt(inflated);
    expect(parsed.endpoint_slug).toBe(RECEIPT.endpoint_slug);
    expect("unexpected_field" in parsed).toBe(false);
    const verified = verifyReceipt(inflated, BODY, PUBKEY);
    if (!("txid" in verified)) throw new Error("expected an on-chain receipt");
    expect(verified.txid).toBe(RECEIPT.txid);
    expect("unexpected_field" in verified).toBe(false);
    const { txid: _txid, ...missing } = RECEIPT;
    expect(() => verifyReceipt(missing, BODY, PUBKEY)).toThrow();
    expect(() => verifyReceipt({ ...RECEIPT, response_status: "200" }, BODY, PUBKEY)).toThrow();
  });
});

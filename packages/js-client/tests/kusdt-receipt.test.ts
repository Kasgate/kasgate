import { describe, expect, it } from "vitest";
import { schnorr } from "@noble/curves/secp256k1.js";
import { sha256 } from "@noble/hashes/sha2.js";
import { bytesToHex, utf8ToBytes } from "@noble/hashes/utils.js";
import {
  MAINNET_KUSDT_COVENANT_ID,
  RECEIPT_SCHEME_V2,
  RECEIPT_TAG_V2,
  jcsDumps,
  requestSha256,
  taggedHash,
  verifyReceipt,
} from "../src/receipt.js";
import { ReceiptInvalid } from "../src/errors.js";

const TN10_KUSDT_COVENANT_ID = "a1d9fd1347128011ad0036b077949d63274d5d3b8ac8351776c30c945ef2c2fb";
const PRIVKEY = new Uint8Array(32).fill(7);
const PUBKEY_HEX = bytesToHex(schnorr.getPublicKey(PRIVKEY));
const TXID = "021cc1bc5bbf94404a736e308c674426eb4e0db8ccc3baa9cbdc2f103552ef04";

function signKusdtV2Receipt(bodyText = '{"ok":true}') {
  const body = utf8ToBytes(bodyText);
  const fields = {
    endpoint_slug: "pay/merchant-1",
    gateway_origin: "https://gw-testnet.kasgate.app",
    key_id: PUBKEY_HEX,
    kusdt_settlement: {
      amount_units: 1999550,
      covenant_id: TN10_KUSDT_COVENANT_ID,
      decimals: 6,
      network: "kaspa:testnet-10",
      output_index: 0,
      txid: TXID,
    },
    network: "kaspa:testnet-10",
    request_sha256: requestSha256("POST", "/v1/pay/sessions", ""),
    response_sha256: bytesToHex(sha256(body)),
    response_status: 200,
    scheme: RECEIPT_SCHEME_V2,
    settled_at: "2026-12-24T12:00:00.000Z",
    txid: TXID,
  };
  const digest = taggedHash(RECEIPT_TAG_V2, jcsDumps(fields));
  const sigHex = bytesToHex(schnorr.sign(digest, PRIVKEY));
  return { receipt: { ...fields, gateway_signature: sigHex }, body };
}

describe("kusdt_settlement v2 receipt verification", () => {
  it("verifies a gateway-signed kasgate-receipt-v2 with kusdt_settlement", () => {
    const { receipt, body } = signKusdtV2Receipt();
    const verified = verifyReceipt(receipt, body, PUBKEY_HEX, {
      requestMethod: "POST",
      requestTarget: "/v1/pay/sessions",
      requestBody: "",
      network: "kaspa:testnet-10",
      gatewayOrigin: "https://gw-testnet.kasgate.app",
    });
    expect("kusdt_settlement" in verified && verified.kusdt_settlement?.amount_units).toBe(1999550);
    expect("kusdt_settlement" in verified && verified.kusdt_settlement?.covenant_id).toBe(TN10_KUSDT_COVENANT_ID);
  });

  for (const [field, tampered] of [
    ["covenant_id", "f".repeat(64)],
    ["amount_units", 1999551],
    ["decimals", 8],
    ["output_index", 1],
    ["txid", "a".repeat(64)],
    ["network", "kaspa:mainnet"],
  ] as const) {
    it(`rejects tampered kusdt_settlement.${field}`, () => {
      const { receipt, body } = signKusdtV2Receipt();
      const bad = {
        ...receipt,
        kusdt_settlement: { ...receipt.kusdt_settlement, [field]: tampered },
      };
      expect(() =>
        verifyReceipt(bad, body, PUBKEY_HEX, {
          requestMethod: "POST",
          requestTarget: "/v1/pay/sessions",
          requestBody: "",
          network: "kaspa:testnet-10",
        }),
      ).toThrow(ReceiptInvalid);
    });
  }

  it("rejects mainnet covenant_id and extra fields", () => {
    const { receipt, body } = signKusdtV2Receipt();
    const badMainnet = {
      ...receipt,
      kusdt_settlement: { ...receipt.kusdt_settlement, covenant_id: MAINNET_KUSDT_COVENANT_ID },
    };
    expect(() =>
      verifyReceipt(badMainnet, body, PUBKEY_HEX, {
        network: "kaspa:testnet-10",
      }),
    ).toThrow(ReceiptInvalid);

    const badExtra = {
      ...receipt,
      kusdt_settlement: { ...receipt.kusdt_settlement, extra: "nope" },
    };
    expect(() =>
      verifyReceipt(badExtra, body, PUBKEY_HEX, {
        network: "kaspa:testnet-10",
      }),
    ).toThrow(ReceiptInvalid);
  });
});

describe("kusdt_settlement explicit null", () => {
  it("rejects an explicit kusdt_settlement: null", () => {
    const { receipt, body } = signKusdtV2Receipt();
    const withNull = { ...receipt, kusdt_settlement: null };
    expect(() => verifyReceipt(withNull, body, PUBKEY_HEX, { network: "kaspa:testnet-10" })).toThrow(ReceiptInvalid);
  });
});

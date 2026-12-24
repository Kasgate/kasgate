// Gateway-signed KasRelay receipts carry response_bytes: the JS SDK must keep it in the signed JCS body.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { ReceiptInvalid } from "../src/errors.js";
import {
  canonicalChannelReceipt,
  canonicalReceipt,
  isChannelReceipt,
  parseDeliveryReceipt,
  verifyReceipt,
} from "../src/receipt.js";

const vectors = JSON.parse(
  readFileSync(fileURLToPath(new URL("./vectors/kasrelay_response_bytes.json", import.meta.url)), "utf8"),
) as { body_b64: string; pubkey: string; receipts: Record<string, Record<string, unknown>> };
const body = new Uint8Array(Buffer.from(vectors.body_b64, "base64"));
const bind = {
  channelId: "44".repeat(32),
  sequence: 1,
  settledSompi: 50_000_000,
  requestMethod: "GET",
  requestTarget: "/p/kr-node",
  requestBody: new Uint8Array(),
};

function receipt(name: string): Record<string, unknown> {
  return { ...vectors.receipts[name] };
}

function verify(r: Record<string, unknown>, b: Uint8Array = body) {
  return verifyReceipt(r, b, vectors.pubkey, r.payment_kind === "channel" ? bind : {});
}

function canonical(r: Record<string, unknown>): Record<string, unknown> {
  const parsed = parseDeliveryReceipt(r);
  return isChannelReceipt(parsed) ? canonicalChannelReceipt(parsed) : canonicalReceipt(parsed);
}

describe("KasRelay response_bytes in gateway-signed receipts", () => {
  for (const name of ["onchain_v1", "onchain_v2", "channel_v1", "channel_v2"]) {
    it(`verifies gateway-signed ${name} with response_bytes`, () => {
      const r = receipt(name);
      expect(r.response_bytes).toBe(body.byteLength);
      expect(parseDeliveryReceipt(r).response_bytes).toBe(body.byteLength);
      expect(canonical(r).response_bytes).toBe(body.byteLength);
      expect(verify(r).response_bytes).toBe(body.byteLength);
      // Parsing from the raw JSON text keeps the field too.
      expect(verifyReceipt(JSON.stringify(r), body, vectors.pubkey, r.payment_kind === "channel" ? bind : {}).response_bytes).toBe(
        body.byteLength,
      );
    });

    it(`rejects a 1-byte body tamper for ${name}`, () => {
      const tampered = new Uint8Array(body);
      tampered[0] = (tampered[0] ?? 0) ^ 0x01;
      expect(() => verify(receipt(name), tampered)).toThrow(/response_sha256/);
    });
  }

  for (const name of ["onchain_v1_no_bytes", "onchain_v2_no_bytes"]) {
    it(`keeps ${name} without response_bytes unchanged`, () => {
      const r = receipt(name);
      expect(parseDeliveryReceipt(r).response_bytes).toBeUndefined();
      expect("response_bytes" in canonical(r)).toBe(false);
      expect(verify(r).response_bytes).toBeUndefined();
    });
  }

  for (const name of ["onchain_v1", "channel_v2"]) {
    it(`rejects a wrong response_bytes for ${name}`, () => {
      const r = receipt(name);
      r.response_bytes = body.byteLength + 1;
      expect(() => verify(r)).toThrow(/response_bytes/);
    });
  }

  for (const name of ["onchain_v2", "channel_v1"]) {
    it(`rejects ${name} with response_bytes stripped (signature covers it)`, () => {
      const r = receipt(name);
      delete r.response_bytes;
      expect(() => verify(r)).toThrow(/gateway_signature/);
    });
  }

  for (const bad of [true, false, -1, "43", 1.5, null]) {
    for (const name of ["onchain_v1", "channel_v1"]) {
      it(`rejects malformed response_bytes ${JSON.stringify(bad)} on ${name}`, () => {
        const r = receipt(name);
        r.response_bytes = bad;
        expect(() => parseDeliveryReceipt(r)).toThrow(ReceiptInvalid);
      });
    }
  }
});

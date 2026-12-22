/**
 * Shopify webhook HMAC verification: X-Shopify-Hmac-Sha256 = base64(HMAC-SHA256(app secret, raw body)).
 */

import { createHmac, timingSafeEqual } from "node:crypto";

export function computeShopifyHmac(secret, body) {
  const raw = Buffer.isBuffer(body) ? body : Buffer.from(String(body ?? ""), "utf8");
  return createHmac("sha256", Buffer.from(secret, "utf8")).update(raw).digest("base64");
}

export function verifyShopifyHmac(secret, header, body) {
  if (typeof secret !== "string" || secret === "") return false;
  if (typeof header !== "string") return false;
  const given = header.trim();
  // Canonical base64 of 32 bytes: 43 chars + "=".
  if (!/^[A-Za-z0-9+/]{43}=$/.test(given)) return false;
  const decoded = Buffer.from(given, "base64");
  if (decoded.length !== 32 || decoded.toString("base64") !== given) return false;
  const expected = createHmac("sha256", Buffer.from(secret, "utf8")).update(Buffer.isBuffer(body) ? body : Buffer.from(String(body ?? ""), "utf8")).digest();
  return timingSafeEqual(expected, decoded);
}

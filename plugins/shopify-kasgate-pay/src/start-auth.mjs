/**
 * Authentication of POST /shopify/payments/start.
 *
 * Shopify does not sign offsite payment session start requests, so the bridge requires a shared secret that a
 * trusted reverse proxy (or mTLS-terminating proxy) adds: "X-KasGate-Start-Secret: <secret>" or
 * "Authorization: Bearer <secret>". Compared in constant time.
 */

import { createHash, timingSafeEqual } from "node:crypto";

function digest(value) {
  return createHash("sha256").update(String(value), "utf8").digest();
}

export function presentedStartSecret(headers) {
  const direct = headers["x-kasgate-start-secret"];
  if (typeof direct === "string" && direct !== "") return direct.trim();
  const auth = headers["authorization"];
  if (typeof auth === "string") {
    const m = /^Bearer\s+(\S+)\s*$/i.exec(auth);
    if (m) return m[1];
  }
  return "";
}

/**
 * Returns "ok", "disabled" (no secret configured and unauthenticated start explicitly allowed outside production),
 * "not_configured" (fail closed) or "unauthorized".
 */
export function checkStartAuth(config, headers) {
  if (!config.startSecret) return config.allowUnauthenticatedStart ? "disabled" : "not_configured";
  const given = presentedStartSecret(headers);
  if (!given) return "unauthorized";
  return timingSafeEqual(digest(given), digest(config.startSecret)) ? "ok" : "unauthorized";
}

/** Client IP for rate limiting. X-Forwarded-For (first hop) is used only when TRUST_PROXY=true. */
export function clientIp(req, trustProxy) {
  if (trustProxy) {
    const xff = req.headers["x-forwarded-for"];
    const first = (Array.isArray(xff) ? xff[0] : xff || "").split(",")[0].trim();
    if (first) return first.slice(0, 64);
  }
  return req.socket?.remoteAddress || "unknown";
}

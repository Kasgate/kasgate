/**
 * KasGate webhook signature verification.
 *
 * The KasGate Gateway (apps/gateway/app/webhooks.py) delivers:
 *   X-KasGate-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>[,v1=<previous secret>]
 *   X-KasGate-Timestamp, X-KasGate-Event-Id, X-KasGate-Event-Type, X-KasGate-Delivery-Id, X-KasGate-Network
 */

import { createHmac, timingSafeEqual } from "node:crypto";

export const TOLERANCE_SECONDS = 300;
export const MAX_BODY_BYTES = 262144;
export const NETWORKS = ["kaspa:mainnet", "kaspa:testnet-10"];

export const PAY_EVENTS = ["payment.detected", "payment.confirmed", "settlement.completed", "payment.expired"];
export const LEGACY_PAY_EVENTS = ["pay.kas_confirmed", "pay.stablecoin_settled", "pay.reconciled", "pay.refund_created", "pay.refund_completed"];
export const OTHER_EVENTS = ["webhook.test"];

export function isAllowedEvent(type) {
  return PAY_EVENTS.includes(type) || LEGACY_PAY_EVENTS.includes(type) || OTHER_EVENTS.includes(type);
}

export function computeSignature(secret, timestamp, body) {
  const raw = Buffer.isBuffer(body) ? body : Buffer.from(String(body), "utf8");
  return createHmac("sha256", Buffer.from(secret, "utf8")).update(Buffer.concat([Buffer.from(`${timestamp}.`, "ascii"), raw])).digest("hex");
}

export function signatureHeader(secret, timestamp, body, previous = []) {
  return [`t=${timestamp}`, ...[secret, ...previous].map((k) => `v1=${computeSignature(k, timestamp, body)}`)].join(",");
}

export function parseSignatureHeader(header) {
  let timestamp = null;
  let sawTimestamp = false;
  const candidates = [];
  if (typeof header !== "string" || header.length === 0 || header.length > 1024) return { timestamp: null, candidates: [] };
  for (const part of header.split(",")) {
    const piece = part.trim();
    const eq = piece.indexOf("=");
    if (eq === -1) continue;
    const key = piece.slice(0, eq);
    const value = piece.slice(eq + 1);
    if (key === "t") {
      if (sawTimestamp || !/^[0-9]{1,12}$/.test(value)) return { timestamp: null, candidates: [] };
      sawTimestamp = true;
      timestamp = Number(value);
    } else if (key === "v1" && /^[0-9a-f]{64}$/.test(value)) {
      candidates.push(value);
    }
  }
  return { timestamp, candidates };
}

function safeEqualHex(a, b) {
  const ba = Buffer.from(a, "ascii");
  const bb = Buffer.from(b, "ascii");
  return ba.length === bb.length && timingSafeEqual(ba, bb);
}

/** Constant-time check that any v1 candidate matches any of the accepted secrets. */
export function matchesAny(secrets, timestamp, body, candidates) {
  let matched = false;
  for (const secret of secrets) {
    if (!secret) continue;
    const expected = computeSignature(secret, timestamp, body);
    for (const candidate of candidates) {
      if (safeEqualHex(expected, candidate)) matched = true;
    }
  }
  return matched;
}

function headerValue(headers, name) {
  const v = headers?.[name];
  if (Array.isArray(v)) return v.length === 1 ? String(v[0]).trim() : "";
  return typeof v === "string" ? v.trim() : undefined;
}

export function networkMatches(event, expected, networkHeader) {
  if (!NETWORKS.includes(expected)) return false;
  if (typeof networkHeader !== "string" || networkHeader !== expected) return false;
  if (event.network !== expected) return false;
  return typeof event.livemode === "boolean" && event.livemode === (expected === "kaspa:mainnet");
}

/**
 * Verify a delivery. Returns { ok, status, reason, event }.
 * status is 503 when no secret is configured, 401 for signature/replay/network failures, 400 for malformed envelopes.
 */
export function verifyKasgateWebhook({ secret, previousSecrets = [], headers, body, expectedNetwork = null, now = Math.floor(Date.now() / 1000) }) {
  const fail = (status, reason) => ({ ok: false, status, reason, event: null });
  if (!secret) return fail(503, "webhook_not_configured");
  const raw = Buffer.isBuffer(body) ? body : Buffer.from(String(body ?? ""), "utf8");
  if (raw.length === 0) return fail(400, "empty_body");
  if (raw.length > MAX_BODY_BYTES) return fail(413, "payload_too_large");

  const signature = headerValue(headers, "x-kasgate-signature");
  if (!signature) return fail(401, "missing_signature");
  const { timestamp, candidates } = parseSignatureHeader(signature);
  if (timestamp === null || candidates.length === 0) return fail(401, "malformed_signature");
  if (Math.abs(now - timestamp) > TOLERANCE_SECONDS) return fail(401, "timestamp_outside_tolerance");
  if (!matchesAny([secret, ...previousSecrets], timestamp, raw, candidates)) return fail(401, "invalid_signature");

  const tsHeader = headerValue(headers, "x-kasgate-timestamp");
  if (tsHeader !== undefined && tsHeader !== "") {
    if (!/^[0-9]{1,12}$/.test(tsHeader) || Number(tsHeader) !== timestamp) return fail(401, "timestamp_header_mismatch");
  }

  let event;
  try {
    event = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(raw));
  } catch {
    return fail(400, "invalid_json");
  }
  if (!event || typeof event !== "object" || Array.isArray(event)) return fail(400, "invalid_envelope");
  if (typeof event.id !== "string" || !/^evt_[0-9a-f]{32}$/.test(event.id)) return fail(400, "invalid_event_id");
  if (typeof event.type !== "string" || !isAllowedEvent(event.type)) return fail(400, "unsupported_event_type");
  const typeHeader = headerValue(headers, "x-kasgate-event-type");
  if (typeHeader && typeHeader !== event.type) return fail(401, "event_type_header_mismatch");
  const idHeader = headerValue(headers, "x-kasgate-event-id");
  if (idHeader && idHeader !== event.id) return fail(401, "event_id_header_mismatch");
  if (!event.data || typeof event.data !== "object" || Array.isArray(event.data)) return fail(400, "invalid_event_data");

  if (expectedNetwork !== null && !networkMatches(event, expectedNetwork, headerValue(headers, "x-kasgate-network"))) {
    return fail(401, "network_mismatch");
  }
  return { ok: true, status: 200, reason: "ok", event };
}

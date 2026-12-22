/**
 * HTTP server for the Shopify <-> KasGate Pay bridge.
 *
 *   GET  /healthz
 *   POST /shopify/payments/start          Shopify offsite payment session start
 *   POST /webhooks/kasgate                signed KasGate webhooks
 *   POST /webhooks/shopify/compliance     mandatory compliance webhooks (customers/data_request, customers/redact, shop/redact)
 */

import { createServer } from "node:http";
import { verifyKasgateWebhook, MAX_BODY_BYTES as KASGATE_MAX_BODY } from "./kasgate-signature.mjs";
import { verifyShopifyHmac } from "./shopify-hmac.mjs";
import { startPayment } from "./payment-start.mjs";
import { applyKasgateEvent } from "./kasgate-events.mjs";
import { isShopDomain } from "./config.mjs";
import { checkStartAuth, clientIp } from "./start-auth.mjs";
import { StartRateLimiter } from "./rate-limit.mjs";

export const START_MAX_BODY = 65536;
export const COMPLIANCE_TOPICS = ["customers/data_request", "customers/redact", "shop/redact"];
const COMPLIANCE_DEDUPE_TTL_MS = 48 * 3600 * 1000;
const COMPLIANCE_DEDUPE_MAX = 20000;
const WEBHOOK_ID_RE = /^[A-Za-z0-9._:-]{1,128}$/;

function isPlainObject(v) {
  return !!v && typeof v === "object" && !Array.isArray(v);
}

/**
 * Topic/payload consistency for compliance webhooks. The topic arrives in an unsigned header, so a captured
 * delivery must not be replayable under a different X-Shopify-Topic (e.g. a customer request replayed as shop/redact).
 */
export function complianceTopicMatchesPayload(topic, payload) {
  if (topic === "shop/redact") {
    return ["customer", "orders_requested", "orders_to_redact", "data_request"].every((k) => payload[k] === undefined);
  }
  if (!isPlainObject(payload.customer)) return false;
  if (topic === "customers/data_request") return payload.orders_to_redact === undefined;
  if (topic === "customers/redact") return payload.orders_requested === undefined && payload.data_request === undefined;
  return false;
}

class BodyTooLarge extends Error {}

/** Read a request body while streaming, aborting as soon as the cap is exceeded. */
export function readBody(req, max) {
  return new Promise((resolve, reject) => {
    const declared = Number(req.headers["content-length"]);
    if (Number.isFinite(declared) && declared > max) {
      reject(new BodyTooLarge());
      return;
    }
    const chunks = [];
    let size = 0;
    let failed = false;
    req.on("data", (chunk) => {
      if (failed) return;
      size += chunk.length;
      if (size > max) {
        failed = true;
        reject(new BodyTooLarge());
        return;
      }
      chunks.push(chunk);
    });
    req.on("end", () => {
      if (!failed) resolve(Buffer.concat(chunks));
    });
    req.on("error", (err) => {
      if (!failed) reject(err);
    });
  });
}

function send(res, status, body, extra = {}) {
  const payload = body === undefined ? "" : JSON.stringify(body);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    ...extra,
  });
  res.end(payload);
}

function parseJson(buf) {
  try {
    return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(buf));
  } catch {
    return undefined;
  }
}

export function createBridgeServer({ config, store, kasgate, shopify, log = () => {}, now = () => Date.now(), rateLimiter } = {}) {
  const limiter =
    rateLimiter ||
    new StartRateLimiter({
      perIp: config.startRateLimitPerIp ?? 30,
      global: config.startRateLimitGlobal ?? 300,
      windowSeconds: config.startRateLimitWindowSeconds ?? 60,
    });
  // Separate budget for failed start authentication, so forged bad-secret traffic can never exhaust
  // the legitimate (authenticated) start budget.
  const authFailureLimiter =
    rateLimiter?.authFailures ||
    new StartRateLimiter({
      perIp: config.startRateLimitPerIp ?? 30,
      global: (config.startRateLimitGlobal ?? 300) * 2,
      windowSeconds: config.startRateLimitWindowSeconds ?? 60,
    });
  const complianceSeen = new Map(); // webhook id -> expiry (ms)

  function complianceDuplicate(id, t) {
    for (const [k, exp] of complianceSeen) {
      if (exp <= t) complianceSeen.delete(k);
      else break;
    }
    if (complianceSeen.has(id)) return true;
    complianceSeen.set(id, t + COMPLIANCE_DEDUPE_TTL_MS);
    while (complianceSeen.size > COMPLIANCE_DEDUPE_MAX) complianceSeen.delete(complianceSeen.keys().next().value);
    return false;
  }
  async function body(req, res, max) {
    try {
      return await readBody(req, max);
    } catch (err) {
      if (err instanceof BodyTooLarge) {
        send(res, 413, { error: "payload_too_large" }, { Connection: "close" });
        return null;
      }
      throw err;
    }
  }

  async function handleStart(req, res) {
    const ip = clientIp(req, config.trustProxy);
    // Authenticate before touching the legitimate start budget.
    const auth = checkStartAuth(config, req.headers);
    if (auth === "not_configured") return send(res, 503, { error: "start_auth_not_configured" });
    if (auth === "unauthorized") {
      const failed = authFailureLimiter.take(ip, now());
      if (!failed.allowed) return send(res, 429, { error: "rate_limited" }, { "Retry-After": String(failed.retryAfter) });
      return send(res, 401, { error: "unauthorized" });
    }
    const limited = limiter.take(ip, now());
    if (!limited.allowed) {
      return send(res, 429, { error: "rate_limited" }, { "Retry-After": String(limited.retryAfter) });
    }
    if (!config.shopifyTokens || config.shopifyTokens.size === 0) return send(res, 503, { error: "no_shops_configured" });
    if (config.missing.includes("KASGATE_API_KEY")) return send(res, 503, { error: "kasgate_not_configured" });
    const raw = await body(req, res, START_MAX_BODY);
    if (raw === null) return undefined;
    const parsed = parseJson(raw);
    if (parsed === undefined) return send(res, 400, { error: "invalid_json" });
    const result = await startPayment({ headers: req.headers, body: parsed, config, store, kasgate, now });
    return send(res, result.status, result.body);
  }

  async function handleKasgateWebhook(req, res) {
    if (!config.kasgateWebhookSecret) return send(res, 503, { error: "webhook_not_configured" });
    const raw = await body(req, res, KASGATE_MAX_BODY);
    if (raw === null) return undefined;
    const verified = verifyKasgateWebhook({
      secret: config.kasgateWebhookSecret,
      previousSecrets: config.kasgateWebhookSecretPrevious ? [config.kasgateWebhookSecretPrevious] : [],
      headers: req.headers,
      body: raw,
      expectedNetwork: config.network,
      now: Math.floor(now() / 1000),
    });
    if (!verified.ok) {
      log(`kasgate webhook rejected: ${verified.reason}`);
      return send(res, verified.status, { error: verified.status === 401 ? "unauthorized" : verified.reason });
    }
    const outcome = await applyKasgateEvent({ event: verified.event, config, store, shopify, log, now });
    return send(res, outcome.status, { status: outcome.result });
  }

  async function handleCompliance(req, res) {
    if (!config.shopifyApiSecret) return send(res, 503, { error: "shopify_not_configured" });
    const raw = await body(req, res, KASGATE_MAX_BODY);
    if (raw === null) return undefined;
    const hmac = req.headers["x-shopify-hmac-sha256"];
    if (!verifyShopifyHmac(config.shopifyApiSecret, typeof hmac === "string" ? hmac : "", raw)) {
      return send(res, 401, { error: "unauthorized" });
    }
    const topic = String(req.headers["x-shopify-topic"] || "").trim();
    if (!COMPLIANCE_TOPICS.includes(topic)) return send(res, 404, { error: "unknown_topic" });
    const payload = parseJson(raw);
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) return send(res, 400, { error: "invalid_json" });
    const shop = typeof payload.shop_domain === "string" ? payload.shop_domain.trim().toLowerCase() : "";
    if (!isShopDomain(shop)) return send(res, 400, { error: "invalid_shop_domain" });
    if (!complianceTopicMatchesPayload(topic, payload)) return send(res, 400, { error: "topic_payload_mismatch" });
    const webhookId = req.headers["x-shopify-webhook-id"];
    if (webhookId !== undefined) {
      if (typeof webhookId !== "string" || !WEBHOOK_ID_RE.test(webhookId.trim())) return send(res, 400, { error: "invalid_webhook_id" });
      if (complianceDuplicate(webhookId.trim(), now())) return send(res, 200, { status: "duplicate" });
    }

    if (topic === "shop/redact") {
      const removed = await store.deleteShop(shop, now());
      log(`shop/redact: removed ${removed} payment correlation(s)`);
      return send(res, 200, { status: "redacted" });
    }
    // The bridge stores no customer personal data (only payment session id, shop, link slug and amount),
    // so there is nothing to export or erase for a customer request.
    return send(res, 200, { status: "acknowledged", customer_data_stored: false });
  }

  const routes = new Map([
    ["GET /healthz", async (req, res) => send(res, 200, { status: "ok", network: config.network })],
    ["POST /shopify/payments/start", handleStart],
    ["POST /webhooks/kasgate", handleKasgateWebhook],
    ["POST /webhooks/shopify/compliance", handleCompliance],
  ]);
  const paths = new Set([...routes.keys()].map((k) => k.split(" ")[1]));

  return createServer(async (req, res) => {
    try {
      const path = new URL(req.url || "/", "http://localhost").pathname;
      const handler = routes.get(`${req.method} ${path}`);
      if (handler) {
        await handler(req, res);
        return;
      }
      if (paths.has(path)) {
        send(res, 405, { error: "method_not_allowed" }, { Allow: path === "/healthz" ? "GET" : "POST" });
        return;
      }
      send(res, 404, { error: "not_found" });
    } catch (err) {
      log(`request failed: ${err && err.name ? err.name : "error"}`);
      if (!res.headersSent) send(res, 500, { error: "internal_error" });
      else res.end();
    }
  });
}

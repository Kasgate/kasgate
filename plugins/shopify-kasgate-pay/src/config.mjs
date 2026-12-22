/**
 * Environment configuration for the Shopify <-> KasGate Pay bridge.
 */

import { normalizeHttpsBaseUrl } from "./net-guard.mjs";

export const NETWORK_MAINNET = "kaspa:mainnet";
export const NETWORK_TESTNET = "kaspa:testnet-10";

const DEFAULTS = {
  [NETWORK_MAINNET]: { gateway: "https://gw.kasgate.app", checkout: "https://kasgate.app" },
  [NETWORK_TESTNET]: { gateway: "https://gw-testnet.kasgate.app", checkout: "https://testnet.kasgate.app" },
};

export function normalizeNetwork(value) {
  const v = String(value || "").trim().toLowerCase();
  if (v === "mainnet" || v === NETWORK_MAINNET) return NETWORK_MAINNET;
  if (v === "testnet" || v === "testnet-10" || v === NETWORK_TESTNET) return NETWORK_TESTNET;
  return null;
}

export const SHOP_DOMAIN_RE = /^[a-z0-9][a-z0-9-]{0,61}\.myshopify\.com$/;

export function isShopDomain(value) {
  return typeof value === "string" && value.length <= 255 && SHOP_DOMAIN_RE.test(value);
}

function parseTokens(raw) {
  const tokens = new Map();
  if (!raw) return tokens;
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    throw new Error("SHOPIFY_ACCESS_TOKENS must be a JSON object of {\"shop.myshopify.com\": \"token\"}");
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("SHOPIFY_ACCESS_TOKENS must be a JSON object");
  }
  for (const [shop, token] of Object.entries(parsed)) {
    const key = shop.trim().toLowerCase();
    if (!isShopDomain(key) || typeof token !== "string" || !token.trim()) {
      throw new Error("SHOPIFY_ACCESS_TOKENS contains an invalid shop domain or token");
    }
    tokens.set(key, token.trim());
  }
  return tokens;
}

function intEnv(env, name, fallback, min, max) {
  if (env[name] === undefined || env[name] === "") return fallback;
  const n = Number(env[name]);
  if (!Number.isInteger(n) || n < min || n > max) throw new Error(`${name} must be an integer between ${min} and ${max}`);
  return n;
}

/**
 * Load and validate configuration. Throws on invalid values. Missing secrets are reported in
 * `missing` so the server can start and answer 503 on the affected routes.
 */
export function loadConfig(env = process.env) {
  const network = normalizeNetwork(env.KASGATE_NETWORK || "testnet");
  if (!network) throw new Error("KASGATE_NETWORK must be testnet or mainnet");

  const gatewayRaw = env.KASGATE_GATEWAY_URL || DEFAULTS[network].gateway;
  const checkoutRaw = env.KASGATE_CHECKOUT_URL || DEFAULTS[network].checkout;
  const gatewayUrl = normalizeHttpsBaseUrl(gatewayRaw);
  const checkoutUrl = normalizeHttpsBaseUrl(checkoutRaw);
  if (!gatewayUrl) throw new Error("KASGATE_GATEWAY_URL must be a public https:// URL");
  if (!checkoutUrl) throw new Error("KASGATE_CHECKOUT_URL must be a public https:// URL");

  const settlementAsset = String(env.KASGATE_SETTLEMENT_ASSET || "KAS").trim().toUpperCase();
  if (!["KAS", "USDC", "USDT"].includes(settlementAsset)) throw new Error("KASGATE_SETTLEMENT_ASSET must be KAS, USDC or USDT");

  const shopifyApiVersion = String(env.SHOPIFY_API_VERSION || "2026-10").trim();
  if (!/^(\d{4}-\d{2}|unstable)$/.test(shopifyApiVersion)) throw new Error("SHOPIFY_API_VERSION must look like 2026-10");

  const tokens = parseTokens(env.SHOPIFY_ACCESS_TOKENS);
  const singleShop = String(env.SHOPIFY_SHOP_DOMAIN || "").trim().toLowerCase();
  const singleToken = String(env.SHOPIFY_ACCESS_TOKEN || "").trim();
  if (singleShop || singleToken) {
    if (!isShopDomain(singleShop) || !singleToken) {
      throw new Error("SHOPIFY_SHOP_DOMAIN (a *.myshopify.com domain) and SHOPIFY_ACCESS_TOKEN must be set together");
    }
    tokens.set(singleShop, singleToken);
  }

  const nodeEnv = String(env.NODE_ENV || "").trim().toLowerCase();
  const isProduction = nodeEnv === "production";
  const startSecret = String(env.SHOPIFY_START_SECRET || "").trim();
  if (startSecret && startSecret.length < 16) throw new Error("SHOPIFY_START_SECRET must be at least 16 characters");
  const allowUnauthenticatedStart = String(env.SHOPIFY_ALLOW_UNAUTHENTICATED_START || "").toLowerCase() === "true";

  const config = {
    isProduction,
    port: intEnv(env, "PORT", 8787, 1, 65535),
    host: env.HOST || "0.0.0.0",
    network,
    gatewayUrl,
    checkoutUrl,
    settlementAsset,
    kasgateApiKey: String(env.KASGATE_API_KEY || "").trim(),
    kasgateWebhookSecret: String(env.KASGATE_WEBHOOK_SECRET || "").trim(),
    kasgateWebhookSecretPrevious: String(env.KASGATE_WEBHOOK_SECRET_PREVIOUS || "").trim(),
    shopifyApiKey: String(env.SHOPIFY_API_KEY || "").trim(),
    shopifyApiSecret: String(env.SHOPIFY_API_SECRET || "").trim(),
    shopifyTokens: tokens,
    shopifyApiVersion,
    storeFile: String(env.STORE_FILE || "").trim(),
    pendingHours: intEnv(env, "PENDING_EXPIRY_HOURS", 72, 1, 72),
    rejectOnQuoteExpired: String(env.REJECT_ON_QUOTE_EXPIRED || "").toLowerCase() === "true",
    startSecret,
    // Start authentication may only be disabled outside production, and only by explicit opt-out.
    allowUnauthenticatedStart: allowUnauthenticatedStart && !isProduction,
    allowTestPaymentsOnMainnet: String(env.ALLOW_TEST_PAYMENTS_ON_MAINNET || "").toLowerCase() === "true",
    trustProxy: String(env.TRUST_PROXY || "").toLowerCase() === "true",
    startRateLimitPerIp: intEnv(env, "START_RATE_LIMIT_PER_IP", 30, 1, 100000),
    startRateLimitGlobal: intEnv(env, "START_RATE_LIMIT_GLOBAL", 300, 1, 1000000),
    startRateLimitWindowSeconds: intEnv(env, "START_RATE_LIMIT_WINDOW_SECONDS", 60, 1, 3600),
    maxSessions: intEnv(env, "MAX_STORED_SESSIONS", 10000, 1, 10000000),
    sessionTtlHours: intEnv(env, "SESSION_TTL_HOURS", 24, 1, 24 * 90),
    allowLoopbackUpstreams: String(env.ALLOW_LOOPBACK_UPSTREAMS || "").toLowerCase() === "true" && env.NODE_ENV !== "production",
    httpTimeoutMs: intEnv(env, "HTTP_TIMEOUT_MS", 15000, 1000, 60000),
  };
  config.missing = [];
  for (const [name, value] of [
    ["KASGATE_API_KEY", config.kasgateApiKey],
    ["KASGATE_WEBHOOK_SECRET", config.kasgateWebhookSecret],
    ["SHOPIFY_API_SECRET", config.shopifyApiSecret],
  ]) {
    if (!value) config.missing.push(name);
  }
  if (tokens.size === 0) config.missing.push("SHOPIFY_ACCESS_TOKEN");
  if (!startSecret && !config.allowUnauthenticatedStart) config.missing.push("SHOPIFY_START_SECRET");
  return config;
}

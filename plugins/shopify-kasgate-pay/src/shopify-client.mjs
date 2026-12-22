/**
 * Shopify Payments Apps GraphQL client: paymentSessionPending / paymentSessionResolve / paymentSessionReject.
 * Calls go to https://<shop>.myshopify.com/payments_apps/api/<version>/graphql with the shop's offline access token.
 */

import { requestJson, UpstreamError } from "./http-json.mjs";
import { isShopDomain } from "./config.mjs";

export const PENDING_MUTATION = `mutation PaymentSessionPending($id: ID!, $pendingExpiresAt: DateTime!, $reason: PaymentSessionStatePendingReason!) {
  paymentSessionPending(id: $id, pendingExpiresAt: $pendingExpiresAt, reason: $reason) {
    paymentSession { id state { ... on PaymentSessionStatePending { code reason } } }
    userErrors { field message }
  }
}`;

export const RESOLVE_MUTATION = `mutation PaymentSessionResolve($id: ID!) {
  paymentSessionResolve(id: $id) {
    paymentSession { id state { ... on PaymentSessionStateResolved { code } } }
    userErrors { field message }
  }
}`;

export const REJECT_MUTATION = `mutation PaymentSessionReject($id: ID!, $reason: PaymentSessionRejectionReasonInput!) {
  paymentSessionReject(id: $id, reason: $reason) {
    paymentSession { id state { ... on PaymentSessionStateRejected { code reason } } }
    userErrors { field message }
  }
}`;

export class ShopifyClient {
  constructor({ tokens, apiVersion = "2026-10", timeoutMs = 15000, fetchImpl = fetch, resolver, allowLoopback = false, baseUrlOverride = null }) {
    this.tokens = tokens instanceof Map ? tokens : new Map(Object.entries(tokens || {}));
    this.apiVersion = apiVersion;
    this.timeoutMs = timeoutMs;
    this.fetchImpl = fetchImpl;
    this.resolver = resolver;
    this.allowLoopback = allowLoopback;
    this.baseUrlOverride = baseUrlOverride;
  }

  hasShop(shop) {
    return this.tokens.has(shop);
  }

  async graphql(shop, query, variables, field) {
    if (!isShopDomain(shop)) return { ok: false, error: "invalid_shop_domain", retryable: false };
    const token = this.tokens.get(shop);
    if (!token) return { ok: false, error: "shop_not_configured", retryable: true };
    let res;
    try {
      res = await requestJson({
        baseUrl: this.baseUrlOverride || `https://${shop}`,
        path: `/payments_apps/api/${this.apiVersion}/graphql`,
        method: "POST",
        headers: { "X-Shopify-Access-Token": token },
        body: { query, variables },
        timeoutMs: this.timeoutMs,
        fetchImpl: this.fetchImpl,
        resolver: this.resolver,
        allowLoopback: this.allowLoopback,
      });
    } catch (err) {
      return { ok: false, error: err instanceof UpstreamError ? err.code : "upstream_error", retryable: true };
    }
    if (res.status === 429 || res.status >= 500 || res.status === 0) return { ok: false, error: `shopify_http_${res.status}`, retryable: true };
    if (res.status < 200 || res.status >= 300) return { ok: false, error: `shopify_http_${res.status}`, retryable: false };
    const payload = res.data && typeof res.data === "object" ? res.data : null;
    if (!payload) return { ok: false, error: "shopify_invalid_response", retryable: true };
    if (Array.isArray(payload.errors) && payload.errors.length) return { ok: false, error: "shopify_graphql_error", retryable: true };
    const result = payload.data && payload.data[field];
    if (!result) return { ok: false, error: "shopify_missing_payload", retryable: true };
    const userErrors = Array.isArray(result.userErrors) ? result.userErrors : [];
    if (userErrors.length) {
      return { ok: false, error: "shopify_user_errors", retryable: false, userErrors: userErrors.map((e) => String(e?.message || "").slice(0, 200)) };
    }
    return { ok: true, paymentSession: result.paymentSession || null };
  }

  paymentSessionPending(shop, gid, { pendingExpiresAt, reason = "PARTNER_ACTION_REQUIRED" }) {
    return this.graphql(shop, PENDING_MUTATION, { id: gid, pendingExpiresAt, reason }, "paymentSessionPending");
  }

  paymentSessionResolve(shop, gid) {
    return this.graphql(shop, RESOLVE_MUTATION, { id: gid }, "paymentSessionResolve");
  }

  paymentSessionReject(shop, gid, { code, merchantMessage }) {
    const reason = { code };
    if (merchantMessage) reason.merchantMessage = String(merchantMessage).slice(0, 255);
    return this.graphql(shop, REJECT_MUTATION, { id: gid, reason }, "paymentSessionReject");
  }
}

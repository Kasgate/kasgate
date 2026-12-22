/**
 * KasGate Gateway API client (merchant API key, "Authorization: Bearer kg_...").
 * Creates single-use, fixed-price payment links. Never handles private keys.
 */

import { requestJson, UpstreamError } from "./http-json.mjs";
import { normalizeHttpsBaseUrl } from "./net-guard.mjs";

export const SLUG_RE = /^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$/;

export class KasgateClient {
  constructor({ gatewayUrl, apiKey, timeoutMs = 15000, fetchImpl = fetch, resolver, allowLoopback = false }) {
    if (!normalizeHttpsBaseUrl(gatewayUrl) && !allowLoopback) throw new Error("gateway URL must be a public https:// URL");
    this.gatewayUrl = gatewayUrl;
    this.apiKey = apiKey;
    this.timeoutMs = timeoutMs;
    this.fetchImpl = fetchImpl;
    this.resolver = resolver;
    this.allowLoopback = allowLoopback;
  }

  async request(method, path, body) {
    try {
      return await requestJson({
        baseUrl: this.gatewayUrl,
        path,
        method,
        headers: { Authorization: `Bearer ${this.apiKey}` },
        body,
        timeoutMs: this.timeoutMs,
        fetchImpl: this.fetchImpl,
        resolver: this.resolver,
        allowLoopback: this.allowLoopback,
      });
    } catch (err) {
      const code = err instanceof UpstreamError ? err.code : "upstream_error";
      return { status: 0, data: null, error: code };
    }
  }

  /**
   * Create a single-use fixed-price payment link.
   * Returns { ok, status, data, error }.
   */
  async createPaymentLink({ slug, title, description, amountUsd, settlementAsset = "KAS" }) {
    if (!SLUG_RE.test(slug) || slug.length > 64) return { ok: false, status: 0, data: null, error: "invalid_slug" };
    const res = await this.request("POST", "/v1/pay/links", {
      slug,
      title: String(title).slice(0, 120),
      description: String(description || "").slice(0, 500),
      amount_mode: "fixed",
      fiat_amount: amountUsd,
      fiat_currency: "USD",
      settlement_asset: settlementAsset,
      reusable: false,
    });
    if (res.status !== 201 || !res.data || typeof res.data !== "object") {
      return { ok: false, status: res.status, data: null, error: res.error || `gateway_http_${res.status}` };
    }
    if (res.data.slug !== slug || res.data.reusable !== false) {
      return { ok: false, status: res.status, data: null, error: "unexpected_link_response" };
    }
    return { ok: true, status: res.status, data: res.data, error: null };
  }

  async deactivatePaymentLink(linkId) {
    if (!/^[0-9a-fA-F-]{36}$/.test(String(linkId))) return { ok: false };
    const res = await this.request("PATCH", `/v1/pay/links/${linkId}`, { is_active: false });
    return { ok: res.status >= 200 && res.status < 300 };
  }
}

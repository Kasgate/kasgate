/**
 * Shopify offsite payment session start: validation and single-use KasGate payment link creation.
 */

import { randomBytes } from "node:crypto";
import { isShopDomain } from "./config.mjs";
import { parseAmountToCents, centsToAmount } from "./money.mjs";
import { isPublicHost } from "./net-guard.mjs";

export const PAYMENT_SESSION_ID_RE = /^[A-Za-z0-9_-]{1,128}$/;
export const GID_RE = /^gid:\/\/shopify\/PaymentSession\/([A-Za-z0-9_-]{1,128})$/;
export const SHOPIFY_SLUG_RE = /^shopify-[a-z0-9]{1,24}-[0-9a-f]{12}$/;

/**
 * A cancel/return URL must be https, carry no credentials, and belong to the shop: either the shop's
 * *.myshopify.com domain or a public custom domain (Shopify checkout cancel URLs use the storefront domain).
 */
export function isShopReturnUrl(value, shop) {
  if (typeof value !== "string" || value.length === 0 || value.length > 2048) return false;
  // eslint-disable-next-line no-control-regex
  if (/[\x00-\x20\x7f\\]/.test(value)) return false;
  let url;
  try {
    url = new URL(value);
  } catch {
    return false;
  }
  if (url.protocol !== "https:" || url.username || url.password) return false;
  const host = url.hostname.toLowerCase();
  if (host === shop) return true;
  if (host.endsWith(".myshopify.com")) return false; // another shop's domain
  return isPublicHost(host);
}

/** Validate the Shopify payment session request. Returns { ok, status, error, session } . */
export function validateStartRequest({ headers, body, config }) {
  const fail = (status, error) => ({ ok: false, status, error });
  const shopHeader = headers["shopify-shop-domain"];
  const shop = typeof shopHeader === "string" ? shopHeader.trim().toLowerCase() : "";
  if (!isShopDomain(shop)) return fail(400, "invalid_shop_domain");
  // Fail closed: without a configured shop allowlist no shop is served.
  if (config.shopifyTokens.size === 0) return fail(503, "no_shops_configured");
  if (!config.shopifyTokens.has(shop)) return fail(403, "shop_not_configured");
  if (!body || typeof body !== "object" || Array.isArray(body)) return fail(400, "invalid_body");

  const id = body.id;
  if (typeof id !== "string" || !PAYMENT_SESSION_ID_RE.test(id)) return fail(400, "invalid_payment_session_id");
  const gidMatch = typeof body.gid === "string" ? GID_RE.exec(body.gid) : null;
  if (!gidMatch || gidMatch[1] !== id) return fail(400, "invalid_gid");

  if (typeof body.currency !== "string" || body.currency.toUpperCase() !== "USD") return fail(422, "unsupported_currency");
  const cents = parseAmountToCents(body.amount);
  if (cents === null || cents <= 0n) return fail(422, "invalid_amount");

  if (body.kind !== undefined && body.kind !== "sale") return fail(422, "unsupported_kind");
  if (body.test !== undefined && typeof body.test !== "boolean") return fail(400, "invalid_test_flag");
  if (body.test === true && config.network === "kaspa:mainnet" && !config.allowTestPaymentsOnMainnet) {
    return fail(422, "test_payment_on_mainnet");
  }

  const pm = body.payment_method;
  if (!pm || typeof pm !== "object" || pm.type !== "offsite" || !pm.data || typeof pm.data !== "object") {
    return fail(400, "invalid_payment_method");
  }
  if (!isShopReturnUrl(pm.data.cancel_url, shop)) return fail(400, "invalid_cancel_url");
  for (const key of ["return_url", "complete_url"]) {
    if (pm.data[key] !== undefined && !isShopReturnUrl(pm.data[key], shop)) return fail(400, `invalid_${key}`);
  }
  if (body.return_url !== undefined && !isShopReturnUrl(body.return_url, shop)) return fail(400, "invalid_return_url");

  return {
    ok: true,
    session: { payment_session_id: id, gid: body.gid, shop, cents, currency: "USD", test: body.test === true },
  };
}

export function newSlug(paymentSessionId) {
  const short = paymentSessionId.toLowerCase().replace(/[^a-z0-9]/g, "").slice(0, 24) || "session";
  return `shopify-${short}-${randomBytes(6).toString("hex")}`;
}

export function checkoutRedirect(checkoutUrl, slug) {
  return `${checkoutUrl}/pay/${encodeURIComponent(slug)}`;
}

/**
 * Start (or idempotently resume) a payment. Returns { status, body }.
 */
export async function startPayment({ headers, body, config, store, kasgate, now = Date.now }) {
  const checked = validateStartRequest({ headers, body, config });
  if (!checked.ok) return { status: checked.status, body: { error: checked.error } };
  if (!config.kasgateApiKey) return { status: 503, body: { error: "kasgate_not_configured" } };
  const s = checked.session;

  const begunAt = now();
  return store.withLock(`start:${s.payment_session_id}`, async () => {
    let existing = await store.getSession(s.payment_session_id);
    // Only an unpaid "started" record may be pruned/replaced on retry. Closed or in-review records
    // (resolved, rejected, held, resolve_failed) are never deleted or reopened, whatever their age.
    if (existing && existing.status === "started" && (await store.isStale(existing, begunAt))) {
      // Past the retention TTL: drop the stale correlation so the id cannot be squatted forever.
      await store.deleteSession(existing.payment_session_id);
      existing = null;
    }
    if (existing) {
      // Closed / held records are refused before any other comparison.
      if (["resolved", "rejected", "held", "resolve_failed"].includes(existing.status)) {
        return { status: 409, body: { error: "payment_session_closed" } };
      }
      // Shopify retries identical requests with the same id. Only resume when the correlation still matches.
      if (existing.shop !== s.shop || existing.expected_amount_cents !== s.cents.toString() || existing.currency !== s.currency) {
        return { status: 409, body: { error: "payment_session_conflict" } };
      }
      return { status: 200, body: { redirect_url: checkoutRedirect(config.checkoutUrl, existing.slug) } };
    }

    // The closed record may already have been pruned or evicted: its tombstone still blocks reopening.
    if (await store.isClosedSession(s.payment_session_id)) {
      return { status: 409, body: { error: "payment_session_closed" } };
    }

    if (!(await store.reserveSlot(begunAt))) return { status: 503, body: { error: "session_store_full" } };

    const slug = newSlug(s.payment_session_id);
    const created = await kasgate.createPaymentLink({
      slug,
      title: `Shopify payment ${s.payment_session_id}`.slice(0, 120),
      description: "Shopify checkout payment via KasGate Pay",
      amountUsd: centsToAmount(s.cents),
      settlementAsset: config.settlementAsset,
    });
    if (!created.ok) return { status: 502, body: { error: "payment_link_unavailable" } };

    const stamp = new Date(now()).toISOString();
    const stored = await store.insertSession(
      {
        payment_session_id: s.payment_session_id,
        gid: s.gid,
        shop: s.shop,
        slug,
        link_id: typeof created.data.id === "string" ? created.data.id : null,
        expected_amount_cents: s.cents.toString(),
        expected_amount_usd: centsToAmount(s.cents),
        currency: s.currency,
        network: config.network,
        settlement_asset: config.settlementAsset,
        test: s.test,
        status: "started",
        kasgate_session_id: null,
        created_at: stamp,
        updated_at: stamp,
      },
      begunAt,
    );
    if (!stored) return { status: 409, body: { error: "shop_redacted" } };
    return { status: 200, body: { redirect_url: checkoutRedirect(config.checkoutUrl, slug) } };
  });
}

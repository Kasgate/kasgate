/**
 * Apply verified KasGate webhook events to the correlated Shopify payment session.
 */

import { parseAmountToCents } from "./money.mjs";
import { SHOPIFY_SLUG_RE } from "./payment-start.mjs";

const KASGATE_SESSION_RE = /^pay_[0-9a-f]{32}$/;
const NATIVE_KAS_RAILS = ["kas", "kas:kaspa", "kaspa:kas"];
const FINAL_TYPES = ["payment.confirmed", "settlement.completed", "pay.kas_confirmed", "pay.stablecoin_settled", "pay.reconciled"];

/**
 * Whether an event proves the merchant has been paid.
 * Legacy pay.kas_confirmed fires when the buyer's KAS is detected on a stablecoin checkout, while the stablecoin
 * payout is still pending, so it only resolves strictly native KAS payments.
 */
export function eventResolvesPayment(type, data, settlementAsset) {
  if (["payment.confirmed", "settlement.completed", "pay.stablecoin_settled", "pay.reconciled"].includes(type)) return true;
  if (type !== "pay.kas_confirmed") return false;
  const block = data.stablecoin_settlement;
  if (block !== undefined && block !== null && !(typeof block === "object" && !Array.isArray(block) && Object.keys(block).length === 0)) return false;
  // Fail closed on a missing rail unless this checkout was created for native KAS settlement.
  if (data.rail === undefined || data.rail === null || data.rail === "") return settlementAsset === "KAS";
  return typeof data.rail === "string" && NATIVE_KAS_RAILS.includes(data.rail.trim().toLowerCase());
}

export function slugFromEvent(data) {
  const ref = typeof data.order_id === "string" ? data.order_id : "";
  if (!ref.startsWith("link-")) return null;
  const slug = ref.slice(5);
  return SHOPIFY_SLUG_RE.test(slug) ? slug : null;
}

/** "match" | "mismatch" */
export function amountCheck(record, data) {
  const reported = parseAmountToCents(data.amount_usd);
  if (reported === null) return "mismatch";
  if (record.currency !== "USD") return "mismatch";
  return reported === BigInt(record.expected_amount_cents) ? "match" : "mismatch";
}

/**
 * Process one verified event. Returns { status, result } where a non-2xx status asks KasGate to retry.
 */
export async function applyKasgateEvent({ event, config, store, shopify, log = () => {}, now = Date.now }) {
  const type = event.type;
  const data = event.data;
  if (type === "webhook.test") return { status: 200, result: "test_ok" };

  const slug = slugFromEvent(data);
  if (!slug) return { status: 200, result: "ignored_not_shopify" };

  const found = await store.getBySlug(slug);
  if (!found) return { status: 200, result: "ignored_unknown_slug" };

  return store.withLock(`session:${found.payment_session_id}`, async () => {
    const record = await store.getSession(found.payment_session_id);
    if (!record || record.slug !== slug) return { status: 200, result: "ignored_unknown_slug" };
    if (record.network !== config.network) return { status: 200, result: "ignored_network" };
    if (await store.hasEvent(event.id)) return { status: 200, result: "duplicate" };

    const done = async (result) => {
      await store.recordEvent(event.id);
      return { status: 200, result };
    };
    // Update-only: if shop/redact deleted the record, never write it back.
    const save = async (patch) => {
      Object.assign(record, patch, { updated_at: new Date(now()).toISOString() });
      return store.updateSession(record);
    };
    const gone = { status: 200, result: "ignored_redacted" };
    const retry = (why) => {
      log(`shopify mutation failed (${why}); asking KasGate to retry event ${event.id}`);
      return { status: 502, result: "shopify_unavailable" };
    };

    // Bind the KasGate checkout session. A different session on the same single-use link may only deliver final events.
    const kgSession = typeof data.session_id === "string" && KASGATE_SESSION_RE.test(data.session_id) ? data.session_id : "";
    if (kgSession) {
      if (!record.kasgate_session_id && !(await save({ kasgate_session_id: kgSession }))) return gone;
      else if (record.kasgate_session_id !== kgSession && !FINAL_TYPES.includes(type)) return done("ignored_other_session");
    }

    if (["resolved", "rejected"].includes(record.status)) return done("ignored_closed");

    const closed = record.status === "held";

    if (type === "payment.detected" || (type === "pay.kas_confirmed" && !eventResolvesPayment(type, data, record.settlement_asset ?? config.settlementAsset))) {
      if (closed) return done("ignored_held");
      if (record.status === "pending" || record.status === "resolve_failed") return done("already_pending");
      const pendingExpiresAt = new Date(now() + config.pendingHours * 3600 * 1000).toISOString();
      const res = await shopify.paymentSessionPending(record.shop, record.gid, { pendingExpiresAt, reason: "PARTNER_ACTION_REQUIRED" });
      if (!res.ok) {
        if (res.retryable) return retry(res.error);
        log(`paymentSessionPending refused for ${record.payment_session_id}: ${res.error}`);
        return { status: 502, result: "pending_refused" };
      }
      if (!(await save({ status: "pending" }))) return gone;
      return done("pending");
    }

    if (eventResolvesPayment(type, data, record.settlement_asset ?? config.settlementAsset)) {
      if (closed) return done("ignored_held");
      if (data.demo === true && config.network === "kaspa:mainnet") return done("ignored_demo_on_mainnet");
      if (typeof data.status === "string" && ["failed", "refunded", "expired"].includes(data.status)) return done("ignored_status");
      if (amountCheck(record, data) !== "match") {
        if (!(await save({ status: "held", hold_reason: "amount_mismatch" }))) return gone;
        log(`amount mismatch for Shopify payment ${record.payment_session_id}; held for merchant review`);
        return done("held_amount_mismatch");
      }
      const res = await shopify.paymentSessionResolve(record.shop, record.gid);
      if (!res.ok) {
        if (res.retryable) return retry(res.error);
        // The buyer paid but Shopify refused to resolve: keep the event retryable and flag it for operators.
        log(`ALERT paymentSessionResolve refused for paid Shopify payment ${record.payment_session_id}: ${res.error}`);
        await save({ status: "resolve_failed", failure_reason: res.error });
        return { status: 502, result: "resolve_failed" };
      }
      if (!(await save({ status: "resolved" }))) return gone;
      return done("resolved");
    }

    if (type === "payment.expired") {
      // payment.expired is also emitted when an unpaid checkout's quote window lapses, and the buyer can refresh
      // the quote on the hosted checkout. By default it is only recorded; REJECT_ON_QUOTE_EXPIRED=true rejects.
      if (!config.rejectOnQuoteExpired || closed || record.status === "pending") {
        if (!(await save({ quote_expired_at: new Date(now()).toISOString() }))) return gone;
        return done("expired_noted");
      }
      // Shopify has no EXPIRED rejection code; PROCESSING_ERROR is the closest neutral code.
      const res = await shopify.paymentSessionReject(record.shop, record.gid, {
        code: "PROCESSING_ERROR",
        merchantMessage: "EXPIRED: the KasGate Pay checkout expired before payment.",
      });
      if (!res.ok) {
        if (res.retryable) return retry(res.error);
        log(`paymentSessionReject refused for ${record.payment_session_id}: ${res.error}`);
        return { status: 502, result: "reject_refused" };
      }
      if (!(await save({ status: "rejected" }))) return gone;
      return done("rejected");
    }

    return done("ignored_event");
  });
}

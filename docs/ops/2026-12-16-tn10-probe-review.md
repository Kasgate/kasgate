# TN10 review notes — 2026-12-16

Redacted operations summary. Investigation details are kept outside this repository.

## 1. Stablecoin settle step on the public /pay demo (read-only investigation)

- On Dec 13 a visitor to the public `/pay` demo page created a demo pay session, received a stablecoin demo quote (HTTP 200), and then received HTTP 404 when locking the quote (opening the stablecoin settlement). The session stayed pending.
- The 404 came from the gateway's merchant stablecoin settlement route, relayed unchanged by the same-origin `/pay` demo proxy in the web app. The proxy route exists and is reachable; this was not a missing route or an nginx rule.
- Cause (high level): the demo settlement route returns 404 (order not found) when the checkout session is a public, unauthenticated `/pay` demo session. Such sessions are intentionally not recorded in the merchant's order books, so the settlement lookup finds no order for the demo merchant. Demo orders are also excluded from live stablecoin settlement by design. A Dec 12 change let the demo page fetch a live quote for sandbox sessions, but the following lock step still goes to the live settlement route instead of the local sandbox simulation.
- Reproduced on Dec 16 with a fresh demo session (no funds involved): quote 200, settlement 404 with the same response.
- Today: yes, any visitor on `https://testnet.kasgate.app/pay` who chooses a USDC/USDT rail and locks the quote reaches this 404. Merchant-authenticated, non-demo orders through a merchant's own proxy are not affected.
- Proposed fix (not shipped): a small client-side change in the checkout script so sandbox/demo sessions keep live quotes but complete the lock step with the existing local sandbox simulation, plus a regression test. Roughly 5–15 lines.

## 2. Suspicious requests that returned HTTP 200 (read-only verification)

### 2a. Health endpoint with URL-like query parameters (Dec 14, ~19:27 ICT)
- 14 GET requests to the web app's health endpoint, each with a different query parameter name carrying a cloud-metadata URL. Every response was HTTP 200 with a 15-byte body. The log lines are still present.
- Code: `apps/web/app/api/health/route.ts`. The handler takes no request argument, ignores the query string entirely, performs no outbound request, and always returns `{"status":"ok"}`.
- Safe replay with a harmless placeholder URL returned 200, 15 bytes, `{"status":"ok"}`, identical to the plain request.
- Verdict: benign. Nothing was fetched server-side and nothing sensitive was returned.

### 2b. Catalog search with SQL-like input (Dec 15, ~04:16 ICT)
- A small burst of requests to the public catalog with SQL-like text in the search parameter; the union-style ones returned HTTP 200 with a 532-byte body (an empty result page). Malformed values in typed filter parameters were rejected with 422, and a SQL-like slug returned 404. The log lines are still present.
- Code: `apps/gateway/app/api_routes.py`. The catalog loads the full listed snapshot through an ORM query that contains no user input (cached briefly), then applies the search text as a case-insensitive substring filter in Python. The search text never reaches SQL.
- Safe replay with a harmless union-style search string returned 200, 532 bytes, zero items, the same as the logged responses. The body is the normal public catalog envelope.
- Verdict: benign. The input is treated as literal search text.

## 3. Removal of a test/probe merchant on TN10

- Identified one merchant created on Dec 14 (~14:25 ICT) by automated probing, owning exactly 20 endpoints, none publicly listed. No other merchant's rows referenced those endpoints.
- A full database backup was taken on the server before any deletion.
- Deleted in a single transaction, scoped to that merchant id, children first. Rows deleted: trial_calls 11, trial_daily_counts 11, trial_usages 11, stablecoin_settlements 1, pay_orders 9, endpoints 20, merchants 1; webhooks, webhook_events, webhook_deliveries, pay_refunds, settlements and other referencing tables 0.
- The `m5` merchant and the official demo merchants and endpoints were left untouched.
- Post-checks: gateway `/healthz` 200; `/v1/catalog` lists exactly the 6 official demo endpoints (demo-httpbin, kas-price, kaspa-network, kaspa-address, kaspa-node-tn10-smoke, private-402-demo); no probe merchant or probe endpoints remain in the database. No deploy or restart was performed.

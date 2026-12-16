# TN10 review notes — 2026-12-16

Redacted operations summary. Investigation details are kept outside this repository.

## 1. Stablecoin settle step on the public /pay demo (read-only investigation)

- On Dec 13 a visitor to the public `/pay` demo page created a demo pay session, received a stablecoin demo quote (HTTP 200), and then received HTTP 404 when locking the quote (opening the stablecoin settlement). The session stayed pending.
- The 404 came from the gateway's merchant stablecoin settlement route, relayed unchanged by the same-origin `/pay` demo proxy in the web app. The proxy route exists and is reachable; this was not a missing route or an nginx rule.
- Cause (high level): the demo settlement route returns 404 (order not found) when the checkout session is a public, unauthenticated `/pay` demo session. Such sessions are intentionally not recorded in the merchant's order books, so the settlement lookup finds no order for the demo merchant. Demo orders are also excluded from live stablecoin settlement by design. A Dec 12 change let the demo page fetch a live quote for sandbox sessions, but the following lock step still goes to the live settlement route instead of the local sandbox simulation.
- Reproduced on Dec 16 with a fresh demo session (no funds involved): quote 200, settlement 404 with the same response.
- Today: yes, any visitor on `https://testnet.kasgate.app/pay` who chooses a USDC/USDT rail and locks the quote reaches this 404. Merchant-authenticated, non-demo orders through a merchant's own proxy are not affected.
- Proposed fix (not shipped): a small client-side change in the checkout script so sandbox/demo sessions keep live quotes but complete the lock step with the existing local sandbox simulation, plus a regression test. Roughly 5–15 lines.

import { IS_TESTNET } from "./config";
import { PREPAID_CREDIT_FEE_LINE } from "./prepaid-fee-copy";
import { DOCS_GROUPS, DOCS_GUIDES, getGuidesByGroup } from "./docs-catalog";
import {
  MAINNET_API_URL,
  MAINNET_GATEWAY_URL,
  MAINNET_SITE_URL,
  TESTNET_GATEWAY_URL,
  TESTNET_SITE_URL,
  llmsTxt,
} from "./seo";

const FENCE = "```";

/** Docs slug for the standalone buyer page. Not listed in DOCS_GUIDES. */
export const PAY_ANY_INVOICE_DOC_SLUG = "pay-any-invoice";

export const DOC_SLUGS: readonly string[] = DOCS_GUIDES.map((g) => g.slug);

const VALID_SLUGS = new Set<string>(DOC_SLUGS);

/**
 * Normalizes /docs, /docs/, /docs.md, /docs/<slug>, /docs/<slug>.md -> "/docs" or "/docs/<slug>".
 * Returns null for unknown paths so callers can answer 404 cleanly.
 */
export function normalizeDocPath(rawPath: string): string | null {
  const noQuery = rawPath.split("?")[0] ?? "";
  const cleaned = (noQuery.split("#")[0] ?? "").replace(/\/+$/, "") || "/";
  if (cleaned === "/docs" || cleaned === "/docs.md") return "/docs";
  if (!cleaned.startsWith("/docs/")) return null;
  const rest = cleaned.slice("/docs/".length);
  if (rest.includes("/")) return null;
  const slug = rest.endsWith(".md") ? rest.slice(0, -3) : rest;
  // Unlisted guide: reachable by URL, but kept out of the docs hub, sitemap and llms files.
  if (!VALID_SLUGS.has(slug) && slug !== PAY_ANY_INVOICE_DOC_SLUG) return null;
  return "/docs/" + slug;
}

/**
 * Returns true iff the HTTP Accept header explicitly prefers text/markdown over text/html.
 * Normal browser Accept headers (text/html, application/xhtml+xml, wildcard) always return false.
 */
export function prefersMarkdown(acceptHeader: string | null | undefined): boolean {
  if (!acceptHeader) return false;
  let mdQ = -1;
  let htmlQ = -1;
  for (const part of acceptHeader.split(",")) {
    const pieces = part.trim().split(";").map((s) => s.trim());
    const media = (pieces[0] ?? "").toLowerCase();
    if (media !== "text/markdown" && media !== "text/html") continue;
    let q = 1;
    for (const param of pieces.slice(1)) {
      const m = /^q=([0-9.]+)$/i.exec(param);
      if (m) {
        const parsed = Number(m[1]);
        if (Number.isFinite(parsed)) q = parsed;
      }
    }
    if (media === "text/markdown") mdQ = Math.max(mdQ, q);
    if (media === "text/html") htmlQ = Math.max(htmlQ, q);
  }
  return mdQ > 0 && mdQ >= htmlQ;
}

interface NetEnv {
  isTestnet: boolean;
  site: string;
  gw: string;
  network: string;
  prefix: string;
  networkName: string;
  samplePdf: string;
  sampleFeed: string;
  sampleAddr: string;
  sampleTxid: string;
}

function netEnv(isTestnet: boolean): NetEnv {
  const site = isTestnet ? TESTNET_SITE_URL : MAINNET_SITE_URL;
  const gw = isTestnet ? TESTNET_GATEWAY_URL : MAINNET_GATEWAY_URL;
  return {
    isTestnet,
    site,
    gw,
    network: isTestnet ? "kaspa:testnet-10" : "kaspa:mainnet",
    prefix: isTestnet ? "kaspatest:" : "kaspa:",
    networkName: isTestnet ? "Kaspa Testnet 10" : "Kaspa Mainnet",
    samplePdf: site + "/sample.pdf",
    sampleFeed: site + "/feed.xml",
    sampleAddr: isTestnet
      ? "kaspatest:qzxwgn9qu5mxn379rkp54zs729hrsr5v6045eu8hpze0x8r8caq57w49l62en"
      : "kaspa:pzef8e0msgwqg9ez225j3mrk33zwvmqs2gndugwhqwmk9p465je8ggjzpj9u5",
    sampleTxid: isTestnet
      ? "<64_hex_tx_id>"
      : "1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8",
  };
}

function renderDocsIndexMarkdown(env: NetEnv): string {
  const lines: string[] = [
    "# KasGate Documentation (" + env.networkName + ")",
    "",
    "> Non custodial merchant checkout (KasGate Pay) and HTTP 402 pay per call APIs (GateKeeper) on " + env.networkName + ".",
    "",
    "- Website: " + env.site,
    "- Gateway: " + env.gw,
    "- Network: " + env.network + " (address prefix `" + env.prefix + "`)",
    "- Full docs bundle: " + env.site + "/llms-full.txt",
    "- Short index: " + env.site + "/llms.txt",
    "- OpenAPI 3.1: " + env.site + "/openapi.json and " + env.site + "/openapi.yaml",
    "",
    "Every guide is available as clean Markdown by appending `.md` or sending `Accept: text/markdown`.",
    "",
  ];

  for (const group of DOCS_GROUPS) {
    lines.push("## " + group.title, "", group.description, "");
    for (const guide of getGuidesByGroup(group.id)) {
      lines.push("- [" + guide.title + "](" + env.site + guide.href + ".md): " + guide.summary);
    }
    lines.push("");
  }

  return lines.join("\n");
}

const GUIDED_WOOCOMMERCE_DETAILS =
  "For WooCommerce, you confirm ownership with a signed 15 minute one time plugin pairing code that you generate inside WP Admin, under WooCommerce, Settings, Payments, KasGate Pay. No admin REST keys are required.";

const GUIDED_SHOPIFY_DETAILS =
  "For Shopify, Pay Link Assisted is the default mode (Mode B) and needs no Shopify Payments Partner approval. Payments Partner Dev Bridge (Mode A) is an opt in mode for stores that use the partner bridge.";

/** Guided Store Setup section shared by the store docs Markdown mirrors and /llms-full.txt. */
function guidedStoreSetupMarkdown(platform: "woocommerce" | "shopify" | "pay" | "gatekeeper"): string[] {
  const details =
    platform === "woocommerce" ? [GUIDED_WOOCOMMERCE_DETAILS] : platform === "shopify" ? [GUIDED_SHOPIFY_DETAILS] : [GUIDED_WOOCOMMERCE_DETAILS, GUIDED_SHOPIFY_DETAILS];
  return [
    "",
    "## Guided Store Setup",
    "",
    "Guided Store Setup is an optional helper that sits alongside self serve setup. It never replaces self serve setup, and you can finish every step yourself with the instructions on this page.",
    "",
    "Guided Store Setup is live on both Testnet 10 and Mainnet. You can still test on Testnet 10 first before connecting Mainnet if you prefer.",
    "",
    ...details.map((d) => "- " + d),
    "- Setup stays on Testnet 10 until a verified Testnet payment check passes and you approve going live.",
    "- Before every write, you review the exact change and give an explicit per step confirmation.",
    "- After 2 consecutive failures, setup stops and hands off to a person for human setup help.",
    "- The action log records every step, and one tap rollback can revert the staged changes.",
  ];
}

function renderGuideMarkdown(slug: string, env: NetEnv): string | null {
  switch (slug) {
    case "pay":
      return [
        "# KasGate Pay (" + env.networkName + ")",
        "",
        "Non custodial Kaspa checkout for stores, online checkouts, and in person counters. Buyers pay in KAS on Kaspa L1 while merchants choose to receive Direct KAS or auto settled USDC or USDT.",
        "",
        "## Live Settlement Rails",
        "",
        "- Direct KAS: buyer pays KAS on Kaspa L1 straight to the merchant address. Protocol fee 0.75% on orders from 26.67 KAS (0% below 26.67 KAS).",
        "- USDC (Base): buyer pays KAS; merchant receives USDC on Base (0% on chain protocol fee).",
        "- USDT (Base): buyer pays KAS; merchant receives USDT on Base (0% on chain protocol fee).",
        "- USDT (BNB): buyer pays KAS; merchant receives USDT on BNB (0% on chain protocol fee).",
        "- USDT (Solana): buyer pays KAS; merchant receives USDT on Solana (0% on chain protocol fee).",
        env.isTestnet
          ? "- kUSDT (Kaspa): experimental on Kaspa Testnet 10 only via KCC 20 covenant with 6 decimals."
          : "- kUSDT (Kaspa): available on Testnet 10 only and gated on Mainnet.",
        "",
        "## How the money moves (non custodial)",
        "",
        "- Direct KAS: the buyer sends KAS straight to the merchant's own `" + env.prefix + "` address, with the small KasGate protocol fee on orders from 26.67 KAS.",
        "- Stablecoin rails (USDC on Base, USDT on Base, USDT on BNB, and USDT on Solana): the buyer sends KAS straight to the instant swap partner's one time `" + env.prefix + "` deposit address for that locked quote, and the instant swap partner delivers the locked USDC or USDT directly to the merchant's destination address on their chosen chain. The on chain KasGate fee on stablecoin rails is 0% at every order size, so the buyer sends one single output transaction to that deposit address. KasGate never receives the deposit." + (env.isTestnet ? " On this testnet sandbox, stablecoin payouts are simulated and nothing is sent on any stablecoin chain." : ""),
        "- KasGate verifies on L1 that the transaction was accepted, that it pays the deposit address shown for that checkout, and that it covers the quoted sompi. Each txid can settle only one checkout.",
        "- KasGate never takes a deposit or holds merchant or buyer funds.",
        "- Refunds never pass through KasGate. Only KAS refunds are confirmed by logging the 64 hex Kaspa tx hash." + (env.isTestnet ? "" : " On Mainnet, USDC or USDT refund tx hashes cannot be confirmed, and the gateway refuses them."),
        "",
        "## One Line Embed (auto.js)",
        "",
        FENCE + "html",
        '<script src="' + env.site + '/pay/v1/auto.js" data-merchant="YOUR_MERCHANT_ID"></script>',
        FENCE,
        "",
        "## Supported Wallets and Receipts",
        "",
        "- Browser wallets: KasWare, Kastle, KaspaCom.",
        "- Fiat first checkout sheet: leads with the USD total, merchant name, countdown timer, and exact KAS amount, with sompi and quote internals tucked under Payment details.",
        "- Universal `kaspa:` QR and mobile handoff: direct single output KAS payments and 0% on chain fee orders offer an amount carrying Open in Kaspa wallet button plus a plain address QR fallback for Kaspium, Tangem, Ledger, OneKey, and Kaspa NG. When a protocol fee applies on an atomic two output stablecoin settlement, single output QR codes stay disabled and both outputs appear up front with a transaction ID fallback.",
        "- Optional card guide: when enabled, a collapsible Don't have KAS yet? guide lets buyers copy the payment address and exact KAS amount and open a non custodial fiat on ramp partner in a new tab without leaving the invoice.",
        "- Receipts: every settled payment issues a BIP 340 signed receipt verifiable against `" + env.gw + "/.well-known/kasgate-keys.json`, plus buyer 25 column tax CSV and printable PDF.",
        "",
        "## Accounting and tax exports",
        "",
        "The dashboard order export filters orders by the time they were created, using the selected UTC dates with both the first and last day included. The gateway accepts `from` and `to`, or `from_ts` and `to_ts`, for this date filter.",
        "",
        "Each export contains at most 10,000 orders, oldest first. If more orders match, narrow the date range to export the remaining orders.",
        "",
        "In the Orders and Bookkeeping CSV exports, `fiat_amount` and `fiat_currency` are the price in the currency the merchant set, for example 5.00 and EUR. Orders without a stored price currency show the USD amount and USD. `gross_fiat_usd` is the order value in USD. All three are empty on refund rows.",
        "",
        "In CSV exports, each completed refund has its own row with `refund_asset` and `refund_asset_amount`. `refund_asset` is KAS, USDC or USDT. `refund_asset_amount` is the exact refunded amount at the asset's own decimals: 8 for KAS and 6 for USDC and USDT.",
        "",
        "The Orders, Bookkeeping and Period & tax CSV exports include `refund_kas_usd_rate` (the KAS/USD rate stored when the refund completed) and `refund_usd_value` (the USD value of that refund), followed by three filing currency columns at the end: `filing_currency`, `kas_filing_rate_at_sale`, and `kas_filing_rate_at_refund`.",
        "",
        "Merchants can price payment links, POS charges, and checkout buttons in USD, EUR, GBP, CAD, AUD, JPY, CHF, NZD, SGD, HKD, SEK, NOK, DKK, or RON, with the 900 second rate lock unchanged (JPY amounts must be whole numbers). Stablecoin payouts stay pegged to USD, even when you price in another currency.",
        "",
        "Sale rows use the KAS/USD rate locked at checkout. Refund rows use the KAS/USD rate on the day the refund completed. Sale rows leave these two refund columns blank, as do older refunds that have no stored rate.",
        "",
        "## Helpful Links",
        "",
        "- Product page: " + env.site + "/pay",
        "- Get started: " + env.site + "/onboarding",
        "- WooCommerce guide: " + env.site + "/docs/woocommerce.md",
        "- Shopify guide: " + env.site + "/docs/shopify.md",
        ...guidedStoreSetupMarkdown("pay"),
      ].join("\n");

    case "woocommerce":
      return [
        "# KasGate Pay for WooCommerce (" + env.networkName + ")",
        "",
        "Accept Kaspa and auto settled USDC or USDT directly in your WooCommerce store with zero custody.",
        "",
        "## Setup Steps",
        "",
        "1. Create a merchant account at " + env.site + "/onboarding and generate a merchant API key in your dashboard.",
        "2. Download the WordPress plugin ZIP directly from " + env.site + "/downloads/woocommerce-kasgate-pay.zip, upload it in WordPress Plugins > Add New > Upload Plugin, and activate it.",
        "3. In WooCommerce Settings > Payments > KasGate Pay, enter your merchant API key and gateway URL (`" + env.gw + "`).",
        "4. Copy the webhook signing secret from the plugin settings into your KasGate dashboard webhook tab.",
        "5. Choose your preferred payout rail (Direct KAS, USDC on Base, USDT on Base, USDT on BNB, or USDT on Solana) and run a test order.",
        "",
        "## Store Currencies",
        "",
        "KasGate Pay supports USD, EUR, GBP, CAD, AUD, JPY, CHF, NZD, SGD, HKD, SEK, NOK, DKK and RON and sends the WooCommerce store currency with each order. The quote is locked for 900 seconds. For any other store currency, the plugin settings show a notice and KasGate Pay accepts only orders priced in USD. USDC and USDT payouts remain pegged to USD.",
        ...guidedStoreSetupMarkdown("woocommerce"),
      ].join("\n");

    case "shopify":
      return [
        "# KasGate Pay for Shopify (" + env.networkName + ")",
        "",
        "Start accepting KAS, USDC, and USDT on Shopify in two minutes using embeddable KasGate Pay buttons and hosted Checkout Links with direct wallet settlement.",
        "",
        "## Two Minute Quick Start (No Coding)",
        "",
        "1. Open a KasGate merchant account at " + env.site + "/onboarding and save your KAS, USDC, or USDT payout address.",
        "2. In your dashboard (" + env.site + "/dashboard#dash-pay), create an embeddable KasGate Pay button or hosted Checkout Link.",
        "3. Paste the button snippet into a Shopify product page or Custom Liquid block, or paste the Checkout Link into product pages, order emails, or invoices.",
        "",
        "## Advanced / Custom Developer Integration",
        "",
        "1. Approved Shopify Payments Partners can deploy the Node.js offsite payment bridge on a public HTTPS host.",
        "2. Configure your KasGate merchant API key and Shopify app credentials in the bridge.",
        "3. Connect the bridge webhook handler to verify KasGate HMAC signatures and mark Shopify orders paid on settlement.",
        ...guidedStoreSetupMarkdown("shopify"),
      ].join("\n");

    case "gatekeeper":
      return [
        "# GateKeeper HTTP 402 (" + env.networkName + ")",
        "",
        "GateKeeper turns any HTTP API into a pay per call endpoint settled in KAS on " + env.networkName + ".",
        "",
        "## How HTTP 402 Works",
        "",
        "1. A client calls `" + env.gw + "/p/<slug>` without payment.",
        "2. GateKeeper returns `402 Payment Required` with the exact KAS amount, recipient address, fee breakdown, and challenge details.",
        "3. The client pays the call price in KAS. Platform fee = max(ceil(1% of the price), 0.2 KAS), rounded up to a whole sompi. The 0.2 KAS minimum exists because it is the practical minimum size of a separate fee output on L1.",
        "   With `kaspa-exact-v1` the fee is included in `amount` and paid in one transaction: output 0 to the owner's `payTo`, output 1 to the treasury. With k402 `kaspa-utxo` the price is `amount_sompi` plus `facilitator_fee`; `facilitator_fee` is only the k402 field name, and KasGate uses no third party facilitator. The `exact` scheme carries no platform fee.",
        "   `batch-settlement` and the `additive` and `hash-chain-additive` profiles are not supported. With `@kaspa-x402/client`, Mainnet needs `allowMainnet: true`.",
        "   Worked example: a 0.6 KAS call sends 0.4 KAS to the owner and 0.2 KAS as the fee. Kaspa network fees are passed on at cost. These are the Mainnet rules. Testnet matches them when requests send `X-KasGate-Fee-Version: 2`. Fee details: " + env.site + "/legal/fees#gatekeeper",
        "   " + gatekeeperPaymentLine(env.isTestnet),
        "   " + PREPAID_CREDIT_FEE_LINE,
        "4. The client retries with payment proof and receives the upstream response plus a signed receipt.",
        "",
        "## Trust Guarantees",
        "",
        "- Free trials: eligible endpoints let callers run free trial calls with no wallet before funding.",
        "- Failed delivery auto credits: nothing is charged if the upstream API fails to deliver a response.",
        "",
        "## Listing Your API",
        "",
        "- Guided seller flow: " + env.site + "/sell",
        "- Directory: " + env.site + "/directory",
        "- OpenAPI 3.1: " + env.site + "/openapi.json",
        ...guidedStoreSetupMarkdown("gatekeeper"),
      ].join("\n");

    case "directory":
      return [
        "# Directory Categories and Utility Pack (" + env.networkName + ")",
        "",
        "The KasGate Directory organizes pay per call APIs into five categories: Kaspa, Market Data, Web Tools, Network & Security, and Utilities.",
        "",
        "## Machine Readable Directory",
        "",
        "- JSON catalog: `" + env.gw + "/v1/directory`",
        "- Directory manifest: `" + env.site + "/directory/manifest.json`",
        "- Interactive browser playground: `" + env.site + "/directory`",
        "",
        "## Self Hosted Utility Pack Examples",
        "",
        FENCE + "bash",
        'curl "' + env.gw + '/p/url-screenshot?url=https://example.com&format=png&width=1280&height=800"',
        'curl "' + env.gw + '/p/pdf-to-markdown?url=' + env.samplePdf + '&max_pages=25"',
        'curl "' + env.gw + '/p/domain-security?domain=kasgate.app"',
        'curl "' + env.gw + '/p/rss-to-json?url=' + env.sampleFeed + '&limit=20"',
        'curl "' + env.gw + '/p/web-metadata?url=https://example.com&include_sitemap=true&max_sitemap_urls=50"',
        FENCE,
        "",
        "Optional query parameters include `full_page=true` on `url-screenshot` and `dkim_selector` on `domain-security`.",
      ].join("\n");

    case "kaspa-l1": {
      const kcc20 = env.isTestnet
        ? [
            "### KCC20 Transaction Decoder (Testnet 10 only)",
            "",
            "Decodes KCC20 token operations from a Testnet 10 transaction by `tx_id`. Available exclusively on Testnet 10 and not active on Mainnet.",
            "",
            FENCE + "bash",
            'curl -i "' + TESTNET_GATEWAY_URL + "/p/kcc20-decode?tx_id=" + env.sampleTxid + '"',
            FENCE,
            ...(env.isTestnet ? ["", "Replace `<64_hex_tx_id>` with the `tx_id` returned by the free trial for `kaspa-tx-decode` in the Testnet 10 directory at " + TESTNET_SITE_URL + "/directory. That trial chooses its own default transaction."] : []),
          ]
        : [
            "KCC20 transaction decoding (`/p/kcc20-decode`) is available exclusively on the Testnet 10 sandbox at " +
              TESTNET_SITE_URL +
              "/docs/kaspa-l1 and is not live on Mainnet.",
          ];
      return [
        "# Kaspa L1 Webhooks and Pay Per Call APIs (" + env.networkName + ")",
        "",
        "Subscribe to real time signed HTTPS webhooks for Kaspa Layer 1 UTXO activity and query pay per call Kaspa UTXO and transaction decoder APIs.",
        "",
        "Gateway: " + env.gw,
        "",
        "## Real Time Kaspa L1 Webhooks",
        "",
        "Authenticate with your merchant session Bearer token (`Authorization: Bearer kgs_your_session_token`) or manage subscriptions from the dashboard. Every subscription monitors one Kaspa address and posts signed JSON events to your HTTPS endpoint.",
        "",
        "- `GET /api/l1-webhooks/subscriptions`: list active and paused subscriptions plus account limits and fee parameters.",
        "- `POST /api/l1-webhooks/subscriptions`: create a subscription for a watched Kaspa address. Accepts `X-KasGate-Prepaid` or `PAYMENT-SIGNATURE`; returns 402 with `PAYMENT-REQUIRED` if unpaid, or 201 with a one time `whsec_` signing secret.",
        "- `PATCH /api/l1-webhooks/subscriptions/{sub_id}`: update `status` (active or paused), `target_url`, `events`, or `min_confirmations`.",
        "- `DELETE /api/l1-webhooks/subscriptions/{sub_id}`: delete a subscription and stop future deliveries (returns HTTP 204).",
        "- `GET /api/l1-webhooks/subscriptions/{sub_id}/deliveries?limit=25`: inspect recent delivery attempts, HTTP status codes, and errors (limit 1 to 100).",
        "- `POST /api/l1-webhooks/subscriptions/{sub_id}/test`: dispatch a signed test event to the target URL and return the delivery record.",
        "",
        "### Create subscription example",
        "",
        "Send either `X-KasGate-Prepaid` for prepaid credit billing or retry with `PAYMENT-SIGNATURE` after receiving HTTP 402 with a `PAYMENT-REQUIRED` challenge header. On HTTP 201, store the returned `signing_secret` (`whsec_...`) immediately because it is shown once.",
        "",
        "When you pay with `PAYMENT-SIGNATURE`, the header is Base64 JSON and must include `rawTx`, the JSON serialized signed Kaspa transaction, together with `txId`, `payerAddress`, and the `nonce` from the 402 challenge. A `PAYMENT-SIGNATURE` without `rawTx` is rejected.",
        "",
        FENCE + "bash",
        'curl -i -X POST "' + env.gw + '/api/l1-webhooks/subscriptions" \\',
        '  -H "Authorization: Bearer kgs_your_session_token" \\',
        '  -H "Content-Type: application/json" \\',
        '  -H "X-KasGate-Prepaid: your_prepaid_token" \\',
        "  -d '{",
        '    "address": "' + env.sampleAddr + '",',
        '    "target_url": "https://api.example.com/webhooks/kaspa",',
        '    "events": ["utxo.incoming", "utxo.outgoing", "utxo.confirmed"],',
        '    "min_confirmations": 1,',
        '    "billing_mode": "prepaid"',
        "  }'",
        FENCE,
        "",
        "Example decoded `PAYMENT-SIGNATURE` payload:",
        "",
        FENCE + "json",
        '{"txId":"<transaction id>","rawTx":"<JSON serialized signed Kaspa transaction>","payerAddress":"' + env.sampleAddr + '","nonce":"<nonce from the 402>"}',
        FENCE,
        "",
        "## Event Schemas",
        "",
        "- `utxo.incoming`: fired when a new unspent output appears on the watched address.",
        "- `utxo.outgoing`: fired when a previously tracked output on the watched address is spent.",
        "- `utxo.confirmed`: fired once an incoming output reaches your configured `min_confirmations` threshold (1 to 1000).",
        "",
        FENCE + "json",
        "{",
        '  "event_id": "evt_01J9K4X2P8Q7R6S5T4U3W1X9",',
        '  "event_type": "utxo.incoming",',
        '  "network": "' + env.network + '",',
        '  "subscription_id": "3f9a1c82-7b4d-4e91-a210-6c5d8e9f0a1b",',
        '  "address": "' + env.sampleAddr + '",',
        '  "tx_id": "' + env.sampleTxid + '",',
        '  "outpoint_index": 0,',
        '  "amount_sompi": "150000000",',
        '  "confirmations": 1,',
        '  "occurred_at": "2026-12-24T12:00:00Z"',
        "}",
        FENCE,
        "",
        "## HMAC SHA256 Signature Verification",
        "",
        "Every webhook request includes an `X-KasGate-Signature` header formatted as `t=<unix_seconds>,v1=<hex_hmac>`. Compute the HMAC SHA256 digest of `<timestamp>.<raw_request_body>` using your `whsec_` secret, compare in constant time, and reject timestamps outside a five minute replay window (300 seconds).",
        "",
        FENCE + "typescript",
        'import { createHmac, timingSafeEqual } from "node:crypto";',
        "",
        "const REPLAY_WINDOW_SECONDS = 300; // five minute replay window",
        "",
        "export function verifyKasGateSignature(",
        "  rawBody: string,",
        "  signatureHeader: string | null,",
        "  signingSecret: string,",
        "  nowSeconds = Math.floor(Date.now() / 1000),",
        "): boolean {",
        "  if (!signatureHeader) return false;",
        "  const parts = Object.fromEntries(",
        '    signatureHeader.split(",").map((pair) => {',
        '      const [k, ...rest] = pair.trim().split("=");',
        '      return [k, rest.join("=")];',
        "    }),",
        "  );",
        "  const timestamp = Number(parts.t);",
        "  const digestHex = parts.v1;",
        "  if (!Number.isFinite(timestamp) || !digestHex) return false;",
        "  if (Math.abs(nowSeconds - timestamp) > REPLAY_WINDOW_SECONDS) return false;",
        '  const expected = createHmac("sha256", signingSecret)',
        "    .update(`\${timestamp}.\${rawBody}`)",
        '    .digest("hex");',
        '  const a = Buffer.from(digestHex, "hex");',
        '  const b = Buffer.from(expected, "hex");',
        "  return a.length === b.length && timingSafeEqual(a, b);",
        "}",
        FENCE,
        "",
        FENCE + "python",
        "import hashlib",
        "import hmac",
        "import time",
        "",
        "REPLAY_WINDOW_SECONDS = 300  # five minute replay window",
        "",
        "def verify_kasgate_signature(raw_body: bytes, header: str | None, secret: str) -> bool:",
        "    if not header:",
        "        return False",
        '    parts = dict(item.strip().split("=", 1) for item in header.split(",") if "=" in item)',
        '    ts_raw = parts.get("t")',
        '    sig_hex = parts.get("v1")',
        "    if not ts_raw or not sig_hex or not ts_raw.isdigit():",
        "        return False",
        "    timestamp = int(ts_raw)",
        "    if abs(int(time.time()) - timestamp) > REPLAY_WINDOW_SECONDS:",
        "        return False",
        '    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body',
        '    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()',
        "    return hmac.compare_digest(sig_hex, expected)",
        FENCE,
        "",
        "## SSRF Protection, Rate Limits, and KAS Billing",
        "",
        "- Target URL safety: only public `https://` URLs are accepted. Private IP ranges, loopback addresses, link local metadata hosts, and redirects to internal networks are blocked at validation and delivery time.",
        "- Quotas and backoff: each subscription includes a delivery quota and billing window returned in `limits`. Failed deliveries retry with exponential backoff, and repeated consecutive failures are surfaced on your subscription card.",
        "- KAS billing: pay for subscription creation with a prepaid credit token (`billing_mode: \"prepaid\"` and `X-KasGate-Prepaid`) or settle on demand via HTTP 402 (`billing_mode: \"402\"` and `PAYMENT-SIGNATURE`).",
        "",
        "## Pay Per Call Kaspa L1 APIs",
        "",
        "Listed under the `kaspa` directory category. Each endpoint costs `60000000` sompi (`0.6 KAS`) per call and includes `1` free trial call (`free_trial_calls=1`). A request without payment returns HTTP 402 with the payment terms.",
        "",
        "### Kaspa Address UTXOs (Mainnet and Testnet 10)",
        "",
        "Returns live unspent transaction outputs for a Kaspa address from a pruned node, with outpoint, sompi value, script public key, and block DAA score.",
        "",
        FENCE + "bash",
        'curl -i "' + env.gw + "/p/kaspa-utxos?address=" + env.sampleAddr + '&limit=100"',
        FENCE,
        "",
        "### Kaspa Transaction Decoder (Mainnet and Testnet 10)",
        "",
        "Decodes a Kaspa transaction by 64 character hex `tx_id`, returning normalized inputs, outputs, payload bytes, and confirmation metadata.",
        "",
        FENCE + "bash",
        'curl -i "' + env.gw + "/p/kaspa-tx-decode?tx_id=" + env.sampleTxid + '"',
        FENCE,
        ...(env.isTestnet ? ["", "Replace `<64_hex_tx_id>` with the `tx_id` returned by the free trial for `kaspa-tx-decode` in the Testnet 10 directory at " + TESTNET_SITE_URL + "/directory. That trial chooses its own default transaction."] : []),
        "",
        ...kcc20,
        "",
        "Manage subscriptions in `" + env.site + "/dashboard?tab=l1-webhooks`.",
      ].join("\n");
    }

    case "any-language":
      return [
        "# Call KasGate in Any Language via HTTP 402 (" + env.networkName + ")",
        "",
        "Any HTTP client in cURL, Python, JavaScript, TypeScript, Go, Rust, C#, Java, PHP, or Ruby can call paid GateKeeper endpoints without a proprietary SDK.",
        "",
        "## Probe a Paid Endpoint",
        "",
        FENCE + "bash",
        "curl -i " + env.gw + "/p/kaspa-network",
        FENCE,
        "",
        "## Code Generation Specs",
        "",
        "- OpenAPI JSON: " + env.site + "/openapi.json",
        "- OpenAPI YAML: " + env.site + "/openapi.yaml",
        "- Gateway base URL: " + env.gw,
        "",
        "## Fees",
        "",
        "Platform fee = max(ceil(1% of the price), 0.2 KAS), rounded up to a whole sompi. The 0.2 KAS minimum exists because it is the practical minimum size of a separate fee output on L1.",
        "",
        "With `kaspa-exact-v1` the fee is included in `amount` and paid in one transaction: output 0 to the owner's `payTo`, output 1 to the treasury. With k402 `kaspa-utxo` the price is `amount_sompi` plus `facilitator_fee`; `facilitator_fee` is only the k402 field name, and KasGate uses no third party facilitator. The `exact` scheme carries no platform fee. k402 also adds an identifying amount under 0.01 KAS to the owner.",
        "",
        "`batch-settlement` and the `additive` and `hash-chain-additive` profiles are not supported. With `@kaspa-x402/client`, Mainnet needs `allowMainnet: true`.",
        "",
        "Worked example: a 0.6 KAS call sends 0.4 KAS to the owner and 0.2 KAS as the fee. Kaspa network fees are passed on at cost. These are the Mainnet rules. Testnet matches them when requests send `X-KasGate-Fee-Version: 2`.",
        "",
        "Fee details: " + env.site + "/legal/fees#gatekeeper",
      ].join("\n");

    case "metered-pricing":
      return [
        "# Metered Pricing (" + env.networkName + ")",
        "",
        "Metered endpoints reserve a maximum per call amount from the caller prepaid balance, call your upstream API, and settle only the actual usage reported by your response headers (refunding any unused reserve immediately).",
        "",
        "## How It Works",
        "",
        "1. Configure an endpoint with metered pricing and a max reserve cap in your seller dashboard.",
        "2. Return the actual consumed units or sompi in the response metering header.",
        "3. GateKeeper settles the exact consumed amount and credits the unused difference back to the caller balance.",
      ].join("\n");

    case "kasrelay":
      return [
        "# Selling Kaspa Node Access with KasRelay (" + env.networkName + ")",
        "",
        "List your Kaspa node as a paid endpoint, publish live block sync health badges to buyers, and earn KAS per call (1.5% KasRelay protocol fee).",
        "",
        "## Pricing Abuse Resistance",
        "",
        "- Price spike warnings and Paused badges surface abrupt price changes in the directory.",
        "- Buyers and autonomous agents can send price pinning headers to refuse calls that exceed their expected sompi ceiling.",
        "- Receipt backed disputes feed seller reputation and automatic temporary circuit breaking.",
      ].join("\n");

    case "reputation":
      return [
        "# Seller Reputation (" + env.networkName + ")",
        "",
        "Seller reputation scores (0 to 100) reflect verified paid call success rate, distinct payers over 30 days, and seller tenure.",
        "",
        "## Inspecting Reputation",
        "",
        FENCE + "bash",
        "curl " + env.gw + "/v1/directory",
        FENCE,
        "",
        "New sellers start without a numeric score until enough distinct payers complete settled calls.",
      ].join("\n");

    case "channels":
      return [
        "# Payment Channels (" + env.networkName + ")",
        "",
        "Payment channels let a buyer fund one on chain deposit and pay for many sequential API calls before closing the channel.",
        "",
        "## Network Availability",
        "",
        "- Payment channels are live on Kaspa Testnet 10 (`https://gw-testnet.kasgate.app/v1/channels/params?slug=kaspa-network`).",
        "- Mainnet payment channels remain gated while the live Testnet 10 rollout matures.",
        "",
        FENCE + "bash",
        'curl "https://gw-testnet.kasgate.app/v1/channels/params?slug=kaspa-network"',
        FENCE,
      ].join("\n");

    case "covenants":
      return [
        "# Covenant Upgrades (Testnet 10 Only)",
        "",
        "KasGate covenant upgrades cover streaming micro call vaults, KasRelay node staking vaults, and covenant bound compute credit vouchers.",
        "",
        "## Availability",
        "",
        "- Covenant features are available on Kaspa Testnet 10 only until Kaspa Mainnet covenant activation.",
        "- Live Testnet 10 parameters endpoint: `https://gw-testnet.kasgate.app/v1/covenants/params`.",
        "",
        FENCE + "bash",
        "curl https://gw-testnet.kasgate.app/v1/covenants/params",
        FENCE,
      ].join("\n");

    case "private-402":
      return [
        "# Private 402 (" + env.networkName + ")",
        "",
        "Private 402 encrypts request and response bodies end to end between buyer and seller using the seller published public key so the gateway relays ciphertext only.",
        "",
        env.isTestnet ? "Private 402 is available on Kaspa Testnet 10 only." : "Private 402 is available on Testnet 10 only and is not enabled on Mainnet.",
        "",
        "## What Is Hidden vs Visible",
        "",
        "- Hidden from the gateway: request parameters, request body, and upstream response body.",
        "- Visible for settlement: endpoint slug, HTTP 402 payment amount, and on chain or prepaid settlement proof.",
      ].join("\n");

    case "zk-receipts":
      return [
        "# ZK Receipts (Research Trial)",
        "",
        "ZK receipts demonstrate how a caller can prove a paid API call settled for an endpoint without disclosing the underlying buyer address or transaction id.",
        "",
        "This feature is currently a local dry run research preview.",
      ].join("\n");

    case "mcp": {
      const claude = env.isTestnet
        ? "claude mcp add kasgate -s user -e KASGATE_NETWORK=testnet-10 -- npx -y @kasgate/mcp-server@latest --network testnet-10"
        : "claude mcp add kasgate -s user -- npx -y @kasgate/mcp-server@latest";
      const generic = env.isTestnet
        ? "KASGATE_NETWORK=testnet-10 npx -y @kasgate/mcp-server --network testnet-10"
        : "npx -y @kasgate/mcp-server";
      const networkNote = env.isTestnet
        ? "This site runs on Kaspa Testnet 10. Always pass `--network testnet-10` or set `KASGATE_NETWORK=testnet-10` so the first run creates a Testnet 10 `kaspatest:` wallet instead of a Mainnet `kaspa:` wallet. Use the short network name `testnet-10`: the CAIP form `KASGATE_NETWORK=kaspa:testnet-10` is rejected by the MCP server."
        : "This site runs on Kaspa Mainnet, which is the MCP server default. You can also pass `--network mainnet` or set `KASGATE_NETWORK=mainnet` explicitly.";
      return [
        "# MCP Server and Agent Wallet (" + env.networkName + ")",
        "",
        "Give Claude Code, Cursor, or any MCP client access to KasGate pay per call APIs, free trials, and local self custodial KAS payments in one command.",
        "",
        "Gateway: " + env.gw,
        "",
        "## One Line Setup",
        "",
        "Claude Code:",
        "",
        FENCE + "bash",
        claude,
        FENCE,
        "",
        "Cursor or generic MCP client:",
        "",
        FENCE + "bash",
        generic,
        FENCE,
        "",
        networkNote,
        "",
        "Create the local agent wallet explicitly (optional, needs Node.js 20 or newer):",
        "",
        FENCE + "bash",
        env.isTestnet ? "npx @kasgate/mcp-server init --network testnet-10" : "npx @kasgate/mcp-server init --network mainnet",
        FENCE,
        "",
        "## Local Wallet Security",
        "",
        "- On first run, the MCP server initializes a local wallet under `~/.kasgate/` with strict `0600` file permissions.",
        "- Your private key never leaves your machine.",
        "- Eligible directory endpoints can be tested free with no wallet before funding.",
        "",
        "## Tools",
        "",
        "- `list_directory`: list public paid endpoints from the KasGate directory with pricing in KAS and sompi. Optional `search` and `category` filters.",
        "- `quote_endpoint`: quote the current price, supported payment rails, and local spend policy for an endpoint without paying. Inputs: `slug` (required), optional `subpath`, optional `method`.",
        "- `call_paid_endpoint`: call a KasGate paid endpoint through the fail closed Agent Wallet guardrails. Inputs: `slug` (required), optional `subpath`, optional `method` (`GET`, `POST`, `PUT`, `DELETE`), optional `body`, optional `headers`, and optional `query`.",
        "- `query` on `call_paid_endpoint`: an object of query parameters appended to `/p/<slug>` before quoting or paying, for example `{\"slug\":\"kaspa-utxos\",\"query\":{\"address\":\"" + env.sampleAddr + "\"}}` or `{\"slug\":\"kaspa-tx-decode\",\"query\":{\"tx_id\":\"" + env.sampleTxid + "\"}}`. Values must be strings, finite numbers, or booleans." + (env.isTestnet ? " On Testnet 10, replace `<64_hex_tx_id>` with the `tx_id` returned by the free trial for `kaspa-tx-decode` in the directory. That trial chooses its own default transaction." : ""),
        "- `wallet_status`: return the Agent Wallet public Kaspa address, network, balance, active spend caps, 24 hour spend usage, and seller allowlist. Never exposes private keys.",
        "- `pay_invoice_with_kas`: quote, pay, or track an external invoice with KAS within wallet and per agent spending limits. The wallet owner must enable it locally with `KASGATE_INVOICE_PAYMENTS_ENABLED=true`. Standard x402 endpoints that require signed payments are refused.",
        "",
        "## Environment Variables",
        "",
        "- `KASGATE_NETWORK`: `testnet-10` or `mainnet`. Defaults to `mainnet` when unset.",
        "- `KASGATE_GATEWAY_URL`: override the gateway base URL. Defaults to " + env.gw + " for " + env.networkName + ".",
        "- `KASGATE_AGENT_BUDGET_KEY`: a scoped `kgb_` agent budget key. Calls paid with it draw from the merchant owner's prepaid balance with that endpoint's seller.",
        "- `KASGATE_MAX_PER_CALL_KAS`: a local per call cap in KAS, enforced on your machine.",
        "- `KASGATE_DAILY_LIMIT_KAS`: a local daily cap in KAS, enforced on your machine.",
        "",
        FENCE + "bash",
        ...(env.isTestnet ? ["export KASGATE_NETWORK=testnet-10"] : []),
        "export KASGATE_GATEWAY_URL=" + env.gw,
        "export KASGATE_AGENT_BUDGET_KEY=kgb_your_key_here",
        "export KASGATE_MAX_PER_CALL_KAS=0.5",
        "export KASGATE_DAILY_LIMIT_KAS=5",
        FENCE,
        "",
        "Scoped budget keys are covered in `" + env.site + "/docs/agent-budgets.md`.",
        "",
        "## Agent Discovery",
        "",
        "- AI Catalog: " + env.site + "/.well-known/ai-catalog.json",
        "- MCP server card: " + env.site + "/.well-known/mcp/server-card.json",
        "- OpenAI Agents SDK and Vercel AI SDK stdio MCP example: https://github.com/Kasgate/kasgate#agent-framework-example",
      ].join("\n");
    }

    case "agent-budgets": {
      const claude = env.isTestnet
        ? "claude mcp add kasgate -s user -e KASGATE_NETWORK=testnet-10 -- npx -y @kasgate/mcp-server@latest --network testnet-10"
        : "claude mcp add kasgate -s user -- npx -y @kasgate/mcp-server@latest";
      const generic = env.isTestnet
        ? "KASGATE_NETWORK=testnet-10 npx -y @kasgate/mcp-server --network testnet-10"
        : "npx -y @kasgate/mcp-server";
      return [
        "# Agent Budgets and One Line MCP Onboarding (" + env.networkName + ")",
        "",
        "Issue scoped `kgb_` agent budget keys from `" + env.site + "/dashboard?tab=agent-budgets` so autonomous workers can pay for APIs within strict server enforced limits.",
        "",
        "A scoped agent key draws from the merchant owner's prepaid balance with that endpoint's seller.",
        "",
        "## One Line MCP Onboarding",
        "",
        FENCE + "bash",
        claude,
        generic,
        FENCE,
        "",
        "## Budget Controls",
        "",
        "- Per call cap (`max_per_call_sompi`)",
        "- Daily spend limit (`daily_limit_sompi`)",
        "- Lifetime total limit (`total_limit_sompi`)",
        "- Optional endpoint allowlist (`allowed_endpoint_slugs`)",
        "- Optional expiration timestamp (`expires_at`) and one click instant revoke",
        "",
        "Caps must satisfy per call cap at most daily limit, and daily limit at most total limit. 1 KAS equals 100,000,000 sompi.",
        "",
        "## API Endpoints",
        "",
        "Gateway: " + env.gw + ". Authenticate every request with your merchant API key as a bearer token: `Authorization: Bearer kg_your_merchant_api_key`.",
        "",
        "- `GET " + env.gw + "/api/agent-budgets/keys`: list your budget keys with caps, spend so far, allowlist, expiry, and status. The plaintext key is never returned again.",
        "- `POST " + env.gw + "/api/agent-budgets/keys`: create a budget key. Returns the one time plaintext `kgb_` key plus the key record.",
        "- `POST " + env.gw + "/api/agent-budgets/keys/{key_id}/revoke`: revoke a budget key instantly. Revoked keys can no longer pay for calls.",
        "",
        "### Create a budget key",
        "",
        "Request fields: `label`, `max_per_call_sompi`, `daily_limit_sompi`, `total_limit_sompi`, and optionally `allowed_endpoint_slugs` and `expires_at` as an ISO 8601 timestamp.",
        "",
        FENCE + "bash",
        "curl -sS -X POST " + env.gw + "/api/agent-budgets/keys \\",
        '  -H "Authorization: Bearer kg_your_merchant_api_key" \\',
        '  -H "Content-Type: application/json" \\',
        '  -d \'{"label":"Research agent","max_per_call_sompi":50000000,"daily_limit_sompi":500000000,"total_limit_sompi":5000000000,"allowed_endpoint_slugs":["kaspa-utxos"]}\'',
        FENCE,
        "",
        "Response (HTTP 201): `key` is the one time plaintext `kgb_` key, and `item` is the key record with `id`, `key_prefix`, `label`, `max_per_call_sompi`, `daily_limit_sompi`, `total_limit_sompi`, `spent_today_sompi`, `spent_total_sompi`, `allowed_endpoint_slugs`, `expires_at`, `status`, `created_at`, and `last_used_at`.",
        "",
        "### List budget keys",
        "",
        FENCE + "bash",
        "curl -sS " + env.gw + "/api/agent-budgets/keys \\",
        '  -H "Authorization: Bearer kg_your_merchant_api_key"',
        FENCE,
        "",
        "Response (HTTP 200): `keys`, an array of key records. Later listings show only the key prefix.",
        "",
        "### Revoke a budget key",
        "",
        FENCE + "bash",
        "curl -sS -X POST " + env.gw + "/api/agent-budgets/keys/{key_id}/revoke \\",
        '  -H "Authorization: Bearer kg_your_merchant_api_key"',
        FENCE,
        "",
        "Response (HTTP 200): `item`, the revoked key record with `status` set to `revoked`.",
        "",
        "## Environment Variables",
        "",
        FENCE + "bash",
        'export KASGATE_AGENT_BUDGET_KEY="kgb_your_scoped_key"',
        'export KASGATE_MAX_PER_CALL_KAS="0.5"',
        'export KASGATE_DAILY_LIMIT_KAS="5"',
        ...(env.isTestnet ? ["export KASGATE_NETWORK=testnet-10"] : []),
        "export KASGATE_GATEWAY_URL=" + env.gw,
        FENCE,
        "",
        "- `KASGATE_AGENT_BUDGET_KEY`: the scoped budget key your agent uses.",
        "- `KASGATE_MAX_PER_CALL_KAS`: a local per call cap in KAS, enforced on your machine.",
        "- `KASGATE_DAILY_LIMIT_KAS`: a local daily cap in KAS, enforced on your machine.",
        "- `KASGATE_NETWORK`: `testnet-10` or `mainnet`.",
        "- `KASGATE_GATEWAY_URL`: override the gateway base URL.",
        "",
        "Local caps apply in addition to the caps stored with the key, so the stricter limit wins. Combine server side budget keys with local client caps for defense in depth.",
      ].join("\n");
    }

    case "agent-keys":
      return [
        "# Agent Sub Keys and Earn and Spend Hooks (" + env.networkName + ")",
        "",
        "Create scoped sub keys for autonomous agents and connect earn and spend hooks so services can receive KAS revenue and pay downstream HTTP 402 APIs automatically.",
        "",
        "For bounded spending limits with one click revocation, also see `" + env.site + "/docs/agent-budgets.md`.",
      ].join("\n");

    case "mpp":
      return [
        "# Machine Payments Protocol (method=kaspa) (" + env.networkName + ")",
        "",
        "GateKeeper implements the Machine Payments Protocol (`WWW-Authenticate: Payment` / `Authorization: Payment`) with `method=\"kaspa\"` alongside native HTTP 402 headers.",
        "",
        "## Key Endpoints",
        "",
        "- Gateway base: " + env.gw,
        "- Mainnet API: " + MAINNET_API_URL,
        "- Discovery catalog: " + env.gw + "/v1/directory",
        "- OpenAPI 3.1: " + env.site + "/openapi.json",
      ].join("\n");

    default:
      return null;
  }
}

const DOC_SLUG_RE = /^[a-z0-9-]+$/;

/**
 * Resolves a single path segment used by /api/docs-markdown/<slug>.
 * "index" maps to /docs, any other segment maps to /docs/<slug>.
 * Returns null for malformed segments (anything outside [a-z0-9-]) and unknown slugs.
 */
export function getDocMarkdownForSlug(slug: string, isTestnet: boolean = IS_TESTNET): string | null {
  let decoded = slug;
  try {
    decoded = decodeURIComponent(slug);
  } catch {
    return null;
  }
  if (!DOC_SLUG_RE.test(decoded)) return null;
  if (decoded === "index") return getDocMarkdown("/docs", isTestnet);
  if (!VALID_SLUGS.has(decoded) && decoded !== PAY_ANY_INVOICE_DOC_SLUG) return null;
  return getDocMarkdown("/docs/" + decoded, isTestnet);
}

/** Shared HTTP response for Markdown docs routes: 200 Markdown, or 404 plain text. */
export function docsMarkdownResponse(markdown: string | null): Response {
  if (markdown === null) {
    return new Response("Not Found\n", {
      status: 404,
      headers: {
        "Content-Type": "text/plain; charset=utf-8",
        "Cache-Control": "no-store",
        Vary: "Accept",
        "X-Content-Type-Options": "nosniff",
        "X-Robots-Tag": "noindex",
      },
    });
  }
  return new Response(markdown, {
    status: 200,
    headers: {
      "Content-Type": "text/markdown; charset=utf-8",
      "Cache-Control": "public, max-age=300, s-maxage=300, stale-while-revalidate=600",
      Vary: "Accept",
      "X-Content-Type-Options": "nosniff",
        "X-Robots-Tag": "noindex",
    },
  });
}

/** Returns clean, network-aware Markdown for /docs or any /docs/<slug> page, or null if unknown. */
export function getDocMarkdown(rawPath: string, isTestnet: boolean = IS_TESTNET): string | null {
  const normalized = normalizeDocPath(rawPath);
  if (!normalized) return null;
  const env = netEnv(isTestnet);
  if (normalized === "/docs") return renderDocsIndexMarkdown(env);
  const slug = normalized.slice("/docs/".length);
  if (slug === PAY_ANY_INVOICE_DOC_SLUG) return renderPayAnyInvoiceMarkdown(env);
  return renderGuideMarkdown(slug, env);
}

/** Payment routing summary for the GateKeeper docs. The GateKeeper client prefers a funded vault or prepaid balance on Testnet only. */
export function gatekeeperPaymentLine(isTestnet: boolean = IS_TESTNET): string {
  return isTestnet
    ? "Direct Kaspa L1 from the 0.6 KAS minimum. Below 20 KAS, the GateKeeper client pays from a funded vault or prepaid balance first when one exists."
    : "Direct Kaspa L1 from the 0.6 KAS minimum.";
}

/** Complete network-aware documentation bundle published at /llms-full.txt. */
export function llmsFullTxt(isTestnet: boolean = IS_TESTNET): string {
  const env = netEnv(isTestnet);
  const sections: string[] = [
    llmsTxt(isTestnet).trim(),
    "",
    "---",
    "",
    renderDocsIndexMarkdown(env).trim(),
  ];

  for (const guide of DOCS_GUIDES) {
    const md = renderGuideMarkdown(guide.slug, env);
    if (md) {
      sections.push("", "---", "", md.trim());
    }
  }

  return sections.join("\n") + "\n";
}

function renderPayAnyInvoiceMarkdown(env: NetEnv): string {
  return [
    "# Pay any invoice with KAS (" + env.networkName + ")",
    "",
    "Pay any invoice with KAS lets a buyer settle a store's USDC or USDT invoice by sending KAS. Our swap partner will send the exact amount directly to the store. KasGate never holds your funds.",
    "",
    env.isTestnet
      ? "On Testnet 10 every payment is simulated. This is a test payment. No real money will be sent to the store."
      : "On Mainnet this page is not available yet. It shows a short notice and no form until it is enabled.",
    "",
    "Page: " + env.site + "/pay-any-invoice",
    "",
    "## Supported rails",
    "",
    "- USDC on Base",
    "- USDT on Base",
    "- USDT on BNB Smart Chain",
    "- USDT on Solana",
    "",
    "The page offers only the rails the payment service lists. Invoices that need a memo, a destination tag or a contract call are not supported.",
    "",
    "## Payment limits",
    "",
    "- The invoice amount must be greater than $0.",
    "- The maximum invoice amount is $250 per payment.",
    "- Simulated payments on Testnet 10 require a deposit of at least 5 KAS. For live payments, the minimum and maximum KAS deposit depend on the swap quote.",
    "- USDC and USDT are counted as one USD per token. If an amount is outside these limits, the error response states the active limits.",
    "- The payment form reads the current limits from the public configuration at `GET /v1/invoice-swaps/config`.",
    "",
    "## How to pay",
    "",
    "1. Enter the store address, the amount, the chain and asset, when the invoice expires, and your KAS refund address. You can also paste an invoice link.",
    "2. Review the quote: the full store address, the exact amount the store receives, the KAS amount and the Swap spread.",
    "3. Confirm, then send the exact KAS amount to the payment address shown, by QR code or by copying the address.",
    "4. Follow the status on the same page. When the store is paid, the store payment transaction is shown for you to share with the store.",
    "",
    "## Quote expiry",
    "",
    "- Each quote shows a countdown. A quote lasts at most 15 minutes.",
    "- Sending KAS closes 60 seconds before the quote expires. After that, get a new quote.",
    "- The invoice needs at least four minutes left when you ask for a quote and when you send KAS.",
    "- Delivery usually takes about three minutes. Send KAS before the timer ends.",
    "",
    "## Fees",
    "",
    "- The quoted amount includes our swap partner's conversion and network costs.",
    "- The Swap spread is shown as an included cost, as described on " + env.site + "/legal/fees. KasGate keeps no part of it.",
    "- KasGate adds no fee to this payment.",
    "- Your wallet pays the Kaspa network fee separately, at cost.",
    "",
    "## Refunds",
    "",
    "- If the swap cannot be completed, our swap partner may return your KAS. A refund fee may apply.",
    "- Refunds go only to the KAS refund address you entered. Use a wallet you control, not an exchange deposit address.",
    "- A refund counts as complete only after the KAS refund transaction is verified. The amount returned is shown on the page.",
    "- Send exactly the quoted amount. Do not send another payment if yours is taking longer than usual.",
    "- Check the store address carefully. Once the store receives the payment, it cannot be reversed.",
    "",
    "## Sharing the store website",
    "",
    "You can tick a box to share the store's website with KasGate so we can invite the store to join. The box is unticked by default. Only the public domain is shared, and only after the store receives the payment.",
    "",
  ].join("\n");
}

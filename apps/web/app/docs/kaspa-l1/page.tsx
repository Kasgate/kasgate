import type { Metadata } from "next";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { GATEWAY_PUBLIC_URL, IS_TESTNET } from "@/lib/config";
import { MAINNET_GATEWAY_URL, TESTNET_GATEWAY_URL, TESTNET_SITE_URL, pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({
  title: "Kaspa L1 Webhooks and APIs",
  description: IS_TESTNET
    ? "Real time Kaspa L1 UTXO webhooks and pay per call Kaspa L1 APIs on Kaspa Testnet 10."
    : "Real time Kaspa L1 UTXO webhooks and pay per call Kaspa L1 APIs on Kaspa Mainnet.",
  path: "/docs/kaspa-l1",
});

const GATEWAY = GATEWAY_PUBLIC_URL.startsWith("http://localhost")
  ? IS_TESTNET
    ? TESTNET_GATEWAY_URL
    : MAINNET_GATEWAY_URL
  : GATEWAY_PUBLIC_URL;

const EXAMPLE_ADDRESS = IS_TESTNET
  ? "kaspatest:qzxwgn9qu5mxn379rkp54zs729hrsr5v6045eu8hpze0x8r8caq57w49l62en"
  : "kaspa:pzef8e0msgwqg9ez225j3mrk33zwvmqs2gndugwhqwmk9p465je8ggjzpj9u5";

const EXAMPLE_TX_ID = IS_TESTNET
  ? "<64_hex_tx_id>"
  : "1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8";

const SUBSCRIPTION_ENDPOINTS = [
  {
    method: "GET",
    path: "/api/l1-webhooks/subscriptions",
    summary: "List active and paused subscriptions plus account limits and fee parameters.",
  },
  {
    method: "POST",
    path: "/api/l1-webhooks/subscriptions",
    summary: "Create a subscription for a watched Kaspa address. Accepts X-KasGate-Prepaid or PAYMENT-SIGNATURE; returns 402 with PAYMENT-REQUIRED if unpaid, or 201 with a one time whsec_ signing secret.",
  },
  {
    method: "PATCH",
    path: "/api/l1-webhooks/subscriptions/{sub_id}",
    summary: "Update status (active or paused), target_url, events, or min_confirmations.",
  },
  {
    method: "DELETE",
    path: "/api/l1-webhooks/subscriptions/{sub_id}",
    summary: "Delete a subscription and stop future deliveries (returns HTTP 204).",
  },
  {
    method: "GET",
    path: "/api/l1-webhooks/subscriptions/{sub_id}/deliveries?limit=25",
    summary: "Inspect recent delivery attempts, HTTP status codes, and errors (limit 1 to 100).",
  },
  {
    method: "POST",
    path: "/api/l1-webhooks/subscriptions/{sub_id}/test",
    summary: "Dispatch a signed test event to the target URL and return the delivery record.",
  },
] as const;

const EVENT_PAYLOAD_EXAMPLE = `{
  "event_id": "evt_01J9K4X2P8Q7R6S5T4U3V2W1",
  "event_type": "utxo.incoming",
  "network": "${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}",
  "subscription_id": "3f9a1c82-7b4d-4e91-a210-6c5d8e9f0a1b",
  "address": "${EXAMPLE_ADDRESS}",
  "tx_id": "${EXAMPLE_TX_ID}",
  "outpoint_index": 0,
  "amount_sompi": "150000000",
  "confirmations": 1,
  "occurred_at": "2026-12-24T12:00:00Z"
}`;

const VERIFY_TS = `import { createHmac, timingSafeEqual } from "node:crypto";

const REPLAY_WINDOW_SECONDS = 300; // five minute replay window

export function verifyKasGateSignature(
  rawBody: string,
  signatureHeader: string | null,
  signingSecret: string,
  nowSeconds = Math.floor(Date.now() / 1000),
): boolean {
  if (!signatureHeader) return false;
  const parts = Object.fromEntries(
    signatureHeader.split(",").map((pair) => {
      const [k, ...rest] = pair.trim().split("=");
      return [k, rest.join("=")];
    }),
  );
  const timestamp = Number(parts.t);
  const digestHex = parts.v1;
  if (!Number.isFinite(timestamp) || !digestHex) return false;
  if (Math.abs(nowSeconds - timestamp) > REPLAY_WINDOW_SECONDS) return false;

  const expected = createHmac("sha256", signingSecret)
    .update(\`\${timestamp}.\${rawBody}\`)
    .digest("hex");

  const a = Buffer.from(digestHex, "hex");
  const b = Buffer.from(expected, "hex");
  return a.length === b.length && timingSafeEqual(a, b);
}`;

const VERIFY_PY = `import hashlib
import hmac
import time

REPLAY_WINDOW_SECONDS = 300  # five minute replay window

def verify_kasgate_signature(raw_body: bytes, header: str | None, secret: str) -> bool:
    if not header:
        return False
    parts = dict(item.strip().split("=", 1) for item in header.split(",") if "=" in item)
    ts_raw = parts.get("t")
    sig_hex = parts.get("v1")
    if not ts_raw or not sig_hex or not ts_raw.isdigit():
        return False
    timestamp = int(ts_raw)
    if abs(int(time.time()) - timestamp) > REPLAY_WINDOW_SECONDS:
        return False

    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig_hex, expected)`;

const CREATE_CURL = `curl -i -X POST "${GATEWAY}/api/l1-webhooks/subscriptions" \\
  -H "Authorization: Bearer kgs_your_session_token" \\
  -H "Content-Type: application/json" \\
  -H "X-KasGate-Prepaid: your_prepaid_token" \\
  -d '{
    "address": "${EXAMPLE_ADDRESS}",
    "target_url": "https://api.example.com/webhooks/kaspa",
    "events": ["utxo.incoming", "utxo.outgoing", "utxo.confirmed"],
    "min_confirmations": 1,
    "billing_mode": "prepaid"
  }'`;

export default function KaspaL1DocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <p className="text-xs text-zinc-500">
        <Link href="/docs" className="hover:text-zinc-300">
          Docs
        </Link>{" "}
        / Kaspa L1 Webhooks and APIs
      </p>

      <div className="mt-3 flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">
          Kaspa L1 Webhooks and Pay Per Call APIs
        </h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">
            Testnet 10
          </span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">
            Mainnet
          </span>
        )}
      </div>

      <p className="mt-4 text-zinc-400">
        Subscribe to real time Kaspa Layer 1 UTXO events over signed HTTPS webhooks, or query Kaspa UTXOs and decoded transactions on demand with pay per call HTTP 402 endpoints. Manage subscriptions directly in your{" "}
        <Link href="/dashboard?tab=l1-webhooks" className="text-kas-400 hover:underline">
          dashboard L1 webhooks panel
        </Link>
        .
      </p>

      <section id="l1-webhooks" className="mt-10 space-y-4">
        <h2 className="text-xl font-semibold text-zinc-100">
          Real time Kaspa L1 webhooks
        </h2>
        <p className="text-sm text-zinc-400">
          Authenticate with your merchant session Bearer token or manage subscriptions from the dashboard. Every subscription monitors one Kaspa address and posts signed JSON events to your HTTPS endpoint.
        </p>

        <div className="space-y-2.5">
          {SUBSCRIPTION_ENDPOINTS.map((ep) => (
            <div key={ep.method + ep.path} className="card p-3.5">
              <div className="flex flex-wrap items-center gap-2">
                <span className="badge border-kas-800 bg-kas-950/60 font-mono text-[11px] text-kas-300">
                  {ep.method}
                </span>
                <code className="break-all font-mono text-xs text-zinc-100">{ep.path}</code>
              </div>
              <p className="mt-1.5 text-xs text-zinc-400">{ep.summary}</p>
            </div>
          ))}
        </div>

        <div className="space-y-2 pt-2">
          <h3 className="text-base font-medium text-zinc-100">Create subscription example</h3>
          <p className="text-xs text-zinc-400">
            Send either <code className="font-mono text-zinc-200">X-KasGate-Prepaid</code> for prepaid credit billing or retry with <code className="font-mono text-zinc-200">PAYMENT-SIGNATURE</code> after receiving HTTP 402 with a <code className="font-mono text-zinc-200">PAYMENT-REQUIRED</code> challenge header. On HTTP 201, store the returned <code className="font-mono text-zinc-200">signing_secret</code> (<code className="font-mono text-kas-300">whsec_...</code>) immediately because it is shown once.
          </p>
          <CodeBlock code={CREATE_CURL} title="curl" />
        </div>
      </section>

      <section id="event-schemas" className="mt-10 space-y-4">
        <h2 className="text-xl font-semibold text-zinc-100">Event schemas</h2>
        <p className="text-sm text-zinc-400">
          Choose any combination of the three Layer 1 UTXO events when creating or updating a subscription:
        </p>
        <ul className="grid gap-2.5 sm:grid-cols-3">
          <li className="card p-3.5">
            <code className="font-mono text-xs text-kas-300">utxo.incoming</code>
            <p className="mt-1 text-xs text-zinc-400">
              Fired when a new unspent output appears on the watched address.
            </p>
          </li>
          <li className="card p-3.5">
            <code className="font-mono text-xs text-kas-300">utxo.outgoing</code>
            <p className="mt-1 text-xs text-zinc-400">
              Fired when a previously tracked output on the watched address is spent.
            </p>
          </li>
          <li className="card p-3.5">
            <code className="font-mono text-xs text-kas-300">utxo.confirmed</code>
            <p className="mt-1 text-xs text-zinc-400">
              Fired once an incoming output reaches your configured <code className="font-mono text-zinc-200">min_confirmations</code> threshold (1 to 1000).
            </p>
          </li>
        </ul>
        <CodeBlock code={EVENT_PAYLOAD_EXAMPLE} title="json" />
      </section>

      <section id="signature-verification" className="mt-10 space-y-4">
        <h2 className="text-xl font-semibold text-zinc-100">
          HMAC SHA256 signature verification
        </h2>
        <p className="text-sm text-zinc-400">
          Every webhook request includes an <code className="font-mono text-zinc-200">X-KasGate-Signature</code> header formatted as <code className="font-mono text-zinc-200">t=&lt;unix_seconds&gt;,v1=&lt;hex_hmac&gt;</code>. Compute the HMAC SHA256 digest of <code className="font-mono text-zinc-200">&lt;timestamp&gt;.&lt;raw_request_body&gt;</code> using your <code className="font-mono text-zinc-200">whsec_...</code> secret, compare in constant time, and reject timestamps outside a five minute replay window.
        </p>
        <CodeBlock code={VERIFY_TS} title="typescript" />
        <CodeBlock code={VERIFY_PY} title="python" />
      </section>

      <section id="limits-and-billing" className="mt-10 space-y-4">
        <h2 className="text-xl font-semibold text-zinc-100">
          SSRF protection, rate limits, and KAS billing
        </h2>
        <div className="card space-y-3 p-4 text-sm text-zinc-400">
          <p>
            <span className="font-medium text-zinc-100">Target URL safety:</span> Only public <code className="font-mono text-zinc-200">https://</code> URLs are accepted. Private IP ranges, loopback addresses, link local metadata hosts, and redirects to internal networks are blocked at validation and delivery time.
          </p>
          <p>
            <span className="font-medium text-zinc-100">Quotas and backoff:</span> Each subscription includes a delivery quota and billing window returned in <code className="font-mono text-zinc-200">limits</code>. Failed deliveries retry with exponential backoff, and repeated consecutive failures are surfaced on your subscription card.
          </p>
          <p>
            <span className="font-medium text-zinc-100">KAS billing:</span> Pay for subscription creation with a prepaid credit token (<code className="font-mono text-zinc-200">billing_mode: &quot;prepaid&quot;</code> and <code className="font-mono text-zinc-200">X-KasGate-Prepaid</code>) or settle on demand via HTTP 402 (<code className="font-mono text-zinc-200">billing_mode: &quot;402&quot;</code> and <code className="font-mono text-zinc-200">PAYMENT-SIGNATURE</code>).
          </p>
        </div>
      </section>

      <section id="pay-per-call-apis" className="mt-10 space-y-5">
        <div className="space-y-2">
          <h2 className="text-xl font-semibold text-zinc-100">
            Pay per call Kaspa L1 APIs
          </h2>
          <p className="text-sm text-zinc-400">
            Listed under the <code className="font-mono text-zinc-200">kaspa</code> directory category. Each endpoint costs <code className="font-mono text-kas-300">60000000</code> sompi (<code className="font-mono text-kas-300">0.6 KAS</code>) per call and includes <code className="font-mono text-zinc-200">1</code> free trial call (<code className="font-mono text-zinc-200">free_trial_calls=1</code>). A request without payment returns HTTP 402 with the payment terms.
          </p>
        </div>

        <div className="card space-y-3 p-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-base font-medium text-zinc-100">Kaspa Address UTXOs</h3>
            <span className="badge border-kas-800 bg-kas-950/60 font-mono text-[11px] text-kas-300">
              Mainnet and Testnet 10
            </span>
          </div>
          <p className="text-sm text-zinc-400">
            Returns live unspent transaction outputs for a Kaspa address from a pruned node, with outpoint, sompi value, script public key, and block DAA score.
          </p>
          <CodeBlock
            code={`curl -i "${GATEWAY}/p/kaspa-utxos?address=${EXAMPLE_ADDRESS}&limit=100"`}
            title="curl"
          />
        </div>

        <div className="card space-y-3 p-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-base font-medium text-zinc-100">Kaspa Transaction Decoder</h3>
            <span className="badge border-kas-800 bg-kas-950/60 font-mono text-[11px] text-kas-300">
              Mainnet and Testnet 10
            </span>
          </div>
          <p className="text-sm text-zinc-400">
            Decodes a Kaspa transaction by 64 character hex <code className="font-mono text-zinc-200">tx_id</code>, returning normalized inputs, outputs, payload bytes, and confirmation metadata.
          </p>
          <CodeBlock
            code={`curl -i "${GATEWAY}/p/kaspa-tx-decode?tx_id=${EXAMPLE_TX_ID}"`}
            title="curl"
          />
            {IS_TESTNET ? (
              <p className="text-sm text-zinc-400">
                Replace <code className="font-mono text-zinc-200">&lt;64_hex_tx_id&gt;</code> with the <code className="font-mono text-zinc-200">tx_id</code> returned by the free trial for{" "}
                <code className="font-mono text-zinc-200">kaspa-tx-decode</code> in the{" "}
                <Link href="/directory" className="text-kas-400 hover:underline">directory</Link>. That trial chooses its own default transaction.
              </p>
            ) : null}
        </div>

        {IS_TESTNET ? (
          <div className="card space-y-3 border-amber-800/60 p-5" data-testid="kcc20-decode-card">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-base font-medium text-zinc-100">KCC20 Transaction Decoder</h3>
              <span className="badge border-amber-800 bg-amber-950/60 font-mono text-[11px] text-amber-300">
                Testnet 10 only
              </span>
            </div>
            <p className="text-sm text-zinc-400">
              Decodes KCC20 token operations from a Testnet 10 transaction by <code className="font-mono text-zinc-200">tx_id</code>. Available exclusively on Testnet 10 and not active on Mainnet.
            </p>
            <CodeBlock
              code={`curl -i "${TESTNET_GATEWAY_URL}/p/kcc20-decode?tx_id=${EXAMPLE_TX_ID}"`}
              title="curl"
            />
            {IS_TESTNET ? (
              <p className="text-sm text-zinc-400">
                Replace <code className="font-mono text-zinc-200">&lt;64_hex_tx_id&gt;</code> with the <code className="font-mono text-zinc-200">tx_id</code> returned by the free trial for{" "}
                <code className="font-mono text-zinc-200">kaspa-tx-decode</code> in the{" "}
                <Link href="/directory" className="text-kas-400 hover:underline">directory</Link>. That trial chooses its own default transaction.
              </p>
            ) : null}
          </div>
        ) : (
          <div className="rounded-xl border border-zinc-800 bg-zinc-950/60 p-4 text-xs text-zinc-400">
            Looking for KCC20 transaction decoding? That endpoint is available exclusively on the{" "}
            <a
              href={`${TESTNET_SITE_URL}/docs/kaspa-l1`}
              target="_blank"
              rel="noopener noreferrer"
              className="text-kas-400 hover:underline"
            >
              Testnet 10 sandbox
            </a>{" "}
            and is not live on Mainnet.
          </div>
        )}
      </section>

      <div className="mt-10 flex flex-wrap items-center justify-between gap-3 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs" className="text-kas-400 hover:underline">
          Back to docs
        </Link>
        <div className="flex flex-wrap gap-4">
          <Link href="/docs/directory" className="text-kas-400 hover:underline">
            Directory utility pack
          </Link>
          <Link href="/dashboard?tab=l1-webhooks" className="text-kas-400 hover:underline">
            Open L1 webhooks dashboard
          </Link>
        </div>
      </div>
    </div>
  );
}

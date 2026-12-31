import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import { networkSample } from "@/lib/network-copy";
import Link from "next/link";
import type { ReactNode } from "react";
import { ExternalLink } from "lucide-react";
import { AnyLanguageTabs } from "@/components/any-language-tabs";
import { CodeBlock } from "@/components/code-block";
import { ANY_LANGUAGE_DEMO_URL, ANY_LANGUAGE_EXAMPLES_URL, ANY_LANGUAGE_GATEWAY } from "@/lib/any-language-snippets";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: IS_TESTNET ? "Works in any language via HTTP 402 (Testnet)" : "Works in any language via HTTP 402 (Mainnet)",
  description: IS_TESTNET
    ? "Call KasGate paid endpoints from any language with plain HTTP 402: PAYMENT-REQUIRED, X-KasGate-Prepaid, X-KasGate-Channel-Voucher, receipts and OpenAPI 3.1. Kaspa testnet-10."
    : "Call KasGate paid endpoints from any language with plain HTTP 402: PAYMENT-REQUIRED, X-KasGate-Prepaid, X-KasGate-Channel-Voucher, receipts and OpenAPI 3.1. Kaspa mainnet.", path: "/docs/any-language" });

const SITE_URL = IS_TESTNET ? "https://testnet.kasgate.app" : "https://kasgate.app";
const ANY_LANGUAGE_GATEWAY_HOST = ANY_LANGUAGE_GATEWAY.replace(/^https?:\/\//, "");
const GATEWAY_OPENAPI_JSON = `${ANY_LANGUAGE_GATEWAY}/v1/openapi.json`;

const FLOW = `GET /p/kas-price HTTP/1.1
Host: ${ANY_LANGUAGE_GATEWAY_HOST}

HTTP/1.1 402 Payment Required
PAYMENT-REQUIRED: eyJ4NDAyVmVyc2lvbiI6Miwic2NoZW1lIjoia2FzcGEtZXhhY3QtdjEi...
Content-Type: application/json

{"error":"payment_required","message":"payment is required to access this resource","accepts":[...]}

# Retry the same request with exactly one payment header:
GET /p/kas-price HTTP/1.1
Host: ${ANY_LANGUAGE_GATEWAY_HOST}
X-KasGate-Prepaid: eyJub25jZSI6Ii4uLiIsInNpZ25hdHVyZSI6Ii4uLiJ9

HTTP/1.1 200 OK
X-KasGate-Prepaid-Receipt: eyJkZWJpdElkIjoiLi4uIiwicmVjZWlwdCI6ey4uLn19
X-KasGate-Response-Hash: <sha-256 of the body>

{ ...the paid response... }`;

const TERMS = `{
  "error": "payment_required",
  "message": "payment is required to access this resource",
  "accepts": [
    {
      "scheme": "kaspa-exact-v1", "x402Version": 2, "network": "${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}", "asset": "KAS",
      "amount": "60000000", "payTo": "${IS_TESTNET ? "kaspatest:" : "kaspa:"}...",
      "platformFee": { "feeTo": "${IS_TESTNET ? "kaspatest:" : "kaspa:"}...", "feeAmount": "20000000" },
      "nonce": "<32 lowercase hex>", "expiresAt": "2026-12-11T12:00:00Z"
    },
    {
      "scheme": "kaspa-utxo", "network": "${IS_TESTNET ? "testnet-10" : "mainnet"}", "amount_sompi": "40000000", "pay_to": "${IS_TESTNET ? "kaspatest:" : "kaspa:"}...",
      "payment_id": "p_<16 hex>", "expires": 1796993736, "description": "KAS price feed",
      "facilitator_fee": { "sompi": "20000000", "to": "${IS_TESTNET ? "kaspatest:" : "kaspa:"}...", "by": "kasgate" }
    },
    {
      "scheme": "exact", "network": "${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}", "asset": "KAS", "amount": "60000000", "payTo": "${IS_TESTNET ? "kaspatest:" : "kaspa:"}...",
      "maxTimeoutSeconds": 120, "extra": { "binding": "kaspa-exact-v2", "paymentFlow": "upfront", ... }
    }
  ],
  "k402": { ... },
  "trial": {
    "scheme": "kasgate-trial-v1", "freeTrialCalls": 1,
    "challengeUrl": "${ANY_LANGUAGE_GATEWAY}/v1/trials/challenge",
    "statusUrl": "${ANY_LANGUAGE_GATEWAY}/v1/trials/status?slug=kas-price"
  }
}`;

const RECEIPT_LOOKUP = `# Look up the stored signed receipt by L1 txid, prepaid:<debitId> or channel:<id>:<seq>
curl -s ${ANY_LANGUAGE_GATEWAY}/v1/receipts/<txid>

# The public keys that sign receipts are published with the catalog
curl -s "${ANY_LANGUAGE_GATEWAY}/v1/catalog?limit=1" | jq '{receipt_signing_pubkey, receipt_signing_pubkeys}'`;

const CODEGEN = `# Download the spec (same document, proxied by this site and cached for 5 minutes)
curl -sO ${SITE_URL}/openapi.yaml
curl -sO ${SITE_URL}/openapi.json

# TypeScript types: openapi-typescript
npx openapi-typescript ${SITE_URL}/openapi.yaml -o kasgate.d.ts

# Go client and types: oapi-codegen
go run github.com/oapi-codegen/oapi-codegen/v2/cmd/oapi-codegen@latest \\
  -generate types,client -package kasgate openapi.yaml > kasgate.gen.go

# Any other language (python, java, csharp, php, ruby, rust, ...): openapi-generator
docker run --rm -v "$PWD:/local" openapitools/openapi-generator-cli generate \\
  -i ${GATEWAY_OPENAPI_JSON} -g python -o /local/kasgate-python`;

function Code({ children }: { children: ReactNode }) {
  return <code className="break-words font-mono text-zinc-300">{children}</code>;
}

function Ext({ href, children }: { href: string; children: ReactNode }) {
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 break-all text-kas-400 hover:underline">
      {children}
      <ExternalLink className="h-3 w-3 shrink-0" aria-hidden />
    </a>
  );
}

const HEADERS: { name: string; where: string; body: string }[] = [
  { name: "PAYMENT-REQUIRED", where: "402 response", body: "Base64(JSON) x402 v2 terms: an accepts list (the exact and kaspa-exact-v1 entries) with the kaspa-exact-v1 keys (amount in sompi, payTo, platformFee, nonce, expiresAt) also at the top level. The JSON body lists every scheme." },
  { name: "X-KasGate-Prepaid", where: "paid retry", body: "Base64(JSON{nonce, signature}): a debit of prepaid credit, signed by the depositing key." },
  { name: "X-KasGate-Channel-Voucher", where: "paid retry", body: "The buyer-signed cumulative voucher of an open payment channel." },
  { name: "PAYMENT-SIGNATURE", where: "paid retry", body: "Base64(JSON{txId, rawTx, payerAddress, nonce, payerProof}): one signed Kaspa L1 transaction." },
  { name: "PAYMENT-RESPONSE", where: "200 after L1", body: "Base64(JSON{txId, settled, network, ...}); the signed receipt is at extensions.kasgate.receipt." },
  { name: "X-KasGate-Prepaid-Receipt", where: "200 after prepaid", body: "Base64(JSON) debit receipt; the signed receipt is its receipt field." },
  { name: "X-KasGate-Response-Hash", where: "200 response", body: "Lowercase hex SHA-256 of the exact response body bytes, which the signed receipt commits to. Sent on buffered proxied 2xx responses only." },
  { name: "X-KasGate-Trial-Offer", where: "402 response", body: "Only when the endpoint offers free trial calls: Base64(JSON{scheme, freeTrialCalls, challengeUrl, statusUrl}). The same offer is the trial field of the JSON body." },
  { name: "X-KasGate-Receipt", where: "200 after channel", body: "Base64(JSON) signed kasgate-receipt-v1 (a trailer on streamed responses)." },
];

export default function AnyLanguageDocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Works in any language via HTTP 402</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        KasGate paid endpoints speak plain HTTP. Any language with an HTTP client can call one: read the <Code>402</Code> challenge, retry with one payment header, and
        get the response plus a signed receipt. The HTTP calls need no SDK, but the payment header has to be signed: minting <Code>X-KasGate-Prepaid</Code> takes{" "}
        <Code>POST /v1/prepaid/challenge</Code> plus a Kaspa Schnorr signature, which the Python and JavaScript SDK helpers do for you (or use your own Schnorr signer, see{" "}
        <a href="#three-ways-to-pay" className="text-kas-400 hover:underline">
          three ways to pay
        </a>
        ). {IS_TESTNET ? "Everything runs on Kaspa testnet-10 with free test KAS that has no value." : "Everything runs on Kaspa mainnet with real KAS."}
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">The standard 402 flow</h2>
      <ol className="mt-3 list-decimal space-y-3 pl-5 text-sm text-zinc-400">
        <li>
          <Code>GET /p/{"{slug}"}</Code> (any method, plus any path after the slug) with no payment. The gateway answers <Code>402 Payment Required</Code> with a{" "}
          <Code>PAYMENT-REQUIRED</Code> header: Base64 of the JSON terms below. <Code>amount</Code> is the total in sompi across both outputs. The JSON body (below) lists every accepted way to pay in <Code>accepts</Code>, including the <Code>kaspa-utxo</Code> offer, so a client can skip schemes it does not know. When the endpoint offers free trial calls, the 402 also carries <Code>X-KasGate-Trial-Offer</Code> and a <Code>trial</Code> field.
        </li>
        <li>
          Pay, then retry the same request with exactly one payment header: <Code>X-KasGate-Prepaid</Code> for prepaid credit, <Code>X-KasGate-Channel-Voucher</Code> for a
          payment channel, or <Code>PAYMENT-SIGNATURE</Code> for a single L1 transaction. Sending two payment headers is refused.
        </li>
        <li>
          The gateway verifies the payment, forwards the call and returns the seller&apos;s response with <Code>200</Code> and a receipt header. The same terms are
          available as plain JSON, without paying, at <Code>GET /v1/quote/{"{slug}"}</Code>.
        </li>
      </ol>
      <div className="mt-4 space-y-3">
        <CodeBlock title="http" code={networkSample(FLOW)} />
        <CodeBlock title="402 JSON body (decoded terms)" code={networkSample(TERMS)} />
      </div>

      <h3 className="mt-8 text-base font-medium text-zinc-100">Payment and receipt headers</h3>
      <ul className="mt-3 space-y-2 text-sm text-zinc-400">
        {HEADERS.map((h) => (
          <li key={h.name} className="rounded-lg border border-zinc-800 bg-zinc-900/40 p-3">
            <span className="flex flex-wrap items-baseline gap-x-2">
              <code className="break-all font-mono text-kas-300">{h.name}</code>
              <span className="text-xs text-zinc-500">{h.where}</span>
            </span>
            <span className="mt-1 block">{h.body}</span>
          </li>
        ))}
      </ul>
      <p className="mt-3 text-sm text-zinc-400">All of these values are Base64 (standard alphabet, padded) of JSON. Header names are case-insensitive.</p>

      <h3 id="three-ways-to-pay" className="mt-8 scroll-mt-20 text-base font-medium text-zinc-100">Three ways to pay</h3>
      <ul className="mt-3 list-disc space-y-3 pl-5 text-sm text-zinc-400">
        <li>
          <span className="text-zinc-200">L1 transaction (PAYMENT-SIGNATURE).</span> Build one Kaspa transaction: output 0 pays <Code>payTo</Code> the amount minus the fee,
          output 1 pays <Code>platformFee.feeTo</Code>, and any further outputs are change. Its payload is <Code>kasgate:v1:&lt;nonce&gt;</Code>, and{" "}
          <Code>payerProof</Code> is a Schnorr signature by the payer key over <Code>kasgate:v1:&lt;nonce&gt;:&lt;txId&gt;</Code>. The minimum price is 0.6 KAS. A standard x402 v2 PaymentPayload for the <Code>exact</Code> entry in <Code>accepts</Code> is accepted in the same header.
        </li>
        <li>
          <span className="text-zinc-200">Prepaid credit (X-KasGate-Prepaid).</span> Deposit once with <Code>POST /v1/prepaid/deposits</Code>, then for each call request a
          challenge from <Code>POST /v1/prepaid/challenge</Code>, sign the returned message with the depositing key (a Kaspa Schnorr signature, from an SDK helper or your own signer) and send <Code>Base64(JSON{"{nonce, signature}"})</Code>.
          Prepaid-only endpoints answer 402 with their offer in <Code>accepts</Code> and no <Code>PAYMENT-REQUIRED</Code> header. See{" "}
          <Link href="/quickstart#buyers" className="text-kas-400 hover:underline">
            the SDK helpers
          </Link>
          .
        </li>
        <li>
          <span className="text-zinc-200">Payment channel (X-KasGate-Channel-Voucher).</span> Open a channel with one deposit, then pay each call with a signed voucher for the
          new cumulative total. See{" "}
          <Link href="/docs/channels" className="text-kas-400 hover:underline">
            payment channels
          </Link>
          .
        </li>
      </ul>

      <h2 id="fees" className="mt-10 scroll-mt-20 text-xl font-medium text-zinc-100">Fees</h2>
      <p className="mt-3 text-sm text-zinc-400" data-docs-any-language-fees="">
        A paid call carries a platform fee of <span className="text-zinc-200">max(ceil(1% of the price), 0.2 KAS)</span>, rounded up to a whole sompi. The 0.2 KAS minimum
        exists because it is the practical minimum size of a separate fee output on L1. For <code className="font-mono text-zinc-300">kaspa-exact-v1</code>,{" "}
        <code className="font-mono text-zinc-300">amount</code> includes the fee, and one transaction pays output 0 to the owner&apos;s{" "}
        <code className="font-mono text-zinc-300">payTo</code> and output 1 to the treasury. For k402 <code className="font-mono text-zinc-300">kaspa-utxo</code>, the price is{" "}
        <code className="font-mono text-zinc-300">amount_sompi</code> plus <code className="font-mono text-zinc-300">facilitator_fee</code>, and k402 adds an identifying amount
        under 0.01 KAS to the owner. <code className="font-mono text-zinc-300">facilitator_fee</code> is only the k402 field name; KasGate uses no third party facilitator.
        The <code className="font-mono text-zinc-300">exact</code> scheme carries no platform fee. A 0.6 KAS call sends 0.4 KAS to the owner and 0.2 KAS as the fee. Kaspa
        network fees are passed on at cost. These are the Mainnet rules, and Testnet matches them when requests send{" "}
        <code className="font-mono text-zinc-300">X-KasGate-Fee-Version: 2</code>. Full details are in the{" "}
        <Link href="/legal/fees#gatekeeper" className="text-kas-400 hover:underline">
          Fee Disclosure
        </Link>
        .
      </p>
      <p className="mt-3 text-sm text-zinc-400"><code className="font-mono text-zinc-300">batch-settlement</code> and the <code className="font-mono text-zinc-300">additive</code> and <code className="font-mono text-zinc-300">hash-chain-additive</code> profiles are not supported. With <code className="font-mono text-zinc-300">@kaspa-x402/client</code>, Mainnet needs <code className="font-mono text-zinc-300">allowMainnet: true</code>.</p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Try it in your language</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Each example calls {IS_TESTNET ? "the live demo endpoint" : "the paid endpoint"} <Code>{ANY_LANGUAGE_DEMO_URL}</Code>: it reads the 402 terms, retries with a prepaid debit and prints the receipt.
        Complete, runnable projects for every language are in{" "}
        <Ext href={ANY_LANGUAGE_EXAMPLES_URL}>examples/any-language</Ext> in the KasGate repository.
      </p>
      <div className="mt-4">
        <AnyLanguageTabs showLinks={false} />
      </div>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Private 402 headers</h2>
      <p className="mt-3 text-sm text-zinc-400">
        With Private 402 the request and response bodies are encrypted between buyer and seller, and the gateway only relays ciphertext. Payment headers stay readable.
      </p>
      <ul className="mt-3 list-disc space-y-3 pl-5 text-sm text-zinc-400">
        <li>
          <Code>X-KasGate-Encrypted: 1</Code> marks an encrypted envelope body (<Code>application/kasgate-encrypted+json</Code>). The buyer sends it with the encrypted
          request, and an encrypted response carries it back. A client should refuse a non-402 response to an encrypted request that lacks it.
        </li>
        <li>
          <Code>X-KasGate-Request-Target</Code> is added by the gateway to the forwarded request so the seller can bind the decrypted body to the exact path and query
          the buyer called.
        </li>
        <li>
          <Code>X-KasGate-Private-Index</Code> is a decimal index the gateway forwards to the seller for the per-session receive address derived from the seller&apos;s
          watch-only key.
        </li>
        <li>The gateway strips any copy of these three headers a client sends and sets its own where defined.</li>
      </ul>
      <p className="mt-3 text-sm text-zinc-400">
        Setup, keys and what stays visible:{" "}
        <Link href="/docs/private-402" className="text-kas-400 hover:underline">
          Private 402
        </Link>
        .
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Receipts and ZK receipts</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Every paid call returns a gateway-signed <Code>kasgate-receipt-v1</Code> that commits to the payment and to a hash of the delivered response. Read it from the
        receipt header above, or fetch the stored copy (kept for 8 days) with <Code>GET /v1/receipts/{"{txid}"}</Code>. Unknown or malformed ids return{" "}
        <Code>404 receipt_not_found</Code>. Check its <Code>gateway_signature</Code> against the published receipt signing key.
      </p>
      <div className="mt-4">
        <CodeBlock title="shell" code={networkSample(RECEIPT_LOOKUP)} />
      </div>
      <p className="mt-3 text-sm text-zinc-400">
        To commit a batch of receipts to one Merkle root with a zero-knowledge proof (verified in a local dry run, not broadcast), see the{" "}
        <Link href="/docs/zk-receipts" className="text-kas-400 hover:underline">
          ZK receipts trial
        </Link>
        .
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">OpenAPI 3.1 and code generation</h2>
      <p className="mt-3 text-sm text-zinc-400">The gateway API is described by an OpenAPI 3.1 document. Download it from this site or straight from the gateway:</p>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          <a href="/openapi.yaml" className="text-kas-400 hover:underline">
            /openapi.yaml
          </a>{" "}
          (YAML)
        </li>
        <li>
          <a href="/openapi.json" className="text-kas-400 hover:underline">
            /openapi.json
          </a>{" "}
          (JSON)
        </li>
        <li>
          <Ext href={GATEWAY_OPENAPI_JSON}>{GATEWAY_OPENAPI_JSON}</Ext>
        </li>
      </ul>
      <div className="mt-4">
        <CodeBlock title="shell · codegen" code={networkSample(CODEGEN)} />
      </div>
      <p className="mt-3 text-sm text-zinc-400">
        Generated clients cover the JSON API (quotes, catalog, receipts, prepaid and channels). The paid call itself is the 402 flow above, which works with any HTTP
        client.
      </p>

      <p className="mt-10 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs" className="text-kas-400 hover:underline">
          All docs
        </Link>
        {" · "}
        <Link href="/quickstart" className="text-kas-400 hover:underline">
          Quickstart
        </Link>
      </p>
    </div>
  );
}

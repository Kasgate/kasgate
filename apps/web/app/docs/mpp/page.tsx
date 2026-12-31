import type { Metadata } from "next";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { IS_TESTNET } from "@/lib/config";
import { networkSample } from "@/lib/network-copy";
import { MAINNET_GATEWAY_URL, TESTNET_GATEWAY_URL, pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({
  title: IS_TESTNET ? "Machine Payments Protocol (Testnet)" : "Machine Payments Protocol",
  socialTitle: "Machine Payments Protocol on GateKeeper",
  description: IS_TESTNET
    ? "Developer guide for the Machine Payments Protocol method kaspa on GateKeeper over Kaspa testnet 10: the Payment challenge, the Payment credential, and the Payment receipt."
    : "Developer guide for the Machine Payments Protocol method kaspa on GateKeeper over Kaspa mainnet: the Payment challenge, the Payment credential, and the Payment receipt.",
  path: "/docs/mpp",
});

const SPEC_URL = "https://github.com/Kasgate/kasgate/blob/main/docs/specs/mpp-method-kaspa-01.md";

const WIRE_ROWS: { part: string; header: string; direction: string; detail: string }[] = [
  {
    part: "Challenge",
    header: "WWW-Authenticate: Payment",
    direction: "Server to client, HTTP 402",
    detail:
      'Parameters: id, realm, method="kaspa", intent="charge", expires (RFC 3339), request (base64url JSON). A second challenge with intent="session" is sent when prepaid sessions apply.',
  },
  {
    part: "Credential",
    header: "Authorization: Payment",
    direction: "Client to server, retry",
    detail:
      'base64url (no padding) JSON with challenge (id, realm, method, intent, request, expires) and payload: type "txid", type "rawTx", or type "prepaid".',
  },
  {
    part: "Receipt",
    header: "Payment-Receipt",
    direction: "Server to client, HTTP 200",
    detail:
      "base64url (no padding) JSON with status, method, intent, challengeId, reference, timestamp, network, the BIP 340 signed receipt, and keysUrl.",
  },
];

const PAYLOAD_ROWS: { type: string; intent: string; fields: string; use: string }[] = [
  { type: '"txid"', intent: '"charge"', fields: "txid (64 hex characters)", use: "You already broadcast the L1 payment and share its transaction ID." },
  { type: '"rawTx"', intent: '"charge"', fields: "rawTx, payerAddress, payerSignature", use: "You hand over a signed raw transaction and let the gateway broadcast it." },
  { type: '"prepaid"', intent: '"session"', fields: "nonce, signature", use: "You spend from a prepaid session balance, one signed call at a time." },
];

export default function MppDocsPage() {
  const gatewayUrl = IS_TESTNET ? TESTNET_GATEWAY_URL : MAINNET_GATEWAY_URL;
  const gatewayHost = gatewayUrl.replace(/^https:\/\//, "");
  const resourcePath = IS_TESTNET ? "/p/kaspa-network" : "/p/gatekeeper/l1/network";
  const resource = gatewayUrl + resourcePath;
  const keysUrl = gatewayUrl + "/.well-known/kasgate-keys.json";
  const network = IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet";

  const step1Curl = `# Step 1: request the paid resource without a credential
curl -sS -i "${resource}"`;

  const step1Response = `HTTP/1.1 402 Payment Required
WWW-Authenticate: Payment id="<challenge_id>", realm="${gatewayHost}", method="kaspa", intent="charge", expires="<rfc3339>", request="<base64url JSON>"
WWW-Authenticate: Payment id="<session_challenge_id>", realm="${gatewayHost}", method="kaspa", intent="session", expires="<rfc3339>", request="<base64url JSON>"
PAYMENT-REQUIRED: <x402 challenge>

{"k402": "0.2", "accepts": [ ... payment offers, including the k402 offer ... ]}`;

  const decodedRequest = `# Decode the request parameter of the challenge you want to answer (base64url JSON)
echo '<base64url request>' | tr '_-' '/+' | base64 -d`;

  const txidCredential = `{
  "challenge": {
    "id": "<challenge_id>",
    "realm": "${gatewayHost}",
    "method": "kaspa",
    "intent": "charge",
    "request": "<base64url JSON from the challenge>",
    "expires": "<rfc3339>"
  },
  "payload": {
    "type": "txid",
    "txid": "<64-hex L1 payment txid>"
  }
}`;

  const rawTxCredential = `{
  "challenge": {
    "id": "<challenge_id>",
    "realm": "${gatewayHost}",
    "method": "kaspa",
    "intent": "charge",
    "request": "<base64url JSON from the challenge>",
    "expires": "<rfc3339>"
  },
  "payload": {
    "type": "rawTx",
    "rawTx": "<signed raw transaction>",
    "payerAddress": "<${IS_TESTNET ? "kaspatest" : "kaspa"}: payer address>",
    "payerSignature": "<payer signature>"
  }
}`;

  const prepaidCredential = `{
  "challenge": {
    "id": "<session_challenge_id>",
    "realm": "${gatewayHost}",
    "method": "kaspa",
    "intent": "session",
    "request": "<base64url JSON from the session challenge>",
    "expires": "<rfc3339>"
  },
  "payload": {
    "type": "prepaid",
    "nonce": "<debit nonce from POST /v1/prepaid/challenge>",
    "signature": "<128 hex character BIP 340 Schnorr signature>"
  }
}`;

  const encodeCredential = `# Encode the credential as base64url without padding
CREDENTIAL=$(printf '%s' "$(cat credential.json)" | base64 -w0 | tr '+/' '-_' | tr -d '=')`;

  const step2Curl = `# Step 2: retry the same request with the Payment credential
curl -sS -i "${resource}" \\
  -H "Authorization: Payment \${CREDENTIAL}"`;

  const step3Response = `HTTP/1.1 200 OK
Payment-Receipt: <base64url-nopad JSON>
Content-Type: application/json

{ ...paid response body... }`;

  const decodedReceipt = `{
  "status": "success",
  "method": "kaspa",
  "intent": "charge",
  "challengeId": "<challenge_id>",
  "reference": "<payment reference>",
  "timestamp": "<rfc3339>",
  "network": "${network}",
  "receipt": { "...": "BIP 340 signed kasgate receipt" },
  "keysUrl": "${keysUrl}"
}`;

  const verifyCurl = `# Decode the Payment-Receipt header
echo '<Payment-Receipt value>' | tr '_-' '/+' | base64 -d

# Fetch the public signing keys named by keysUrl
curl -sS "${keysUrl}"`;

  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Machine Payments Protocol</h1>
        <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">method=&quot;kaspa&quot;</span>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        GateKeeper speaks the Machine Payments Protocol (MPP) with <code className="font-mono text-zinc-300">method=&quot;kaspa&quot;</code>, so AI
        agents and other HTTP clients can pay for calls in KAS using the standard <code className="font-mono text-zinc-300">Payment</code>{" "}
        authentication scheme from <code className="font-mono text-zinc-300">draft-httpauth-payment-01</code>. The rail is fully additive: the same
        HTTP 402 response also carries the existing <code className="font-mono text-zinc-300">x402</code> and{" "}
        <code className="font-mono text-zinc-300">k402</code> challenges, so current clients keep working unchanged.
        {IS_TESTNET ? " Payments on this sandbox use free testnet KAS, not real money." : ""}
      </p>
      <p className="mt-3 text-sm text-zinc-400">
        Examples below call the live {IS_TESTNET ? "testnet 10 paid demo" : "mainnet GateKeeper"} endpoint{" "}
        <code className="break-all font-mono text-zinc-300">{resource}</code>. For the rest of the GateKeeper API, see the{" "}
        <Link href="/docs/gatekeeper" className="text-kas-400 hover:underline">
          GateKeeper developer guide
        </Link>
        .
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">How the flow works</h2>
      <ol className="mt-3 list-decimal space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          <span className="text-zinc-200">Request.</span> The client asks for the paid resource and receives HTTP 402 with one or two{" "}
          <code className="font-mono text-zinc-300">WWW-Authenticate: Payment</code> challenges.
        </li>
        <li>
          <span className="text-zinc-200">Pay and retry.</span> The client pays in KAS and retries the same request with an{" "}
          <code className="font-mono text-zinc-300">Authorization: Payment</code> credential that echoes the challenge.
        </li>
        <li>
          <span className="text-zinc-200">Receive and verify.</span> The gateway answers HTTP 200 with the paid body and a{" "}
          <code className="font-mono text-zinc-300">Payment-Receipt</code> header holding a BIP 340 signed receipt.
        </li>
      </ol>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Step 1: request and read the challenge</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Send the request with no payment header. The 402 response lists a charge challenge with{" "}
        <code className="font-mono text-zinc-300">intent=&quot;charge&quot;</code> for a one time L1 payment, and, when prepaid sessions apply, a
        second challenge with <code className="font-mono text-zinc-300">intent=&quot;session&quot;</code>. Pick the one that matches how you want to
        pay, then decode its <code className="font-mono text-zinc-300">request</code> parameter to read the payment terms.
      </p>
      <p className="mt-3 text-sm text-zinc-400">
        When the request includes a body, for example a <code className="font-mono text-zinc-300">POST</code>, each{" "}
        <code className="font-mono text-zinc-300">WWW-Authenticate: Payment</code> challenge on the HTTP 402 also carries{" "}
        <code className="break-all font-mono text-zinc-300">digest=&quot;sha-256=:&lt;base64&gt;:&quot;</code> (RFC 9530), the SHA 256 digest of that
        body.
      </p>
      <div className="mt-4 space-y-3">
        <CodeBlock title="curl · step 1 request" code={step1Curl} />
        <CodeBlock title="http · 402 challenge response" code={step1Response} />
        <p className="text-sm text-zinc-400">k402 offers are in the HTTP 402 JSON response body, under <code className="font-mono text-zinc-300">accepts</code>.</p>
        <CodeBlock title="shell · decode request" code={decodedRequest} />
      </div>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Step 2: retry with a Payment credential</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Build a credential JSON that copies the challenge you are answering (<code className="font-mono text-zinc-300">id</code>,{" "}
        <code className="font-mono text-zinc-300">realm</code>, <code className="font-mono text-zinc-300">method</code>,{" "}
        <code className="font-mono text-zinc-300">intent</code>, <code className="font-mono text-zinc-300">request</code>, and{" "}
        <code className="font-mono text-zinc-300">expires</code>, exactly as received) and adds a <code className="font-mono text-zinc-300">payload</code>.
        Three payload types are supported.
      </p>
      <p className="mt-3 text-sm text-zinc-400">
        If the challenge included a <code className="font-mono text-zinc-300">digest</code> parameter, the credential must also echo it as{" "}
        <code className="font-mono text-zinc-300">challenge.digest</code>, exactly as received. If it is missing or different, or the body changed
        since the challenge, the gateway returns HTTP 402 with a fresh challenge.
      </p>

      <h3 className="mt-6 text-base font-medium text-zinc-200">L1 transaction ID</h3>
      <p className="mt-2 text-sm text-zinc-400">
        Pay the charge challenge on chain, wait for the payment to be accepted, then send the 64 character transaction ID.
      </p>
      <div className="mt-3">
        <CodeBlock title="json · credential.json (payload type txid)" code={networkSample(txidCredential)} />
      </div>

      <h3 className="mt-6 text-base font-medium text-zinc-200">Signed raw transaction</h3>
      <p className="mt-2 text-sm text-zinc-400">
        Instead of broadcasting yourself, send the signed raw transaction together with the payer address and payer signature, and the gateway
        broadcasts it for you. <code className="font-mono text-zinc-300">rawTx</code> is a JSON serialized signed Kaspa transaction, and{" "}
        <code className="font-mono text-zinc-300">payerSignature</code> is a 128 hex character BIP 340 Schnorr signature.
      </p>
      <div className="mt-3">
        <CodeBlock title="json · credential.json (payload type rawTx)" code={rawTxCredential} />
      </div>

      <h3 className="mt-6 text-base font-medium text-zinc-200">Prepaid session</h3>
      <p className="mt-2 text-sm text-zinc-400">
        Answer the session challenge with a prepaid debit nonce and its signature to spend from a prepaid balance without a new on chain payment
        for every call.
      </p>
      <ol className="mt-3 list-decimal space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          Call <code className="font-mono text-zinc-300">POST /v1/prepaid/challenge</code> on the gateway. It returns the prepaid debit{" "}
          <code className="font-mono text-zinc-300">nonce</code> and the signing message for this call. The debit is bound to the payer, the endpoint,
          the HTTP method, the path, and the body.
        </li>
        <li>
          Sign the returned message with the depositing key. The result is a 128 hex character BIP 340 Schnorr signature.
        </li>
        <li>
          Put that debit nonce in <code className="font-mono text-zinc-300">payload.nonce</code> and the signature in{" "}
          <code className="font-mono text-zinc-300">payload.signature</code>, then echo the session challenge as usual.
        </li>
      </ol>
      <p className="mt-3 text-sm text-zinc-400">
        Note: <code className="font-mono text-zinc-300">methodDetails.nonce</code> inside the decoded{" "}
        <code className="font-mono text-zinc-300">request</code> of the <code className="font-mono text-zinc-300">intent=&quot;session&quot;</code>{" "}
        challenge is not the debit nonce. Always use the nonce returned by{" "}
        <code className="font-mono text-zinc-300">POST /v1/prepaid/challenge</code>. The prepaid flow is described in the{" "}
        <Link href="/docs/any-language" className="text-kas-400 hover:underline">
          any language guide
        </Link>
        .
      </p>
      <div className="mt-3">
        <CodeBlock title="json · credential.json (payload type prepaid)" code={prepaidCredential} />
      </div>

      <p className="mt-6 text-sm text-zinc-400">
        Encode the credential as base64url without padding and send it on the retry.
      </p>
      <div className="mt-3 space-y-3">
        <CodeBlock title="shell · encode credential" code={encodeCredential} />
        <CodeBlock title="curl · step 2 retry" code={step2Curl} />
      </div>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Step 3: read the receipt and verify it</h2>
      <p className="mt-3 text-sm text-zinc-400">
        A successful retry returns HTTP 200 with the paid response body and a <code className="font-mono text-zinc-300">Payment-Receipt</code>{" "}
        header. Decode it to get the receipt envelope, which carries the BIP 340 signed KasGate receipt and the{" "}
        <code className="font-mono text-zinc-300">keysUrl</code> of the public signing keys.
      </p>
      <div className="mt-4 space-y-3">
        <CodeBlock title="http · 200 success response" code={step3Response} />
        <CodeBlock title="json · decoded Payment-Receipt" code={decodedReceipt} />
        <CodeBlock title="shell · decode receipt and fetch keys" code={verifyCurl} />
      </div>
      <p className="mt-3 text-sm text-zinc-400">
        To verify, check the BIP 340 signature inside <code className="font-mono text-zinc-300">receipt</code> against the public key whose key ID
        matches, taken from{" "}
        <a href={keysUrl} target="_blank" rel="noopener noreferrer" className="break-all font-mono text-kas-400 hover:underline">
          {keysUrl}
        </a>
        . Also confirm that <code className="font-mono text-zinc-300">challengeId</code> matches the challenge you answered and that{" "}
        <code className="font-mono text-zinc-300">network</code> is <code className="font-mono text-zinc-300">{network}</code>.
      </p>

      <section id="no-answer-no-charge" aria-labelledby="no-answer-no-charge-heading" className="mt-10 min-w-0 scroll-mt-24" data-docs-no-answer-no-charge="">
        <h2 id="no-answer-no-charge-heading" className="text-xl font-medium text-zinc-100">
          No answer, no charge
        </h2>
        <p className="mt-3 text-sm text-zinc-400">
          If a paid call does not get an answer from the upstream API, you should not be left paying for nothing. What happens next depends on how the call was paid.
        </p>

        <h3 className="mt-6 text-base font-medium text-zinc-200">Prepaid sessions</h3>
        <p className="mt-2 text-sm text-zinc-400">
          This covers prepaid sessions, including Machine Payments Protocol calls with{" "}
          <code className="font-mono text-zinc-300">intent=&quot;session&quot;</code>. If the upstream API returns HTTP{" "}
          <code className="font-mono text-zinc-300">5xx</code>, times out, or fails to respond (<code className="font-mono text-zinc-300">502</code> or a
          connection error), the gateway automatically refunds the full call debit back to your prepaid balance. The prepaid receipt in the{" "}
          <code className="font-mono text-zinc-300">X-KasGate-Prepaid-Receipt</code> header then shows{" "}
          <code className="font-mono text-zinc-300">status: &quot;refunded&quot;</code>. Even if a worker stops mid request before recording the upstream
          status, a background sweeper restores the held debit automatically (default 15 minute window). Nothing touches the chain.
        </p>

        <h3 className="mt-6 text-base font-medium text-zinc-200">Direct on chain per call payments</h3>
        <p className="mt-2 text-sm text-zinc-400">
          This covers direct on chain per call payments with <code className="font-mono text-zinc-300">kaspa-exact-v2</code> and Machine Payments
          Protocol calls with <code className="font-mono text-zinc-300">intent=&quot;charge&quot;</code>. Kaspa Layer 1 payments settle straight to the seller
          before the upstream API is called, and KasGate never holds custody, so an on chain transaction cannot be reversed. Instead, when the
          upstream returns HTTP <code className="font-mono text-zinc-300">5xx</code> or fails to respond:
        </p>
        <ol className="mt-3 list-decimal space-y-2 pl-5 text-sm text-zinc-400">
          <li>
            <span className="text-zinc-200">Free retries on the same payment.</span> Resend the same transaction ID for up to 3 total attempts within
            10 minutes without paying again. This applies to every direct on chain payment, including{" "}
            <code className="font-mono text-zinc-300">k402</code> payments and Machine Payments Protocol{" "}
            <code className="font-mono text-zinc-300">intent=&quot;charge&quot;</code> payments submitted as{" "}
            <code className="font-mono text-zinc-300">txid</code> only.
          </li>
          <li>
            <span className="text-zinc-200">Automatic prepaid credit.</span> If the call still fails after the retries are used up, the seller share of
            that payment is automatically credited to your prepaid balance with that seller, and the failing response carries the{" "}
            <code className="font-mono text-zinc-300">X-KasGate-Credit</code> header. If the 10 minute retry window closes first, the background sweep
            applies the credit automatically after the window plus a short grace period. Credits apply only to{" "}
            <code className="font-mono text-zinc-300">x402</code> (<code className="font-mono text-zinc-300">kaspa-exact-v2</code>) payments and signed{" "}
            <code className="font-mono text-zinc-300">rawTx</code> Machine Payments Protocol{" "}
            <code className="font-mono text-zinc-300">intent=&quot;charge&quot;</code> payments with a proven P2PK Schnorr payer key, and only when the seller
            has failed delivery credits enabled (on by default; sellers can opt out, and can also opt out of timeout credits specifically).{" "}
            <code className="font-mono text-zinc-300">k402</code> payments and Machine Payments Protocol{" "}
            <code className="font-mono text-zinc-300">intent=&quot;charge&quot;</code> payments submitted as{" "}
            <code className="font-mono text-zinc-300">txid</code> only do not get automatic prepaid credit, because they do not prove a P2PK Schnorr payer
            key. The small protocol treasury fee is not reversed.
          </li>
        </ol>

        <h3 className="mt-6 text-base font-medium text-zinc-200">What counts as an answer</h3>
        <p className="mt-2 text-sm text-zinc-400">
          Upstream <code className="font-mono text-zinc-300">4xx</code> responses, such as <code className="font-mono text-zinc-300">400</code> or{" "}
          <code className="font-mono text-zinc-300">404</code> from the API itself, count as a delivered answer and are not refunded. Oversized upstream
          bodies that the proxy refuses because of its size limit are not credited on direct Layer 1 payments. Prepaid calls do refund them.
        </p>
        <p className="mt-3 text-sm text-zinc-400">
          The same rules apply to <code className="font-mono text-zinc-300">x402</code> payments, which can receive the automatic prepaid credit.{" "}
          <code className="font-mono text-zinc-300">k402</code> payments get the same free retries on the same transaction ID, but they do not get
          automatic prepaid credit. See the{" "}
          <Link href="/docs/gatekeeper#no-answer-no-charge" className="text-kas-400 hover:underline">
            GateKeeper developer guide
          </Link>{" "}
          for details.
        </p>
      </section>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Wire contract reference</h2>
      <div className="mt-4 grid gap-3">
        {WIRE_ROWS.map((row) => (
          <div key={row.part} className="card p-4">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-base font-medium text-zinc-100">{row.part}</span>
              <code className="break-all rounded bg-zinc-900 px-2 py-0.5 font-mono text-xs text-kas-300">{row.header}</code>
            </div>
            <p className="mt-1 text-xs text-zinc-500">{row.direction}</p>
            <p className="mt-2 break-words text-sm text-zinc-400">{row.detail}</p>
          </div>
        ))}
      </div>

      <h3 className="mt-8 text-base font-medium text-zinc-200">Credential payload types</h3>
      <div className="mt-3 grid gap-3 sm:grid-cols-3">
        {PAYLOAD_ROWS.map((row) => (
          <div key={row.type} className="card p-4">
            <code className="break-all font-mono text-sm text-kas-300">{row.type}</code>
            <p className="mt-1 text-xs text-zinc-500">
              intent <code className="font-mono">{row.intent}</code>
            </p>
            <p className="mt-2 break-words font-mono text-xs text-zinc-300">{row.fields}</p>
            <p className="mt-2 text-sm text-zinc-400">{row.use}</p>
          </div>
        ))}
      </div>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Specification and further reading</h2>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        <li>
          Open companion specification:{" "}
          <a href={SPEC_URL} target="_blank" rel="noopener noreferrer" className="break-all text-kas-400 hover:underline">
            docs/specs/mpp-method-kaspa-01.md
          </a>{" "}
          on GitHub.
        </li>
        <li>
          GateKeeper endpoints, smart router, health feed, and MCP tools:{" "}
          <Link href="/docs/gatekeeper" className="text-kas-400 hover:underline">
            GateKeeper developer guide
          </Link>
          .
        </li>
        <li>
          Machine readable discovery for agents:{" "}
          <Link href="/llms.txt" className="text-kas-400 hover:underline">
            llms.txt
          </Link>
          .
        </li>
      </ul>

      <p className="mt-10 flex flex-wrap gap-4 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs/gatekeeper" className="text-kas-400 hover:underline">
          GateKeeper developer guide
        </Link>
        <Link href="/docs/any-language" className="text-kas-400 hover:underline">
          Any language via HTTP 402
        </Link>
        <Link href="/docs" className="text-kas-400 hover:underline">
          All docs
        </Link>
      </p>
    </div>
  );
}

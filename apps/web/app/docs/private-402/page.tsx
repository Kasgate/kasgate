import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import { networkSample } from "@/lib/network-copy";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: IS_TESTNET ? "Private 402 (Testnet)" : "Private 402 (Mainnet Beta)",
  description: IS_TESTNET
    ? "Encrypt request and response bodies between buyer and seller, so KasGate only relays ciphertext. Kaspa testnet-10."
    : "Encrypt request and response bodies between buyer and seller, so KasGate only relays ciphertext. Kaspa mainnet.", path: "/docs/private-402" });

const PY_SNIPPET = `from kasgate_client import KasGateClient

async with KasGateClient(PRIVATE_KEY_HEX, private_mode=True) as client:
    # Deposit once to get prepaid credit at the seller (at least 0.6 KAS total).
    await client.prepaid_deposit("https://gateway.example", "my-endpoint", 100_000_000)
    # Each call is then a signed debit of that credit, with the body encrypted.
    response = await client.prepaid_request("POST", "https://gateway.example/p/my-endpoint", json={"q": "..."})
    print(response.json())  # decrypted locally`;

const PY_ONCHAIN_SNIPPET = `from kasgate_client import KasGateClient

async with KasGateClient(PRIVATE_KEY_HEX, private_mode=True) as client:
    # Pays on-chain, per call, when the endpoint accepts on-chain payments.
    response = await client.post("https://gateway.example/p/my-endpoint", json={"q": "..."})
    print(response.json())  # decrypted locally`;

const JS_SNIPPET = `import { KasGateClient } from "kasgate-client";

const client = new KasGateClient(key, { network: "kaspa:testnet-10", privateMode: true });
// post pays on-chain, per call, with the request and response bodies encrypted.
const response = await client.post("https://gateway.example/p/my-endpoint", {
  headers: { "content-type": "application/json" },
  body: JSON.stringify({ q: 1 }),
});
console.log(response.status, await response.json()); // decrypted locally`;

export default function Private402DocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Private 402</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet Beta</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        Private 402 encrypts the request and response bodies of a paid call between the buyer and the seller. KasGate passes the encrypted
        bodies along without being able to read them. {IS_TESTNET ? "It is available on Kaspa testnet-10 only." : "It is not enabled for Mainnet Beta yet."}
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">What is hidden</h2>
      <ul className="mt-3 list-disc space-y-3 pl-5 text-sm text-zinc-400">
        <li>The request body the buyer sends, and the response body the seller returns. KasGate, and anyone who can see KasGate&apos;s traffic, sees only ciphertext.</li>
        <li>Only the buyer and the seller can read the bodies. The seller&apos;s private key stays on the seller&apos;s own machine.</li>
      </ul>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">What is not hidden</h2>
      <ul className="mt-3 list-disc space-y-3 pl-5 text-sm text-zinc-400">
        <li>Payment headers and the 402 payment challenge, which stay readable so the payment can be checked as usual.</li>
        <li>Amounts: what was paid is still visible, including on-chain for on-chain payments.</li>
        <li>Timing and size: when a call happens and roughly how large it is.</li>
        <li>
          The request path, query string and method are not encrypted. They are visible on the wire, to KasGate and to the seller. Don&apos;t put secrets
          such as passwords or API keys in the query string.
        </li>
        <li>The protection is meant for passive observers and for a KasGate gateway that passes messages along unchanged. It does not protect against a gateway that actively swaps keys.</li>
      </ul>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">{IS_TESTNET ? "Testnet only" : "Availability"}</h2>
      <p className="mt-3 text-sm text-zinc-400">
        {IS_TESTNET ? "Private 402 runs on Kaspa testnet-10 only. Trying to turn it on elsewhere is refused. Payments use free testnet KAS, not real money." : "Private 402 is not enabled for Mainnet Beta yet; trying to turn it on is refused."} It can be turned on for any endpoint with a fixed KAS price, whether the endpoint is prepaid only or also accepts on-chain
        payments. USD-priced and metered endpoints can&apos;t use it.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">For sellers: turning it on</h2>
      <ol className="mt-3 list-decimal space-y-3 pl-5 text-sm text-zinc-400">
        <li>
          Generate an X25519 keypair on your own machine with an SDK helper: <code className="break-words font-mono text-zinc-300">generatePrivate402Keypair()</code> in
          JavaScript, or <code className="break-words font-mono text-zinc-300">SellerKey.<wbr />generate_file(<wbr />&quot;/secure/<wbr />private402.key&quot;)</code> in Python, which writes the
          private key to a file only you can read. Keep that file out of source control, and publish only the 64-character hex public key.
        </li>
        <li>
          Export your account-level extended public key at <code className="break-words font-mono text-zinc-300">m/44&apos;/111111&apos;/0&apos;</code> from your wallet or key
          tool, on your own machine. It is watch-only and starts with kpub or ktub. Never share your seed phrase or an extended private key (kprv or ktrv).
        </li>
        <li>
          In the dashboard, open the endpoint form, turn on <span className="text-zinc-200">{IS_TESTNET ? "Private 402 (testnet)" : "Private 402"}</span>, and paste the X25519
          public key and the watch-only xpub. Make sure the endpoint has a fixed KAS price, then save. It can be prepaid only or accept on-chain
          payments.
        </li>
        <li>
          Put the SDK&apos;s seller helper in front of your API so it decrypts requests and encrypts responses:{" "}
          <code className="break-words font-mono text-zinc-300">private402Seller</code> in JavaScript, or <code className="break-words font-mono text-zinc-300">Private402Seller</code> in
          Python. Both read the private key from the file you generated. Buyers see a &quot;Private 402&quot; badge on your endpoint in the directory.
        </li>
      </ol>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">For buyers: privateMode</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Turn on private mode in the SDK. It finds the seller&apos;s public key from the directory or catalog, encrypts each call, and decrypts the
        response locally. If the endpoint doesn&apos;t publish a usable key, or the response can&apos;t be verified as encrypted, the SDK stops with an
        error instead of sending or returning plaintext.
      </p>
      <div className="mt-4 space-y-3">
        <CodeBlock code={networkSample(PY_ONCHAIN_SNIPPET)} title="python: pay on-chain per call" />
        <CodeBlock code={networkSample(PY_SNIPPET)} title="python: pay from prepaid credit" />
        <CodeBlock code={networkSample(JS_SNIPPET)} title="javascript: pay on-chain per call" />
      </div>
      <p className="mt-3 text-sm text-zinc-400">
        {IS_TESTNET ? "In this testnet phase, free" : "Free"} trial calls are encrypted in the Python SDK, and the JavaScript SDK refuses trial calls in privateMode. Payment-channel calls stay plaintext. Receipts still work: they are computed over the
        encrypted bytes as sent and received.
      </p>

      <p className="mt-10 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs" className="text-kas-400 hover:underline">
          All docs
        </Link>
      </p>
    </div>
  );
}

import type { Metadata } from "next";
import Link from "next/link";
import { CodeBlock } from "@/components/code-block";

export const metadata: Metadata = {
  title: "Private 402 (Testnet)",
  description: "Encrypt request and response bodies between buyer and seller, so KasGate only relays ciphertext. Kaspa testnet-10.",
};

const PY_SNIPPET = `from kasgate_client import KasGateClient

async with KasGateClient(PRIVATE_KEY_HEX, private_mode=True) as client:
    response = await client.post("https://gateway.example/p/my-endpoint", json={"q": "..."})
    print(response.json())  # decrypted locally`;

const JS_SNIPPET = `import { KasGateClient } from "kasgate-client";

const client = new KasGateClient(key, { network: "kaspa:testnet-10", privateMode: true });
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
        <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
      </div>
      <p className="mt-4 text-zinc-400">
        Private 402 encrypts the request and response bodies of a paid call between the buyer and the seller. KasGate passes the encrypted
        bodies along without being able to read them. It is available on Kaspa testnet-10 only.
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
        <li>Metadata the seller sees, such as the request path and method.</li>
        <li>The protection is meant for passive observers and for a KasGate gateway that passes messages along unchanged. It does not protect against a gateway that actively swaps keys.</li>
      </ul>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">Testnet only</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Private 402 runs on Kaspa testnet-10 only. Trying to turn it on elsewhere is refused. For now it can be turned on only for prepaid-only
        endpoints with a fixed KAS price. USD-priced and metered endpoints can&apos;t use it.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">For sellers: turning it on</h2>
      <ol className="mt-3 list-decimal space-y-3 pl-5 text-sm text-zinc-400">
        <li>Generate an X25519 keypair on your own machine. Keep the private key there; it is never sent to KasGate.</li>
        <li>Export your account-level watch-only extended public key (it starts with kpub or ktub). Never share your seed phrase or an extended private key.</li>
        <li>
          In the dashboard, open the endpoint form, turn on <span className="text-zinc-200">Private 402 (testnet)</span>, and paste the X25519
          public key and the watch-only xpub. Make sure the endpoint is prepaid only with a fixed KAS price, then save.
        </li>
        <li>Your upstream must decrypt requests and encrypt responses with the Private 402 seller helper from the SDK. Buyers see a &quot;Private 402&quot; badge on your endpoint in the directory.</li>
      </ol>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">For buyers: privateMode</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Turn on private mode in the SDK. It finds the seller&apos;s public key from the directory or catalog, encrypts each call, and decrypts the
        response locally. If the endpoint doesn&apos;t publish a usable key, or the response can&apos;t be verified as encrypted, the SDK stops with an
        error instead of sending or returning plaintext.
      </p>
      <div className="mt-4 space-y-3">
        <CodeBlock code={PY_SNIPPET} title="python" />
        <CodeBlock code={JS_SNIPPET} title="javascript" />
      </div>
      <p className="mt-3 text-sm text-zinc-400">
        In this testnet phase, free trial calls and payment-channel calls are not encrypted. Receipts still work: they are computed over the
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

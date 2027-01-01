import type { Metadata } from "next";
import { networkSample } from "@/lib/network-copy";
import Link from "next/link";
import type { ReactNode } from "react";
import { ExternalLink, Rocket } from "lucide-react";
import { CodeBlock } from "@/components/code-block";
import { AnyLanguageTabs } from "@/components/any-language-tabs";
import { FaucetBox } from "@/components/faucet-box";
import { DEMO_ENDPOINT_SLUG, GATEWAY_PUBLIC_URL, GITHUB_REPO_URL, IS_TESTNET, KASWARE_URL, NETWORK_LABEL } from "@/lib/config";

export const metadata: Metadata = pageMetadata({ title: "Quickstart",
  description: IS_TESTNET ? "Live in 5 minutes: sell a paid API with KasGate, or call one from Python or JavaScript and pay in KAS. Testnet-10." : "Live in 5 minutes: sell a paid API with KasGate, or call one from Python or JavaScript and pay in KAS. Kaspa mainnet.", path: "/quickstart" });

const SDK_GIT = `git+${GITHUB_REPO_URL}.git`;
const INSTALL_SDK = `pip install "${SDK_GIT}#subdirectory=packages/buyer-sdk"`;
const INSTALL_MCP = `pip install "${SDK_GIT}#subdirectory=packages/mcp-server"`;
const INSTALL_JS = `# 1. the SDK, built from the repository
git clone ${GITHUB_REPO_URL}.git
(cd kasgate/packages/js-client && npm install && npm run build)
npm install ./kasgate/packages/js-client

# 2. the official Kaspa WASM SDK (signs the transaction): download kaspa-wasm32-sdk-v2.1.0.zip from
#    https://github.com/kaspanet/rusty-kaspa/releases, unzip it, then point to its Node build
export KASPA_WASM_PATH=$PWD/kaspa-wasm32-sdk/nodejs/kaspa`;
const DEMO_URL = `${GATEWAY_PUBLIC_URL}/p/${DEMO_ENDPOINT_SLUG}`;
/** Mainnet has no public demo endpoint: samples call the seller's own /p/<slug> URL. */
const SAMPLE_URL = IS_TESTNET ? DEMO_URL : `${GATEWAY_PUBLIC_URL}/p/<your-slug>`;

const CURL_402 = `# Call your paid URL with no payment: the gateway answers HTTP 402 with the exact terms.
curl -i ${GATEWAY_PUBLIC_URL}/p/<your-slug>

# HTTP/2 402
# payment-required: <Base64 JSON: amount, payTo, platformFee, nonce, expiresAt>
# x-kasgate-trial-offer: <only when you enabled free trial calls>
# {"error":"payment_required","message":"payment is required to access this resource", ...}

# The same terms as plain JSON, nothing is paid:
curl -s ${GATEWAY_PUBLIC_URL}/v1/quote/<your-slug>`;

const CURL_DEMO = `# Try it on the live demo endpoint (price 0.6 KAS):
curl -i ${DEMO_URL}`;

const KEYGEN = `python - <<'PY'
import secrets
import kaspa

key = secrets.token_hex(32)  # your buyer private key: keep it secret, testnet only
print("address:", kaspa.PrivateKey(key).to_address("testnet").to_string())
open("buyer.key", "w").write(key)
PY
chmod 600 buyer.key`;
import { pageMetadata } from "@/lib/seo";

const SDK_EXAMPLE = `import os

from kasgate_client import KasGateSyncClient, receipt_of, trial_receipt_of

KEY = os.environ["KASGATE_BUYER_KEY"]  # 64 hex chars: the funded ${IS_TESTNET ? "kaspatest:" : "kaspa:"} key from buyer.key
URL = "${SAMPLE_URL}"

# 1. Free trial call: signs a trial text and never spends KAS (while the endpoint offers one).
with KasGateSyncClient(KEY, network="${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}") as client:
    response = client.trial_request("GET", URL)
    print(response.status_code, trial_receipt_of(response))

# 2. Paid call: answers the 402 with one Kaspa transaction, refusing anything above 1 KAS.
with KasGateSyncClient(KEY, network="${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}", use_free_trials=False) as client:
    response = client.get(URL, max_price_kas="1")
    print(response.status_code, receipt_of(response))`;

const JS_SDK_EXAMPLE = `import { KasGateClient, receiptOf } from "kasgate-client";

const key = process.env.KASGATE_BUYER_KEY; // 64 hex chars: the funded ${IS_TESTNET ? "kaspatest:" : "kaspa:"} key from buyer.key
const client = new KasGateClient(key, { network: "${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}", useFreeTrials: false });

// Answers the 402 with one real Kaspa transaction (0.6 KAS), refusing anything above 1 KAS.
const response = await client.get("${SAMPLE_URL}", { maxSpendKas: "1" });
console.log(response.status, receiptOf(response)?.txId);`;

const MCP_CONFIG = `{
  "mcpServers": {
    "kasgate": {
      "command": "kasgate-mcp",
      "env": {
        "KASGATE_BUYER_PRIVATE_KEY_FILE": "/home/me/.config/kasgate/buyer.key",
        "KASGATE_GATEWAY_URL": "${GATEWAY_PUBLIC_URL}",
        "KASGATE_NETWORK": "${IS_TESTNET ? "kaspa:testnet-10" : "kaspa:mainnet"}",
        "KASGATE_SESSION_BUDGET_KAS": "5"
      }
    }
  }
}`;

function TextLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <Link href={href} className="text-kas-300 underline decoration-kas-700 underline-offset-2 hover:text-kas-200">
      {children}
    </Link>
  );
}

function Ext({ href, children }: { href: string; children: ReactNode }) {
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 text-kas-300 underline decoration-kas-700 underline-offset-2 hover:text-kas-200">
      {children}
      <ExternalLink className="h-3 w-3" aria-hidden />
    </a>
  );
}

function Code({ children }: { children: ReactNode }) {
  return <code className="font-mono text-kas-300">{children}</code>;
}

function Step({ n, title, children }: { n: number; title: string; children: ReactNode }) {
  return (
    <li className="card flex gap-4 p-5">
      <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-kas-700 bg-kas-900/40 font-mono text-sm text-kas-300">{n}</span>
      <div className="min-w-0 flex-1 space-y-3 text-sm text-zinc-400">
        <h3 className="text-base font-medium text-zinc-100">{title}</h3>
        {children}
      </div>
    </li>
  );
}

export default function QuickstartPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">
        <Rocket className="mr-1 h-3 w-3" aria-hidden />
        quickstart · {IS_TESTNET ? "testnet" : "mainnet"} · {NETWORK_LABEL}
      </span>
      <h1 className="mt-4 text-3xl font-bold tracking-tight text-zinc-50">Live in 5 minutes</h1>
      <p className="mt-4 text-zinc-400">
        Two tracks: put a paywall in front of your API and get paid in KAS per call, or call a paid API from Python or an MCP client and pay onchain. Everything here
        {IS_TESTNET ? "runs on Kaspa testnet-10 with free test coins that have no value" : "runs on Kaspa mainnet with real KAS"}. KasGate is live on Mainnet and is non custodial: it never holds funds or private keys. It has
        been internally reviewed by security testers and has not yet had an independent security audit; an independent third party security audit is planned. Start with small amounts on
        mainnet.
      </p>
      <p className="mt-3 text-sm text-zinc-400">
        The platform fee is <span className="text-zinc-200">max(1.0%, 0.2 KAS)</span> per paid call, sent to the treasury in the same transaction as the merchant&apos;s share.
        The minimum price is <span className="text-zinc-200">0.6 KAS</span>. KasGate never holds your funds.
      </p>
      <ul className="mt-3 list-disc space-y-1 pl-5 text-sm text-zinc-400" data-fee-schedule="">
        <li>
          <span className="text-zinc-200">Paid API calls (HTTP 402):</span> platform fee = max(ceil(1% of the price), 0.2 KAS), rounded up to a whole sompi. A 0.6 KAS
          call sends 0.4 KAS to the owner and 0.2 KAS as the fee. Prepaid credit{IS_TESTNET ? " and payment channels" : ""} are optional ways to pay for repeat calls.{" "}
          <Link href="/legal/fees#gatekeeper" className="text-kas-400 hover:underline">
            How GateKeeper fees work
          </Link>
          .
        </li>
        <li>
          <span className="text-zinc-200">KasGate Pay:</span> 0% under 26.67 KAS, 0.75% from 26.67 KAS{IS_TESTNET ? " (0% during the testnet-10 launch)" : ""}. Payments of 26.67 KAS or more settle directly on L1.
        </li>
        <li>
          <span className="text-zinc-200">KasRelay:</span> 1.5%.
        </li>
        <li>
          Minimum fee for paid API calls 0.2 KAS. Minimum channel close 0.41 KAS. Kaspa network fees are passed through at cost, and a stablecoin
          swap spread is shown as its own line.
        </li>
      </ul>
      <nav aria-label="Tracks" className="mt-6 flex flex-wrap gap-3">
        <a href="#sellers" className="btn-primary px-5 py-2.5">
          Sell your API
        </a>
        <a href="#buyers" className="btn-secondary px-5 py-2.5">
          Pay as an agent or developer
        </a>
        <a href="#any-language" className="btn-secondary px-5 py-2.5">
          Any language (HTTP 402)
        </a>
      </nav>

      <section id="sellers" className="mt-14 scroll-mt-20">
        <h2 className="text-2xl font-semibold text-zinc-50">Sellers: your first paid API in 5 minutes</h2>
        <p className="mt-2 text-sm text-zinc-400">You need a public HTTP API and the KasWare wallet on {IS_TESTNET ? "Testnet 10" : "Mainnet"}. No code changes on your side.</p>
        <ol className="mt-6 space-y-4">
          <Step n={1} title="Sign in with KasWare">
            <p>
              Install <Ext href={KASWARE_URL}>KasWare</Ext>, create a wallet and switch it to <strong className="text-zinc-200">{IS_TESTNET ? "Testnet 10" : "Mainnet"}</strong>. First time here: open{" "}
              <TextLink href="/onboarding">/onboarding</TextLink>, choose a display name and sign the login challenge. KasWare signs a message; it does not send funds.
              Your API key is shown once, so store it. Already registered: <TextLink href="/login">/login</TextLink> takes you to your{" "}
              <TextLink href="/dashboard">dashboard</TextLink>.
            </p>
            <p>Your payout address is the wallet you sign in with. Every payment pays your share straight to it.</p>
          </Step>
          <Step n={2} title="Create an endpoint">
            <p>In onboarding step 2, or with <strong className="text-zinc-200">New endpoint</strong> in the dashboard, fill in:</p>
            <ul className="list-disc space-y-1 pl-5">
              <li>
                <strong className="text-zinc-200">Upstream API URL</strong>: the public API KasGate forwards paid calls to (no localhost or private IPs). An optional secret
                upstream header keeps your own API key out of buyers&apos; hands.
              </li>
              <li>
                <strong className="text-zinc-200">Price per call</strong>: in KAS (or USD), at least 0.6 KAS for an onchain payment. The fee is max(1.0%, 0.2 KAS) of the price
                and the rest is yours.
              </li>
              <li>
                <strong className="text-zinc-200">Free trial calls per buyer</strong> (optional): let each buyer key try your API before paying, with a daily cap across all
                buyers.
              </li>
              <li>Name, category, description and a slug (automatically generated if empty). Leave it listed to appear in the public directory and machine readable catalog.</li>
            </ul>
          </Step>
          <Step n={3} title="Copy your /p/<slug> URL">
            <p>
              You get a proxy URL of the form <Code>{GATEWAY_PUBLIC_URL}/p/&lt;slug&gt;</Code>. Share it, or let agents find it through the{" "}
              <TextLink href="/directory">directory</TextLink>. Any path or query after the slug is forwarded to your upstream.
            </p>
          </Step>
          <Step n={4} title="Test it with curl: you should see the 402">
            <CodeBlock title="shell" code={networkSample(CURL_402)} />
            <p>
              A 402 with a <Code>payment-required</Code> header means your paywall is live. A paying buyer signs one transaction, outputs[0] to you and outputs[1] to the
              treasury, retries, and gets your API&apos;s response. Watch settlements and revenue in the dashboard.
            </p>
            {IS_TESTNET ? <CodeBlock title="shell" code={CURL_DEMO} /> : null}
          </Step>
        </ol>
      </section>

      <section id="buyers" className="mt-16 scroll-mt-20">
        <h2 className="text-2xl font-semibold text-zinc-50">Buyers and agents: pay for a call from Python or JavaScript</h2>
        <p className="mt-2 text-sm text-zinc-400">
          Python 3.10 or newer, or Node.js 20 or newer. The SDK answers the 402, enforces your spend cap, signs one Kaspa transaction and retries.
        </p>
        <ol className="mt-6 space-y-4">
          <Step n={1} title="Install the Python SDK">
            <CodeBlock title="shell" code={networkSample(INSTALL_SDK)} />
            <p>
              This installs <Code>kasgate-client</Code> from the public repository (it is not on PyPI yet). Source and README:{" "}
              <Ext href={`${GITHUB_REPO_URL}/tree/main/packages/buyer-sdk`}>packages/buyer-sdk</Ext>.
            </p>
          </Step>
          <Step n={2} title={IS_TESTNET ? "Create a testnet key" : "Create a buyer key"}>
            <CodeBlock title="shell" code={networkSample(KEYGEN)} />
            <p>Use a separate key from your seller wallet. It prints your <Code>{IS_TESTNET ? "kaspatest:" : "kaspa:"}</Code> address; keep <Code>buyer.key</Code> private.</p>
          </Step>
          {!IS_TESTNET ? (
          <Step n={3} title="Fund your buyer wallet with KAS">
            <p>
              Send a small amount of KAS from your KasWare wallet (or an exchange) to the <Code>kaspa:</Code> address printed above. Each paid call spends the
              endpoint&apos;s price plus a small network fee. Start with small amounts.
            </p>
            <p>
              Fund fresh buyer or test wallets with at least 1 KAS, so the change left after a 0.60 KAS call stays above Kaspa&apos;s
              0.30 KAS storage mass floor. Funding with barely ~0.65 KAS can fail with <Code>DustChangeError</Code>.
            </p>
          </Step>
          ) : (
          <Step n={3} title="Get test KAS from the on site faucet">
            <p>
              Paste your <Code>kaspatest:</Code> address below. One claim per address and per IP every 24 hours. If the faucet is empty, the official TN10 faucet and the Kaspa
              Discord <Code>#testnet</Code> channel are the fallback (see the <TextLink href="/beta">testnet guide</TextLink>).
            </p>
            <FaucetBox />
          </Step>
          )}
          <Step n={4} title="Make a free trial call and a paid call">
            <CodeBlock title="python · KasGateSyncClient" code={networkSample(SDK_EXAMPLE)} />
            <p>
              <Code>trial_request</Code> uses a free trial and never pays; each buyer key gets as many trial calls as the endpoint offers {IS_TESTNET ? "(the demo offers 1)" : "(if it offers any)"}. The second client pays: the call costs 0.6 KAS plus
              a small network fee, and <Code>receipt_of</Code> returns the transaction id you can open on the{" "}
              {IS_TESTNET ? <Ext href="https://tn10.kaspa.stream">TN10 explorer</Ext> : <Ext href="https://explorer.kaspa.org">Kaspa explorer</Ext>}. Run <Code>export KASGATE_BUYER_KEY=$(cat buyer.key)</Code> first. Async code uses{" "}
              <Code>KasGateClient</Code> with the same arguments.
            </p>
          </Step>
          <Step n={5} title="Or pay from JavaScript">
            <CodeBlock title="shell" code={networkSample(INSTALL_JS)} />
            <CodeBlock title="javascript · KasGateClient" code={networkSample(JS_SDK_EXAMPLE)} />
            <p>
              The TypeScript SDK lives in{" "}
              <Ext href={`${GITHUB_REPO_URL}/tree/main/packages/js-client`}>packages/js-client</Ext> (it is not on npm yet). It finds your UTXOs over the Kaspa node resolver, builds and signs
              one real transaction with the official Kaspa WASM SDK, and <Code>receiptOf</Code> returns the settled transaction id. {IS_TESTNET ? "This paid call was verified on testnet-10. " : ""}Needs Node 22 or newer.
            </p>
          </Step>
        </ol>

        <h3 className="mt-10 text-xl font-semibold text-zinc-100">Prefer an MCP client?</h3>
        <p className="mt-2 text-sm text-zinc-400">
          <Code>kasgate-mcp</Code> is a stdio MCP server that lets an agent search the catalog, quote a price and pay under a session budget. Install it after the SDK, then add it to
          your MCP client config. Prefer the key file (mode 600) over putting the key in the config.
        </p>
        <div className="mt-4 space-y-4">
          <CodeBlock title="shell" code={networkSample(INSTALL_MCP)} />
          <CodeBlock title="mcp client config (json)" code={networkSample(MCP_CONFIG)} />
        </div>
        <p className="mt-3 text-sm text-zinc-400">
          Tools include <Code>search_catalog</Code>, <Code>inspect_endpoint</Code>, <Code>quote_endpoint</Code>, <Code>get_budget</Code>, <Code>call_free_trial</Code> and{" "}
          <Code>call_with_budget</Code>. Full list and environment variables:{" "}
          <Ext href={`${GITHUB_REPO_URL}/tree/main/packages/mcp-server`}>packages/mcp-server</Ext>.
        </p>
        <p className="mt-3 text-sm text-zinc-400" data-quickstart-mcp-link="">
          Want one command setup for Claude Desktop, Cursor, or ChatGPT with capped agent spending? Read the{" "}
          <TextLink href="/docs/mcp">MCP server and agent wallet guide</TextLink>.
        </p>
      </section>

      <section id="any-language" className="mt-16 scroll-mt-20">
        <h2 className="text-2xl font-semibold text-zinc-50">Works in any language via HTTP 402</h2>
        <p className="mt-2 text-sm text-zinc-400">
          Call a paid URL with any HTTP client: the gateway answers <Code>402</Code> with a <Code>PAYMENT-REQUIRED</Code> header, you retry with one payment
          header (<Code>X-KasGate-Prepaid</Code>, <Code>X-KasGate-Channel-Voucher</Code> or an L1 <Code>PAYMENT-SIGNATURE</Code>), and get <Code>200</Code> plus a signed receipt.
          {IS_TESTNET ? "The examples call the live testnet-10 demo endpoint." : "The examples call a paid endpoint from the directory."} The HTTP calls need no SDK, but the payment header must be signed: see the note under the examples.
        </p>
        <div className="mt-6">
          <AnyLanguageTabs />
        </div>
      </section>

      <section className="mt-16 rounded-lg border border-zinc-800 bg-zinc-900/40 p-5 text-sm text-zinc-400">
        <h2 className="text-lg font-semibold text-zinc-100">Good to know</h2>
        <ul className="mt-3 list-disc space-y-1.5 pl-5">
          <li>{IS_TESTNET ? <>The steps on this page use testnet-10: network <Code>kaspa:testnet-10</Code>, addresses starting with <Code>kaspatest:</Code>. KasGate is live on Mainnet; start with small amounts on mainnet.</> : <>The steps on this page use Kaspa mainnet: network <Code>kaspa:mainnet</Code>, addresses starting with <Code>kaspa:</Code>. KasGate is live on Mainnet; start with small amounts.</>}</li>
          <li>Fee: max(1.0%, 0.2 KAS) per paid call. Minimum price 0.6 KAS. Prepaid credit allows smaller prices; see the SDK README.</li>
          <li>
            More: {IS_TESTNET ? (<><TextLink href="/beta">testnet guide</TextLink>, </>) : null}<TextLink href="/directory">directory</TextLink>,{" "}
            <Ext href={`${GITHUB_REPO_URL}/issues/new?template=bug_report.yml`}>report a bug</Ext>.
          </li>
          <li>
            More guides: <TextLink href="/docs">Docs</TextLink>
          </li>
        </ul>
      </section>
    </div>
  );
}

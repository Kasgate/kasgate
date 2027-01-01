import type { Metadata } from "next";
import Link from "next/link";
import { LegalPage } from "@/components/legal-page";
import { GATEKEEPER_FEE_RULE_TEXT, PAY_FEE_RULE_TEXT, SWAP_SPREAD_LABEL } from "@/lib/fee-preview";
import { pageMetadata } from "@/lib/seo";
import { PREPAID_CREDIT_FEE_LINE } from "@/lib/prepaid-fee-copy";

export const metadata: Metadata = pageMetadata({ title: "Fee Disclosure", description: "Every KasGate fee: KasGate Pay 0% under 26.67 KAS and 0.75% from 26.67 KAS, GateKeeper / 402 1.0%, KasRelay 1.5%, swap spread, and Kaspa network fees at cost.", path: "/legal/fees" });

const ROWS = [
  { product: "KasGate Pay (checkout)", fee: PAY_FEE_RULE_TEXT, note: "No fee on orders under 26.67 KAS; exactly 0.75% from 26.67 KAS up. Paid from the merchant's amount; the buyer pays the listed price." },
  { product: "GateKeeper / HTTP 402 (pay per call APIs)", fee: GATEKEEPER_FEE_RULE_TEXT, note: "max(ceil(1% of the call price), 0.2 KAS), rounded up to a whole sompi. Taken from the price; the caller pays the listed price." },
  { product: SWAP_SPREAD_LABEL, fee: "Shown per quote", note: "Stablecoin (USDC / USDT) payouts only, via our swap liquidity partner. The spread is inside the swap deposit. The locked fixed rate quote includes conversion, network and swap liquidity partner costs, and the exact KAS sent and the exact stablecoin received are shown before you confirm." },
  { product: "KasRelay", fee: "1.5%, minimum 0.2 KAS", note: "Node calls and prepaid deposits on KasRelay endpoints pay 1.5%, with a 0.2 KAS minimum." },
  { product: "L1 Network Fee", fee: "At cost", note: "Paid to Kaspa miners by the buyer's wallet. KasGate keeps none of it." },
] as const;

export default function FeesPage() {
  return (
    <LegalPage
      current="/legal/fees"
      updated="January 1, 2027"
      title="Fee Disclosure"
      intro={
        <>
          <p>KasGate has no signup, monthly or hidden fees. Every payment shows a four line preview before you sign: Call / Order, KasGate Fee, L1 Network Fee and, for stablecoin payouts only, Swap spread.</p>
          <dl className="grid gap-3 sm:grid-cols-2" data-fee-table="">
            {ROWS.map((r) => (
              <div key={r.product} className="card min-w-0 p-4">
                <dt className="text-sm text-zinc-200">{r.product}</dt>
                <dd className="mt-1 font-mono text-base font-semibold text-kas-300">{r.fee}</dd>
                <dd className="mt-1 text-sm text-zinc-400">{r.note}</dd>
              </div>
            ))}
          </dl>
        </>
      }
      sections={[
        {
          id: "pay",
          title: "KasGate Pay",
          body: (
            <>
              <p>
                <span className="text-zinc-200">{PAY_FEE_RULE_TEXT}.</span> Orders worth less than 26.67 KAS pay no KasGate fee at all and the payment has no fee output.
                From 26.67 KAS the fee is exactly 0.75% of the order, rounded up to the nearest sompi.
              </p>
              <p>Example: a 100 KAS order pays a 0.75 KAS fee; a 20 KAS order pays 0 KAS.</p>
            </>
          ),
        },
        {
          id: "gatekeeper",
          title: "GateKeeper and HTTP 402 calls",
          body: (
            <>
              <p>
                <span className="text-zinc-200">Platform fee = max(ceil(1% of the price), 0.2 KAS).</span> The 1% share is rounded up to a whole sompi, and the fee is never
                below the 0.2 KAS minimum. The fee is taken from the call price, so the caller pays the listed price.
              </p>
              <p>
                The 0.2 KAS minimum exists because it is the practical minimum size of a separate fee output on L1. Kaspa storage mass rules make smaller outputs
                impractical to send on their own, so the floor keeps tiny calls viable on chain. The smallest price for an on chain call is 0.6 KAS.
              </p>
              <p>
                With <code className="font-mono text-zinc-300">kaspa-exact-v1</code>, the fee is included in <code className="font-mono text-zinc-300">amount</code>, which is the total the caller pays. It is paid in one
                transaction with two outputs: output 0 goes to the owner&apos;s <code className="font-mono text-zinc-300">payTo</code> address, and output 1 goes to the KasGate treasury.
              </p>
              <p>
                With k402 <code className="font-mono text-zinc-300">kaspa-utxo</code>, <code className="font-mono text-zinc-300">amount_sompi</code> is the owner&apos;s share and{" "}
                <code className="font-mono text-zinc-300">facilitator_fee</code> is the platform fee, so the call price is <code className="font-mono text-zinc-300">amount_sompi</code> plus{" "}
                <code className="font-mono text-zinc-300">facilitator_fee</code>. k402 also adds an identifying amount under 0.01 KAS to the owner.{" "}
                <code className="font-mono text-zinc-300">facilitator_fee</code> is only the k402 field name; KasGate uses no third party facilitator.
              </p>
              <p>
                The <code className="font-mono text-zinc-300">exact</code> scheme (x402 <code>v2</code>) carries no platform fee. It pays the owner the full listed price.
              </p>
              <p data-fee-example="gatekeeper">Worked example: a 0.6 KAS call sends 0.4 KAS to the owner and 0.2 KAS as the fee.</p>
              <p data-prepaid-credit-fees="">{PREPAID_CREDIT_FEE_LINE}</p>
              <p>Kaspa network fees are passed on at cost. KasGate adds nothing to them.</p>
              <p>
                These are the Mainnet rules. Testnet matches them when requests send <code className="font-mono text-zinc-300">X-KasGate-Fee-Version: 2</code>.
              </p>
            </>
          ),
        },
        {
          id: "kasrelay",
          title: "KasRelay",
          body: (
            <>
              <p>
                <span className="text-zinc-200">Platform fee = max(ceil(1.5% of the amount), 0.2 KAS).</span> Paid KasRelay node calls and prepaid deposits on KasRelay endpoints pay 1.5%, rounded up to a whole sompi, and the fee is never below the 0.2 KAS minimum.
              </p>
              <p>The fee is taken from the amount, so the caller pays the listed price. Kaspa network fees are passed on at cost.</p>
            </>
          ),
        },
        {
          id: "swap",
          title: "Stablecoin swaps",
          body: (
            <p>
              Merchants can be paid in USDC or USDT. The buyer&apos;s KAS goes to a swap order with our swap liquidity partner. The {SWAP_SPREAD_LABEL.toLowerCase()} is
              the difference between the market rate and the swap rate, it is shown before you pay, and the merchant still receives the exact invoice amount. KasGate keeps
              no part of the spread.
            </p>
          ),
        },
        {
          id: "network",
          title: "Kaspa network fees",
          body: <p>Kaspa transactions pay a small network fee to miners, set by the wallet from the transaction size. The preview shows an estimate; KasGate adds nothing to it.</p>,
        },
        {
          id: "channels",
          title: "Payment channels and other products",
          body: (
            <p>
              Closing an onchain payment channel charges a 1.0% close fee with a 0.2 KAS floor, the same 1.0% rate as GateKeeper. Channels opened under the
              earlier 1.5% close fee still close at 1.5%. KasRelay node calls (endpoints with the kaspa node role) pay a 1.5% platform fee with a 0.2 KAS minimum fee output. Legacy testnet fee versions are documented in the{" "}
              <Link href="/docs" className="text-kas-400 hover:underline">
                docs
              </Link>{" "}
              until they retire.
            </p>
          ),
        },
        {
          id: "changes",
          title: "Changes to fees",
          body: <p>Any fee change is posted here first and never applies to a payment that has already been quoted.</p>,
        },
      ]}
    />
  );
}

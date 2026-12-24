import type { Metadata } from "next";
import Link from "next/link";
import { LegalPage } from "@/components/legal-page";
import { GATEKEEPER_FEE_RULE_TEXT, PAY_FEE_RULE_TEXT, SWAP_SPREAD_LABEL } from "@/lib/fee-preview";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "Fee Disclosure", description: "Every KasGate fee: KasGate Pay 0% under 26.67 KAS and 0.75% from 26.67 KAS, GateKeeper / 402 1.0%, swap spread, and Kaspa network fees at cost.", path: "/legal/fees" });

const ROWS = [
  { product: "KasGate Pay (checkout)", fee: PAY_FEE_RULE_TEXT, note: "No fee on orders under 26.67 KAS; exactly 0.75% from 26.67 KAS up. Paid from the merchant's amount; the buyer pays the listed price." },
  { product: "GateKeeper / HTTP 402 (pay-per-call APIs)", fee: GATEKEEPER_FEE_RULE_TEXT, note: "1.0% of the call price, rounded up, never below the on-chain output floor (a small flat minimum on very low prices)." },
  { product: SWAP_SPREAD_LABEL, fee: "Shown per quote", note: "Stablecoin (USDC / USDT) payouts only, via our swap liquidity partner. The spread is inside the swap deposit. The locked fixed-rate quote includes conversion, network and swap liquidity partner costs, and the exact KAS sent and the exact stablecoin received are shown before you confirm." },
  { product: "L1 Network Fee", fee: "At cost", note: "Paid to Kaspa miners by the buyer's wallet. KasGate keeps none of it." },
] as const;

export default function FeesPage() {
  return (
    <LegalPage
      current="/legal/fees"
      title="Fee Disclosure"
      intro={
        <>
          <p>KasGate has no sign-up, monthly or hidden fees. Every payment shows a four-line preview before you sign: Call / Order, KasGate Fee, L1 Network Fee and, for stablecoin payouts only, Swap Spread.</p>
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
            <p>
              <span className="text-zinc-200">{GATEKEEPER_FEE_RULE_TEXT}</span> of each paid call, rounded up. On very low prices the fee is a small flat minimum equal to the
              Kaspa on-chain output floor, because a smaller output cannot be sent on the network. The current floor is shown in the dashboard when you set a price.
            </p>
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
              Closing an on-chain payment channel charges a 1.0% close fee with a 0.2 KAS floor, the same 1.0% rate as GateKeeper. Channels opened under the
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

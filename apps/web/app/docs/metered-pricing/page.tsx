import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import Link from "next/link";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: IS_TESTNET ? "Metered pricing (Testnet)" : "Metered pricing (Mainnet Beta)",
  description: IS_TESTNET
    ? "Charge for what each call actually uses, up to a maximum you set. Kaspa testnet-10."
    : "Charge for what each call actually uses, up to a maximum you set. Kaspa mainnet.", path: "/docs/metered-pricing" });

export default function MeteredPricingDocsPage() {
  return (
    <div className="mx-auto max-w-3xl px-4 py-12">
      <div className="flex items-center gap-3">
        <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Metered pricing</h1>
        {IS_TESTNET ? (
          <span className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300">Testnet</span>
        ) : (
          <span className="badge border-kas-800 bg-kas-900/30 font-mono text-kas-300">Mainnet Beta</span>
        )}
      </div>
      <p className="mt-4 text-zinc-400">
        With metered pricing, a call costs what it actually uses instead of a fixed price. Metered endpoints are priced in KAS on {IS_TESTNET ? "Kaspa testnet-10" : "Kaspa mainnet"}.
      </p>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">For sellers</h2>
      <ul className="mt-3 list-disc space-y-3 pl-5 text-sm text-zinc-400">
        <li>In the endpoint form, set Pricing to Metered. Choose a unit: per KB in (request size), per KB out (response size), or per second (time to respond).</li>
        <li>Set a price per unit in KAS and a maximum number of units per call. The maximum charge per call is the price per unit times the max units.</li>
        <li>Metered endpoints are prepaid only, so buyers pay from a prepaid balance. They can&apos;t use{" "}
          <Link href="/docs/channels" className="text-kas-400 hover:underline">
            payment channels
          </Link>
          .
        </li>
      </ul>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">How a call is billed</h2>
      <ol className="mt-3 list-decimal space-y-3 pl-5 text-sm text-zinc-400">
        <li>The maximum charge is held from the buyer&apos;s prepaid balance when the call starts.</li>
        <li>
          After your API responds, KasGate measures the units. Kilobytes and seconds are rounded up, every call is billed at least 1 unit, and never more than the max units.
        </li>
        <li>The buyer pays units times the price per unit. The rest of the hold goes back to their balance.</li>
        <li>If your API doesn&apos;t respond or returns a 5xx error, the whole hold is refunded.</li>
      </ol>

      <h2 className="mt-10 text-xl font-medium text-zinc-100">For buyers</h2>
      <p className="mt-3 text-sm text-zinc-400">
        Keep enough prepaid balance to cover the maximum charge. Each call&apos;s prepaid receipt shows how many units were billed and what was charged.
      </p>
      <p className="mt-10 border-t border-zinc-800 pt-4 text-sm text-zinc-500">
        <Link href="/docs" className="text-kas-400 hover:underline">
          All docs
        </Link>
      </p>
    </div>
  );
}

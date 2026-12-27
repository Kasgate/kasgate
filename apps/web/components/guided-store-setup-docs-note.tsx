import { IS_TESTNET } from "@/lib/config";

export type GuidedStoreSetupDocsPlatform = "woocommerce" | "shopify" | "pay" | "gatekeeper";

const WOOCOMMERCE_DETAILS =
  "For WooCommerce, you confirm ownership with a signed 15 minute one time plugin pairing code that you generate inside WP Admin, under WooCommerce, Settings, Payments, KasGate Pay. No admin REST keys are required.";

const SHOPIFY_DETAILS =
  "For Shopify, Pay Link Assisted is the default mode (Mode B) and needs no Shopify Payments Partner approval. Payments Partner Dev Bridge (Mode A) is an opt in mode for stores that use the partner bridge.";

const SHARED_SAFETY = [
  "Setup stays on Testnet 10 until a verified Testnet payment check passes and you approve going live.",
  "Before every write, you review the exact change and give an explicit per step confirmation.",
  "After 2 consecutive failures, setup stops and hands off to a person for human setup help.",
  "The action log records every step, and one tap rollback can revert the staged changes.",
];

/** Docs note describing Guided Store Setup as an optional helper alongside self serve setup. */
export function GuidedStoreSetupDocsNote({ platform, className = "" }: { platform: GuidedStoreSetupDocsPlatform; className?: string }) {
  const headingId = "guided-store-setup-" + platform + "-heading";
  const details =
    platform === "woocommerce"
      ? [WOOCOMMERCE_DETAILS]
      : platform === "shopify"
        ? [SHOPIFY_DETAILS]
        : [WOOCOMMERCE_DETAILS, SHOPIFY_DETAILS];
  return (
    <section
      id={"guided-store-setup-" + platform}
      aria-labelledby={headingId}
      data-guided-store-setup-docs={platform}
      className={"card min-w-0 scroll-mt-24 border-kas-500/25 p-4 sm:p-6 " + className}
    >
      <div className="flex flex-wrap items-center gap-2">
        <h2 id={headingId} className="text-lg font-semibold text-zinc-50 sm:text-xl">
          Guided Store Setup
        </h2>
        <span className="badge border-kas-700/60 bg-kas-900/50 text-xs text-kas-300">Optional helper</span>
      </div>
      <p className="mt-2 text-sm text-zinc-400">
        Guided Store Setup is an optional helper that sits alongside self serve setup. It never replaces self serve setup, and you can finish every step yourself with the instructions on this page.
      </p>
      <p className="mt-2 text-sm text-zinc-300" data-guided-store-setup-network="">
        {IS_TESTNET
          ? "Guided Store Setup is live on Testnet 10 today."
          : "Guided Store Setup is live on Testnet 10 today. It is not enabled on Mainnet today."}
      </p>
      <ul className="mt-3 list-disc space-y-2 pl-5 text-sm text-zinc-400">
        {details.map((d) => (
          <li key={d}>{d}</li>
        ))}
        {SHARED_SAFETY.map((d) => (
          <li key={d}>{d}</li>
        ))}
      </ul>
    </section>
  );
}

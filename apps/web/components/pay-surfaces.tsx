import { ArrowRight, ExternalLink, Link2, ShoppingBag, ShoppingCart, Store } from "lucide-react";
import Link from "next/link";

export const WOOCOMMERCE_PLUGIN_URL = "https://github.com/Kasgate/kasgate/tree/main/plugins/woocommerce-kasgate-pay";
export const SHOPIFY_PLUGIN_URL = "https://github.com/Kasgate/kasgate/tree/main/plugins/shopify-kasgate-pay";

const SURFACES = [
  {
    id: "pay-links",
    icon: Link2,
    title: "Pay Links",
    body: "Shareable hosted checkout links for invoices, chats, and social posts. Send a link, the buyer pays in KAS or stablecoins, and KasGate confirms the payment on-chain automatically.",
    href: "/dashboard#dash-pay",
    cta: "Create a Pay Link",
    external: false,
  },
  {
    id: "in-person-pos",
    icon: Store,
    title: "In-Person POS",
    body: "Register and counter checkout for physical stores. Staff unlock the register with a PIN, ring up a sale, and show a QR charge that confirms instantly on screen.",
    href: "/pos",
    cta: "Open In-Person POS",
    external: false,
  },
  {
    id: "woocommerce",
    icon: ShoppingCart,
    title: "WooCommerce",
    body: "Accept KasGate Pay in your WooCommerce store. Upload and activate the plugin, then open WooCommerce, Settings, Payments, KasGate Pay and enter your merchant API key and webhook secret.",
    href: WOOCOMMERCE_PLUGIN_URL,
    cta: "WooCommerce install guide",
    external: true,
  },
  {
    id: "shopify",
    icon: ShoppingBag,
    title: "Shopify",
    body: "Accept KasGate Pay at Shopify checkout through the payments bridge. The setup guide shows how to run the bridge, connect your merchant API key, and mark orders paid from signed webhooks.",
    href: SHOPIFY_PLUGIN_URL,
    cta: "Shopify setup guide",
    external: true,
  },
] as const;

/** Four ways for merchants to accept KasGate Pay: Pay Links, In-Person POS, WooCommerce and Shopify. */
export function PaySurfaces({ className = "mt-10" }: { className?: string }) {
  return (
    <section aria-labelledby="pay-surfaces-heading" className={"min-w-0 " + className} data-pay-surfaces="">
      <h2 id="pay-surfaces-heading" className="text-lg font-semibold text-zinc-50">
        Four ways to get paid
      </h2>
      <p className="mt-1 max-w-3xl text-sm text-zinc-400">
        Sell online with shareable Pay Links, take payments in person with the POS register, or add KasGate Pay to your WooCommerce or Shopify store.
      </p>
      <div className="mt-4 grid min-w-0 gap-4 md:grid-cols-2">
        {SURFACES.map(({ id, icon: Icon, title, body, href, cta, external }) => {
          const ctaClass = "btn-secondary mt-5 inline-flex min-h-[44px] items-center justify-center gap-1.5 px-5 py-2.5 sm:self-start";
          return (
            <article key={id} className="card flex min-w-0 flex-col p-5 sm:p-6" data-pay-surface={id}>
              <div className="flex items-center gap-3">
                <span className="flex h-10 w-10 flex-none items-center justify-center rounded-lg border border-kas-800 bg-kas-900/30">
                  <Icon className="h-5 w-5 text-kas-400" aria-hidden />
                </span>
                <h3 className="min-w-0 text-base font-semibold text-zinc-50">{title}</h3>
              </div>
              <p className="mt-3 flex-1 text-sm leading-relaxed text-zinc-400">{body}</p>
              {external ? (
                <a href={href} target="_blank" rel="noopener noreferrer" className={ctaClass} data-pay-surface-cta={id}>
                  {cta}
                  <ExternalLink className="h-4 w-4" aria-hidden />
                  <span className="sr-only"> (opens in a new tab)</span>
                </a>
              ) : (
                <Link href={href} className={ctaClass} data-pay-surface-cta={id}>
                  {cta}
                  <ArrowRight className="h-4 w-4" aria-hidden />
                </Link>
              )}
            </article>
          );
        })}
      </div>
    </section>
  );
}

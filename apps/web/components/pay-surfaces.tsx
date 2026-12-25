import { ArrowRight, ExternalLink, Link2, Store } from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";
import { STORE_ONBOARDING_PATH } from "@/lib/store-onboarding";

export const WOOCOMMERCE_PLUGIN_URL = "https://github.com/Kasgate/kasgate/tree/main/plugins/woocommerce-kasgate-pay";
export const SHOPIFY_PLUGIN_URL = "https://github.com/Kasgate/kasgate/tree/main/plugins/shopify-kasgate-pay";

/** Shopify shopping bag logo, drawn inline (no external image). */
export function ShopifyLogo({ className = "h-6 w-6" }: { className?: string }) {
  return (
    <svg viewBox="0 0 256 292" className={className} aria-hidden="true" focusable="false" data-brand-logo="shopify">
      <path
        d="M223.773626,57.3402078 C223.572932,55.8793405 222.29409,55.0718963 221.236945,54.9832175 C220.182133,54.8945386 197.853734,53.2399781 197.853734,53.2399781 C197.853734,53.2399781 182.346604,37.8448639 180.64537,36.1412966 C178.941803,34.4377293 175.616346,34.9558004 174.325836,35.336186 C174.134476,35.3921937 170.937371,36.3793293 165.646977,38.0152206 C160.466266,23.1101737 151.325344,9.41162582 135.241802,9.41162582 C134.798408,9.41162582 134.341011,9.43029505 133.883615,9.45596525 C129.309654,3.40713457 123.643542,0.779440373 118.74987,0.779440373 C81.285392,0.779440373 63.3862673,47.6135387 57.7738299,71.414474 C43.2164974,75.9254268 32.8737437,79.1318671 31.5528956,79.5472575 C23.4271131,82.0956074 23.1704111,82.3523094 22.1039313,90.0090275 C21.2988208,95.8058236 0.0369009009,260.235071 0.0369009009,260.235071 L165.714653,291.277334 L255.485648,271.856667 C255.485648,271.856667 223.971987,58.8010751 223.773626,57.3402078 L223.773626,57.3402078 Z M156.48972,40.8482763 C152.328815,42.1364532 147.598499,43.5996542 142.471461,45.1865388 C142.476129,44.1994032 142.480796,43.2262696 142.480796,42.1644571 C142.480796,32.8998514 141.194953,25.4414939 139.132003,19.5280151 C147.418807,20.5688247 152.937899,29.9967861 156.48972,40.8482763 L156.48972,40.8482763 Z M128.852258,21.3646006 C131.155574,27.1380602 132.65378,35.4225312 132.65378,46.6030666 C132.65378,47.1748118 132.649112,47.6975503 132.644445,48.2272897 C123.52686,51.0510108 113.620499,54.1174319 103.690802,57.1931876 C109.265901,35.6768995 119.716003,25.2851391 128.852258,21.3646006 L128.852258,21.3646006 Z M117.720729,10.8281537 C119.337951,10.8281537 120.966841,11.3765623 122.525722,12.4500431 C110.519073,18.099819 97.6489725,32.3304399 92.2138928,60.7473424 C84.2701352,63.2070135 76.506069,65.6106769 69.3277499,67.834649 C75.6939575,46.1596724 90.8113669,10.8281537 117.720729,10.8281537 L117.720729,10.8281537 Z"
        fill="#95BF46"
      />
      <path
        d="M221.236945,54.9832175 C220.182133,54.8945386 197.853734,53.2399781 197.853734,53.2399781 C197.853734,53.2399781 182.346604,37.8448639 180.64537,36.1412966 C180.008283,35.5065427 179.149498,35.1821649 178.251042,35.0421456 L165.723988,291.275001 L255.485648,271.856667 C255.485648,271.856667 223.971987,58.8010751 223.773626,57.3402078 C223.572932,55.8793405 222.29409,55.0718963 221.236945,54.9832175"
        fill="#5E8E3E"
      />
      <path
        d="M135.241802,104.585029 L124.173282,137.510551 C124.173282,137.510551 114.474617,132.334507 102.586984,132.334507 C85.1592573,132.334507 84.2818035,143.272342 84.2818035,146.028387 C84.2818035,161.066452 123.48252,166.828244 123.48252,202.052414 C123.48252,229.764553 105.90544,247.610004 82.2048516,247.610004 C53.7646126,247.610004 39.2212821,229.90924 39.2212821,229.90924 L46.8359944,204.750118 C46.8359944,204.750118 61.7853808,217.585214 74.4011133,217.585214 C82.6435785,217.585214 85.9970391,211.095323 85.9970391,206.353338 C85.9970391,186.736644 53.8369559,185.861524 53.8369559,153.629098 C53.8369559,126.500372 73.3089633,100.246767 112.614694,100.246767 C127.760108,100.246767 135.241802,104.585029 135.241802,104.585029"
        fill="#FFFFFF"
      />
    </svg>
  );
}

const WOO_BUBBLE =
  "M232.137523,0 L23.7592719,0 C10.5720702,0 -0.103257595,10.7799647 0.000639559736,23.862498 L0.000639559736,103.404247 C0.000639559736,116.591115 10.6767385,127.266612 23.8639402,127.266612 L122.558181,127.266612 L167.667206,152.384995 L157.410382,127.266612 L232.137523,127.266612 C245.325059,127.266612 255.999888,116.591115 255.999888,103.404247 L255.999888,23.862498 C255.999888,10.6752964 245.325059,0 232.137523,0 Z";

const WOO_LETTERS =
  " M19.3640061,18.4201481 C16.4334946,18.6294847 14.2355942,19.6761007 12.7703719,21.6645976 C11.3051496,23.5484931 10.781875,25.9556632 11.095813,28.6768382 C17.2707741,67.9247058 23.027062,94.4034429 28.3647436,108.113986 C30.4579757,113.137395 32.8651458,115.5451 35.690989,115.335764 C40.086656,115.021425 45.3196694,108.951332 51.4946305,97.1248185 C54.73908,90.4260478 59.7628237,80.3792294 66.5657276,66.9823567 C72.2170797,86.762992 79.9618646,101.625221 89.6956814,111.567705 C92.417057,114.393415 95.2427665,115.649434 97.9634733,115.440098 C100.371178,115.230761 102.254539,113.974742 103.510558,111.672039 C104.557241,109.683676 104.975914,107.380974 104.766578,104.764601 C104.138568,95.2407893 105.080917,81.9489193 107.69729,64.8892584 C110.417997,47.3063898 113.767382,34.6424627 117.849111,27.1069476 C118.686458,25.5370569 119.000128,23.9670994 118.895794,22.0832708 C118.686458,19.6760338 117.639775,17.6875369 115.651411,16.1176463 C113.663048,14.5477557 111.46468,13.8151445 109.057643,14.0244142 C106.022597,14.2337508 103.719895,15.6989731 102.150205,18.6294847 C95.6614396,30.4560654 91.0560348,49.6088916 88.335328,76.1924977 C84.3579328,66.145211 81.0085475,54.3185634 78.3921746,40.3987506 C77.2411578,34.2238564 74.4154483,31.2933449 69.8100434,31.6073497 C66.670329,31.8166194 64.0538892,33.9098515 61.9606572,37.8869122 L39.0401069,81.5302462 C35.2723159,66.3544807 31.7138615,47.8296643 28.4694119,25.9556632 C27.7368007,20.5133802 24.7016209,18.0014749 19.3640061,18.4201481 Z M221.044022,25.9559976 C228.475136,27.5259551 234.022221,31.5030159 237.789611,38.0965832 C241.138996,43.7482697 242.81302,50.5511737 242.81302,58.7146317 C242.81302,69.4943957 240.092314,79.3325464 234.649562,88.3333508 C228.370134,98.7995112 220.206676,104.032257 210.054854,104.032257 C208.275828,104.032257 206.391799,103.82292 204.402767,103.404247 C196.972321,101.834557 191.425236,97.857831 187.657177,91.264063 C184.308461,85.5076413 182.633768,78.6002028 182.633768,70.5410787 C182.633768,59.7612478 185.355144,49.923164 190.797226,41.0270948 C197.181658,30.5610681 205.345116,25.3280548 215.392603,25.3280548 C217.171629,25.3280548 219.055659,25.5373913 221.044022,25.9559976 Z M216.648622,82.5769291 C220.521015,79.1232099 223.137388,73.9947979 224.602744,67.0873594 C225.021417,64.6802562 225.335087,62.0637496 225.335087,59.3425746 C225.335087,56.3074616 224.707078,53.0630121 223.451058,49.8184957 C221.881368,45.7367667 219.788002,43.5389332 217.275963,43.0155917 C213.508574,42.2829805 209.845518,44.3762126 206.391799,49.5045577 C203.566089,53.4816184 201.786394,57.6680157 200.844713,61.9590813 C200.321038,64.3663182 200.111701,66.9830255 200.111701,69.5993984 C200.111701,72.6344445 200.739711,75.8788272 201.99573,79.1232099 C203.566089,83.2049389 205.658786,85.4026386 208.170825,85.9263145 C210.787198,86.4493215 213.612908,85.2983047 216.648622,82.5769291 Z M172.167608,38.0965832 C168.399549,31.5030159 162.74813,27.5259551 155.422019,25.9559976 C153.432987,25.5373913 151.549626,25.3280548 149.769931,25.3280548 C139.723112,25.3280548 131.559654,30.5610681 125.175223,41.0270948 C119.732472,49.923164 117.011765,59.7612478 117.011765,70.5410787 C117.011765,78.6002028 118.686458,85.5076413 122.035174,91.264063 C125.803233,97.857831 131.350318,101.834557 138.780763,103.404247 C140.769126,103.82292 142.653156,104.032257 144.432851,104.032257 C154.584672,104.032257 162.74813,98.7995112 169.027559,88.3333508 C174.47031,79.3325464 177.191017,69.4943957 177.191017,58.7146317 C177.191017,50.5511737 175.516324,43.7482697 172.167608,38.0965832 Z M158.980072,67.0873594 C157.515384,73.9947979 154.898343,79.1232099 151.02595,82.5769291 C147.990904,85.2983047 145.165195,86.4493215 142.548822,85.9263145 C140.036783,85.4026386 137.943417,83.2049389 136.373727,79.1232099 C135.117707,75.8788272 134.489698,72.6344445 134.489698,69.5993984 C134.489698,66.9830255 134.699034,64.3663182 135.22271,61.9590813 C136.16439,57.6680157 137.943417,53.4816184 140.769126,49.5045577 C144.223514,44.3762126 147.88657,42.2829805 151.65396,43.0155917 C154.165999,43.5389332 156.259365,45.7367667 157.829055,49.8184957 C159.085074,53.0630121 159.713084,56.3074616 159.713084,59.3425746 C159.713084,62.0637496 159.503748,64.6802562 158.980072,67.0873594 Z";

/** WooCommerce "Woo" speech bubble logo, drawn inline (no external image). A white bubble sits behind so the letters stay white on dark backgrounds. */
export function WooCommerceLogo({ className = "h-6 w-auto" }: { className?: string }) {
  return (
    <svg viewBox="0 0 256 153" className={className} aria-hidden="true" focusable="false" data-brand-logo="woocommerce">
      <path d={WOO_BUBBLE} fill="#FFFFFF" />
      <path d={WOO_BUBBLE + WOO_LETTERS} fill="#7F54B3" fillRule="evenodd" />
    </svg>
  );
}

type Surface = {
  id: string;
  title: string;
  body: string;
  href: string;
  cta: string;
  external: boolean;
  icon: ReactNode;
};

const iconBox = "flex h-5 w-5 text-kas-400";

const SURFACES: readonly Surface[] = [
  {
    id: "pay-links",
    icon: <Link2 className={iconBox} aria-hidden />,
    title: "Pay Links",
    body: "Shareable hosted checkout links for invoices, chats, and social posts. Send a link, the buyer pays in KAS or stablecoins, and KasGate confirms the payment on-chain automatically.",
    href: STORE_ONBOARDING_PATH,
    cta: "Create a Pay Link",
    external: false,
  },
  {
    id: "in-person-pos",
    icon: <Store className={iconBox} aria-hidden />,
    title: "In-Person POS",
    body: "Register and counter checkout for physical stores. Staff unlock the register with a PIN, ring up a sale, and show a QR charge that confirms instantly on screen.",
    href: "/pos",
    cta: "Open In-Person POS",
    external: false,
  },
  {
    id: "woocommerce",
    icon: <WooCommerceLogo className="h-6 w-auto" />,
    title: "WooCommerce",
    body: "Accept KasGate Pay in your WooCommerce store. Upload and activate the plugin, then open WooCommerce, Settings, Payments, KasGate Pay and enter your merchant API key and webhook secret.",
    href: "/docs/woocommerce",
    cta: "WooCommerce install guide",
    external: false,
  },
  {
    id: "shopify",
    icon: <ShopifyLogo className="h-7 w-7" />,
    title: "Shopify",
    body: "Accept KasGate Pay at Shopify checkout through the payments bridge. The setup guide shows how to run the bridge, connect your merchant API key, and mark orders paid from signed webhooks.",
    href: "/docs/shopify",
    cta: "Shopify setup guide",
    external: false,
  },
];

/** Four ways for merchants to accept KasGate Pay: Pay Links, In-Person POS, WooCommerce and Shopify. */
export function PaySurfaces({ className = "mt-10", merchantHref = STORE_ONBOARDING_PATH }: { className?: string; merchantHref?: string }) {
  return (
    <section aria-labelledby="pay-surfaces-heading" className={"min-w-0 " + className} data-pay-surfaces="">
      <h2 id="pay-surfaces-heading" className="text-lg font-semibold text-zinc-50">
        Four ways to get paid
      </h2>
      <p className="mt-1 max-w-3xl text-sm text-zinc-400">
        Sell online with shareable Pay Links, take payments in person with the POS register, or add KasGate Pay to your WooCommerce or Shopify store.
      </p>
      <div className="mt-4 grid min-w-0 gap-4 md:grid-cols-2">
        {SURFACES.map(({ id, icon, title, body, href: surfaceHref, cta, external }) => {
          const href = id === "pay-links" ? merchantHref : surfaceHref;
          const ctaClass = "btn-secondary mt-5 inline-flex min-h-[44px] items-center justify-center gap-1.5 px-5 py-2.5 sm:self-start";
          return (
            <article key={id} className="card flex min-w-0 flex-col p-5 sm:p-6" data-pay-surface={id}>
              <div className="flex items-center gap-3">
                <span className="flex h-10 min-w-10 flex-none items-center justify-center rounded-lg border border-kas-800 bg-kas-900/30 px-1.5">{icon}</span>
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

type Highlight = { id: string; label: string; href?: string; external?: boolean; logo?: ReactNode };

const HIGHLIGHTS: readonly Highlight[] = [
  { id: "pay-links", label: "Pay Links", href: "/dashboard#dash-pay" },
  { id: "in-person-pos", label: "In-Person POS", href: "/pos" },
  { id: "html-embed", label: "One-line HTML embed (auto.js)", href: "/docs/pay" },
  { id: "woocommerce", label: "WooCommerce", href: "/docs/woocommerce", logo: <WooCommerceLogo className="h-4 w-auto" /> },
  { id: "shopify", label: "Shopify", href: "/docs/shopify", logo: <ShopifyLogo className="h-4 w-4" /> },
  { id: "settlement", label: "Direct KAS and USDC/USDT multi-chain settlement", href: "/pay#pay-stablecoin" },
  { id: "buy-kas", label: "Buy KAS by card" },
  { id: "cash-out", label: "Cash out KAS" },
  { id: "dashboard", label: "Merchant Dashboard", href: STORE_ONBOARDING_PATH },
  { id: "receipts", label: "BIP-340 signed receipts", href: "/docs/pay" },
];

/** Compact KasGate Pay suite strip: every way to accept and settle payments, as small chips. */
export function PaySuiteHighlights({ className = "", heading = "Everything in KasGate Pay", merchantHref = STORE_ONBOARDING_PATH }: { className?: string; heading?: string; merchantHref?: string }) {
  const chip = "inline-flex min-h-[32px] max-w-full items-center gap-1.5 rounded-full border border-zinc-800 bg-zinc-950/60 px-3 py-1 text-xs font-medium text-zinc-300";
  const linkChip = chip + " transition hover:border-kas-700 hover:text-kas-200";
  return (
    <div className={"min-w-0 " + className} data-pay-suite="">
      <p className="text-xs font-semibold uppercase tracking-wide text-kas-300">{heading}</p>
      <ul className="mt-3 flex min-w-0 flex-wrap gap-2">
        {HIGHLIGHTS.map(({ id, label, href: highlightHref, external, logo }) => {
          const href = id === "dashboard" || id === "pay-links" ? merchantHref : highlightHref;
          const inner = (
            <>
              {logo}
              <span className="min-w-0">{label}</span>
            </>
          );
          return (
            <li key={id} className="min-w-0 max-w-full" data-pay-suite-item={id}>
              {!href ? (
                <span className={chip}>{inner}</span>
              ) : external ? (
                <a href={href} target="_blank" rel="noopener noreferrer" className={linkChip}>
                  {inner}
                  <span className="sr-only"> (opens in a new tab)</span>
                </a>
              ) : (
                <Link href={href} className={linkChip}>
                  {inner}
                </Link>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

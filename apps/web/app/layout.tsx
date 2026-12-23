import type { Metadata, Viewport } from "next";
import type { ReactNode } from "react";
import { BetaBanner } from "@/components/beta-banner";
import { SiteFooter, SiteHeader } from "@/components/site-chrome";
import { WalletProvider } from "@/components/wallet-connector-modal";
import { BETA_BANNER_BOOT_SCRIPT } from "@/lib/beta";
import { IS_TESTNET } from "@/lib/config";
import { OG_IMAGE_URL, rootNetworkMetadata } from "@/lib/seo";
import "./globals.css";

const SOCIAL_DESCRIPTION =
  "KasGate Pay: non-custodial $KAS checkout with Direct KAS and USDC/USDT stablecoin settlement. GateKeeper: HTTP 402 pay-per-call APIs on Kaspa.";

export const metadata: Metadata = {
  title: { default: "KasGate — monetize any API with Kaspa", template: "%s · KasGate" },
  description:
    "KasGate Pay: non-custodial $KAS checkout with Direct KAS and USDC/USDT stablecoin settlement. GateKeeper: HTTP 402 pay-per-call APIs on Kaspa.",
  applicationName: "KasGate",
  ...rootNetworkMetadata(),
  icons: {
    icon: [
      { url: "/favicon.ico", sizes: "16x16 32x32 48x48" },
      { url: "/icon-48.png", type: "image/png", sizes: "48x48" },
      { url: "/icon-192.png", type: "image/png", sizes: "192x192" },
      { url: "/icon.svg", type: "image/svg+xml" },
    ],
    shortcut: "/favicon.ico",
    apple: [{ url: "/icon-192.png", sizes: "192x192", type: "image/png" }],
  },
  openGraph: {
    type: "website",
    siteName: "KasGate",
    url: "/",
    title: "KasGate",
    description: SOCIAL_DESCRIPTION,
    images: [{ url: OG_IMAGE_URL, width: 1200, height: 630, alt: "KasGate: pay-per-call APIs on Kaspa" }],
  },
  twitter: {
    card: "summary_large_image",
    title: "KasGate",
    description: SOCIAL_DESCRIPTION,
    images: [OG_IMAGE_URL],
  },
};

export const viewport: Viewport = {
  themeColor: "#09090b",
  colorScheme: "dark",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" className="dark" suppressHydrationWarning>
      <head>{IS_TESTNET ? <script dangerouslySetInnerHTML={{ __html: BETA_BANNER_BOOT_SCRIPT }} /> : null}</head>
      <body className="flex min-h-screen flex-col">
        <WalletProvider>
          {IS_TESTNET ? <BetaBanner /> : null}
          <SiteHeader />
          <main className="flex-1">{children}</main>
          <SiteFooter />
        </WalletProvider>
      </body>
    </html>
  );
}

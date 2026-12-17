/** Site-wide navigation: one source for the header, the mobile menu and the footer, so every page is one or two taps away. */
export interface NavLink {
  href: string;
  label: string;
}

/** Primary links at the top of the mobile menu (every destination in two taps). */
export const PRIMARY_NAV: readonly NavLink[] = [
  { href: "/gatekeeper", label: "GateKeeper" },
  { href: "/pay", label: "KasGate Pay" },
  { href: "/quickstart", label: "Quickstart" },
  { href: "/docs", label: "Docs" },
  { href: "/directory", label: "Directory" },
  { href: "/beta", label: "Beta Guide" },
  { href: "/dashboard", label: "Dashboard" },
];

/** Desktop header, single row: GateKeeper, KasGate Pay, Developers (dropdown), Dashboard. */
export const DESKTOP_NAV_BEFORE: readonly NavLink[] = [
  { href: "/gatekeeper", label: "GateKeeper" },
  { href: "/pay", label: "KasGate Pay" },
];
export const DEVELOPERS_NAV: readonly NavLink[] = [
  { href: "/quickstart", label: "Quickstart" },
  { href: "/quickstart#buyers", label: "Agent Quickstart" },
  { href: "/openapi.json", label: "OpenAPI spec" },
  { href: "/docs", label: "Docs" },
  { href: "/directory", label: "Directory" },
  { href: "/beta", label: "Beta Guide" },
];
export const DESKTOP_NAV_AFTER: readonly NavLink[] = [{ href: "/dashboard", label: "Dashboard" }];

export const FOOTER_GROUPS: readonly { title: string; links: readonly NavLink[] }[] = [
  {
    title: "Product",
    links: [
      { href: "/pay", label: "KasGate Pay" },
      { href: "/gatekeeper", label: "GateKeeper" },
      { href: "/directory", label: "Directory" },
      { href: "/docs/kasrelay", label: "KasRelay" },
      { href: "/beta", label: "Beta" },
    ],
  },
  {
    title: "Developers",
    links: [
      { href: "/quickstart", label: "Quickstart" },
      { href: "/docs", label: "Docs" },
      { href: "/docs/pay", label: "Pay merchant guide" },
      { href: "/docs/zk-receipts", label: "ZK receipts" },
      { href: "/quickstart#buyers", label: "Agent Quickstart" },
      { href: "/openapi.json", label: "OpenAPI spec" },
      { href: "/directory/manifest.json", label: "Directory manifest" },
    ],
  },
  {
    title: "Account",
    links: [
      { href: "/onboarding", label: "Get started" },
      { href: "/login", label: "Sign in" },
      { href: "/dashboard", label: "Dashboard" },
      { href: "/prepaid/refunds", label: "Prepaid refunds" },
    ],
  },
  {
    title: "Legal",
    links: [
      { href: "/legal/terms", label: "Terms of Service" },
      { href: "/legal/privacy", label: "Privacy Policy" },
      { href: "/legal/risk", label: "Risk Disclosure" },
      { href: "/legal/fees", label: "Fee Disclosure" },
      { href: "/legal/acceptable-use", label: "Acceptable Use" },
      { href: "/contact", label: "Contact" },
    ],
  },
];

export const SUPPORT_EMAIL = "support@kasgate.app";
export const LEGAL_EMAIL = "legal@kasgate.app";

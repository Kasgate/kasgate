import { IS_TESTNET } from "./config";

/** Site-wide navigation: one source for the header, the mobile menu and the footer, so every page is one or two taps away. */
export interface NavLink {
  href: string;
  label: string;
  description?: string;
}

export const KASRELAY_NAV: NavLink = { href: "/docs/kasrelay", label: "KasRelay", description: "Reliable Kaspa node access for your apps and agents" };

export const COUNTERPART_ORIGIN = IS_TESTNET ? "https://kasgate.app" : "https://testnet.kasgate.app";
export const NETWORK_SWITCH_LABEL = IS_TESTNET ? "Mainnet" : "Testnet sandbox";

export const SIGN_IN_NAV: NavLink = { href: "/login", label: "Sign in" };
export const DASHBOARD_NAV: NavLink = { href: "/dashboard", label: "Dashboard" };

/** Primary links in the slim mobile menu (no duplicated footer links; auth and network switch render alongside). */
const PRIMARY_NAV_ALL: readonly NavLink[] = [
  { href: "/business", label: "For businesses" },
  { href: "/developers", label: "For developers and AI agents" },
  { href: "/gatekeeper", label: "GateKeeper" },
  { href: "/pay", label: "KasGate Pay" },
  { href: "/directory", label: "Directory" },
  { href: "/merchants", label: "Merchants" },
  { href: "/quickstart", label: "Quickstart" },
  { href: "/docs", label: "Docs" },
  { href: "/beta", label: "Testnet Guide" },
];

/** Desktop header, single row: GateKeeper, KasGate Pay, Directory, Merchants, Developers (dropdown), Sign in / Dashboard. */
export const DESKTOP_NAV_BEFORE: readonly NavLink[] = [
  { href: "/business", label: "For businesses" },
  { href: "/pay", label: "KasGate Pay" },
  { href: "/merchants", label: "Stores" },
];
const DEVELOPERS_NAV_ALL: readonly NavLink[] = [
  { href: "/developers", label: "Developer overview" },
  KASRELAY_NAV,
  { href: "/sell", label: "Sell your API" },
  { href: "/gatekeeper", label: "GateKeeper" },
  { href: "/directory", label: "API Directory" },
  { href: "/quickstart", label: "Quickstart" },
  { href: "/quickstart#buyers", label: "Agent Quickstart" },
  { href: "/docs", label: "Docs" },
  { href: "/openapi.json", label: "OpenAPI spec" },
  { href: "/llms.txt", label: "llms.txt" },
  { href: "/llms-full.txt", label: "llms-full.txt" },
  { href: "/beta", label: "Testnet Guide" },
];
export const DESKTOP_NAV_AFTER: readonly NavLink[] = [DASHBOARD_NAV];

const FOOTER_GROUPS_ALL: readonly { title: string; links: readonly NavLink[] }[] = [
  {
    title: "Product",
    links: [
      { href: "/business", label: "For businesses" },
      { href: "/pay", label: "KasGate Pay" },
      { href: "/gatekeeper", label: "GateKeeper" },
      { href: "/merchants", label: "Merchants" },
      { href: "/directory", label: "Directory" },
      { href: "/docs/kasrelay", label: "KasRelay" },
      { href: "/beta", label: "Testnet" },
      { href: COUNTERPART_ORIGIN, label: NETWORK_SWITCH_LABEL },
    ],
  },
  {
    title: "Developers",
    links: [
      { href: "/developers", label: "For developers and AI agents" },
      { href: "/quickstart", label: "Quickstart" },
      { href: "/docs", label: "Docs" },
      { href: "/docs/pay", label: "Pay merchant guide" },
      { href: "/docs/zk-receipts", label: "ZK receipts" },
      { href: "/quickstart#buyers", label: "Agent Quickstart" },
      { href: "/openapi.json", label: "OpenAPI spec" },
      { href: "/llms-full.txt", label: "Full docs bundle" },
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
      { href: "/about", label: "About" },
      { href: "/contact", label: "Contact" },
    ],
  },
];

export const SUPPORT_EMAIL = "support@kasgate.app";
export const LEGAL_EMAIL = "legal@kasgate.app";

/**
 * /beta is the testnet-10 tester guide. Mainnet is a live service, so its links are dropped from the header,
 * mobile menu and footer on mainnet; testnet-10 keeps them unchanged.
 */
const TESTNET_GUIDE_HREF = "/beta";
function forNetwork(links: readonly NavLink[]): readonly NavLink[] {
  return IS_TESTNET ? links : links.filter((link) => link.href !== TESTNET_GUIDE_HREF);
}

export const PRIMARY_NAV: readonly NavLink[] = forNetwork(PRIMARY_NAV_ALL);
export const DEVELOPERS_NAV: readonly NavLink[] = forNetwork(DEVELOPERS_NAV_ALL);
export const FOOTER_GROUPS: readonly { title: string; links: readonly NavLink[] }[] = FOOTER_GROUPS_ALL.map((group) => ({ ...group, links: forNetwork(group.links) }));

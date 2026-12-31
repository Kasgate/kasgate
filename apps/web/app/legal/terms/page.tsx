import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import Link from "next/link";
import { LegalPage, OperatorDetails } from "@/components/legal-page";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "Terms of Service", description: "The terms for using KasGate, KasGate Pay, GateKeeper and the KasGate website.", path: "/legal/terms" });

export default function TermsPage() {
  return (
    <LegalPage
      current="/legal/terms"
      title="Terms of Service"
      intro={
        <p>
          These Terms govern your use of KasGate: the website, the merchant dashboard, the HTTP 402 gateway and GateKeeper, KasGate Pay checkout, the SDKs and the APIs
          (together, the &quot;Service&quot;). By creating an account, putting an API behind KasGate or paying through a KasGate checkout, you agree to these Terms. If you do not agree, do
          not use the Service.
        </p>
      }
      sections={[
        { id: "operator", title: "Who runs KasGate", body: <OperatorDetails /> },
        {
          id: "service",
          title: "What the Service does",
          body: (
            <>
              <p>
                KasGate is non-custodial payment software for the Kaspa network. It quotes prices, tells buyers exactly what to pay, verifies payments on the Kaspa
                blockchain, forwards paid API calls to the merchant&apos;s server and issues signed receipts. For Direct KAS checkout and pay per call APIs, payments go from the buyer&apos;s wallet directly to the
                merchant&apos;s address (and, where a fee applies, to the KasGate fee address) in the same Kaspa transaction. For stablecoin rails, the buyer sends KAS to the instant swap partner&apos;s one time Kaspa deposit address, and the instant swap partner delivers the USDC or USDT to the merchant.
              </p>
              <p>
                KasGate never holds your funds, never asks for your private keys or seed phrase, and cannot reverse, freeze or recover a Kaspa transaction. KasGate is not a
                bank, exchange, broker, money transmitter or escrow agent.
              </p>
            </>
          ),
        },
        {
          id: "eligibility",
          title: "Eligibility and accounts",
          body: (
            <>
              <p>You must be at least 18 years old and able to enter a binding agreement. You must not use the Service where doing so is against the law that applies to you.</p>
              <p>
                Merchant accounts are tied to a Kaspa wallet you control. You are responsible for your wallet, your API keys and everything done with them. Keep API keys
                secret and rotate them from the dashboard if you think one has leaked.
              </p>
            </>
          ),
        },
        {
          id: "merchants",
          title: "Merchant responsibilities",
          body: (
            <>
              <p>If you sell through KasGate you are the seller. You are responsible for:</p>
              <ul className="list-disc space-y-1 pl-5">
                <li>the goods, services, data or API responses you sell, their quality and delivery;</li>
                <li>your prices, product descriptions, your own refund policy and customer support;</li>
                <li>taxes, accounting and any licences or registrations your business needs;</li>
                <li>following our <Link href="/legal/acceptable-use" className="text-kas-400 hover:underline">Acceptable Use Policy</Link> and the laws that apply to you and your buyers.</li>
              </ul>
              <p>Refunds are made by the merchant from the merchant&apos;s own wallet. KasGate provides refund tools but does not pay refunds itself.</p>
            </>
          ),
        },
        {
          id: "buyers",
          title: "Buyer responsibilities",
          body: (
            <>
              <p>
                Before you sign a payment, check the amount, the address and the fee preview shown at checkout. Kaspa transactions are final: once broadcast, a payment
                cannot be cancelled. Questions about an order, delivery or a refund go to the merchant first.
              </p>
              <p>
                By paying through a KasGate checkout you also accept the <Link href="/legal/risk" className="text-kas-400 hover:underline">Risk &amp; Non-Custodial Disclaimer</Link>.
              </p>
            </>
          ),
        },
        {
          id: "fees",
          title: "Fees",
          body: (
            <p>
              Fees are listed in the <Link href="/legal/fees" className="text-kas-400 hover:underline">Fee Disclosure</Link> and shown in the pre-sign preview before every payment. We
              may change fees for future payments with notice on that page; a change never applies to a payment that has already been quoted.
            </p>
          ),
        },
        {
          id: "third-parties",
          title: "Third-party services",
          body: (
            <p>
              Some features rely on others: the Kaspa network and its miners, wallet software such as KasWare, and, for stablecoin payouts, our swap liquidity partner. Those
              services have their own terms, fees, limits and checks (including identity or anti-money-laundering reviews). KasGate does not control them and is not
              responsible for their availability or decisions.
            </p>
          ),
        },
        {
          id: "beta",
          title: IS_TESTNET ? "Service changes and testnet" : "Service changes",
          body: (
            <p>
              The Service is provided as is. Features may change, pause or be removed, {IS_TESTNET ? "and the testnet-10 site uses test KAS that has no value." : "and Mainnet uses real KAS."} Mainnet features are released
              gradually and may have limits on amounts or volume.
            </p>
          ),
        },
        {
          id: "ip",
          title: "Open source and content",
          body: (
            <p>
              The KasGate source code is published under its open-source licence in the public repository. The KasGate name and logo identify the Service; please do not
              use them in a way that suggests we endorse you. You keep all rights to your own content and API responses.
            </p>
          ),
        },
        {
          id: "warranty",
          title: "No warranty",
          body: (
            <p>
              The Service is provided &quot;as is&quot; and &quot;as available&quot;, without warranties of any kind, to the extent the law allows. We do not promise that the Service will be
              uninterrupted, error-free or fit for a particular purpose.
            </p>
          ),
        },
        {
          id: "liability",
          title: "Limitation of liability",
          body: (
            <p>
              To the extent the law allows, KasGate and its operator are not liable for indirect or consequential losses, lost profits, lost data, losses caused by the
              Kaspa network, wallets, swap providers or other third parties, or losses from transactions you signed. Our total liability for any claim is limited to the
              KasGate fees you paid in the three months before the claim. Nothing in these Terms limits liability that cannot be limited by law.
            </p>
          ),
        },
        {
          id: "termination",
          title: "Suspension and termination",
          body: (
            <p>
              You can stop using the Service at any time. We may suspend or end access for anyone who breaks these Terms or the Acceptable Use Policy, or where the law
              requires it. Because the Service is non-custodial, suspension never touches funds in your wallet.
            </p>
          ),
        },
        {
          id: "law",
          title: "Governing law and disputes",
          body: (
            <p>
              These Terms are governed by the laws of Vietnam, where the operator is based, except where the mandatory consumer law of your country gives you other
              rights. Please contact us first; most issues can be solved by email.
            </p>
          ),
        },
        {
          id: "changes",
          title: "Changes to these Terms",
          body: <p>We may update these Terms. The date at the top shows the latest version. Continuing to use the Service after a change means you accept it.</p>,
        },
      ]}
    />
  );
}

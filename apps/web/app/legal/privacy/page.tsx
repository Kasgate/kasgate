import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import { LegalPage, OperatorDetails } from "@/components/legal-page";
import { EmailOffLink } from "@/components/email-off";
import { LEGAL_EMAIL } from "@/lib/site-nav";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "Privacy Policy", description: "What data KasGate collects, why, how long it is kept, and your choices, including cookies and analytics.", path: "/legal/privacy" });

export default function PrivacyPage() {
  return (
    <LegalPage
      current="/legal/privacy"
      title="Privacy Policy"
      intro={<p>KasGate is built to collect as little personal data as possible. This policy explains what we do collect, why, and the choices you have.</p>}
      sections={[
        { id: "controller", title: "Who is responsible", body: <OperatorDetails /> },
        {
          id: "collect",
          title: "What we collect",
          body: (
            <ul className="list-disc space-y-1 pl-5">
              <li>
                <span className="text-zinc-200">Merchant account data:</span> your Kaspa address and public key, display name, endpoint settings, webhook URLs and hashed API keys.
              </li>
              <li>
                <span className="text-zinc-200">Payment data:</span> amounts, transaction ids, addresses, order and invoice references, line items and receipts. Most of it is also
                public on the Kaspa blockchain.
              </li>
              <li>
                <span className="text-zinc-200">Stablecoin payouts:</span> the payout and refund addresses and the swap order details needed to track the swap with our swap liquidity partner.
              </li>
              <li>
                <span className="text-zinc-200">Technical data:</span> IP address, request time and path, and user agent in server logs, used for security, rate limiting and
                debugging.
              </li>
              <li>
                <span className="text-zinc-200">Messages you send us</span> by email.
              </li>
            </ul>
          ),
        },
        {
          id: "not-collect",
          title: "What we never collect",
          body: <p>We never ask for or store private keys, seed phrases, card numbers or bank details. We do not sell personal data.</p>,
        },
        {
          id: "cookies",
          title: "Cookies, local storage and analytics",
          body: (
            <>
              <ul className="list-disc space-y-1 pl-5">
                <li>
                  <span className="text-zinc-200">Session cookie</span> (strictly necessary): keeps a merchant signed in to the dashboard. Scripts cannot read it, and it expires on its own.
                </li>
                <li>
                  <span className="text-zinc-200">Local storage</span>: remembers small preferences, {IS_TESTNET ? "such as hiding the testnet banner." : "such as dismissed notices."}
                </li>
                <li>
                  <span className="text-zinc-200">Analytics</span>: the website does not use third party analytics, advertising or tracking cookies. The &quot;analytics&quot; in the
                  dashboard are your own sales figures, computed from your payments.
                </li>
              </ul>
              <p>The checkout script (auto.js) on a merchant&apos;s site sets no cookies. The merchant&apos;s own site may use cookies under its own policy.</p>
            </>
          ),
        },
        {
          id: "use",
          title: "How we use data",
          body: (
            <ul className="list-disc space-y-1 pl-5">
              <li>to run the Service: quote prices, verify payments, forward calls, issue receipts and send webhooks;</li>
              <li>to keep the Service secure and prevent abuse, fraud and spam;</li>
              <li>to provide support and tell you about important changes;</li>
              <li>to meet legal obligations.</li>
            </ul>
          ),
        },
        {
          id: "sharing",
          title: "Who we share it with",
          body: (
            <ul className="list-disc space-y-1 pl-5">
              <li>the merchant you pay (order, amount, transaction and receipt details);</li>
              <li>our swap liquidity partner, only for stablecoin payouts, to create and track the swap;</li>
              <li>infrastructure providers that host and protect the Service (servers, DNS and network security);</li>
              <li>authorities, only when the law requires it.</li>
            </ul>
          ),
        },
        {
          id: "blockchain",
          title: "Public blockchain data",
          body: <p>Kaspa transactions are public and permanent. We cannot delete or change data that is recorded on the blockchain.</p>,
        },
        {
          id: "retention",
          title: "How long we keep data",
          body: (
            <p>
              Account and payment records are kept while your account is active and afterwards for as long as accounting and tax rules require. Server logs are kept for a
              short period for security and then deleted.
            </p>
          ),
        },
        {
          id: "rights",
          title: "Your rights",
          body: (
            <p>
              Depending on where you live, you can ask to access, correct, export or delete your personal data, or object to how we use it. Email{" "}
              <EmailOffLink href={"mailto:" + LEGAL_EMAIL} className="text-kas-400 hover:underline">
                {LEGAL_EMAIL}
              </EmailOffLink>{" "}
              and we will reply within 30 days. Merchants can export their own data from the dashboard at any time.
            </p>
          ),
        },
        {
          id: "transfers",
          title: "International transfers and security",
          body: (
            <p>
              The Service is run from Vietnam and its servers may be in other countries. We protect data with encryption in transit, hashed API keys, signed sessions and
              access limited to what is needed to run the Service.
            </p>
          ),
        },
        { id: "changes", title: "Changes", body: <p>We will post any change here and update the date at the top.</p> },
      ]}
    />
  );
}

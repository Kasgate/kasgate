import type { Metadata } from "next";
import { LegalPage } from "@/components/legal-page";
import { EmailOffLink } from "@/components/email-off";
import { LEGAL_EMAIL } from "@/lib/site-nav";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "Acceptable Use Policy", description: "What you may not sell or do with KasGate.", path: "/legal/acceptable-use" });

const PROHIBITED = [
  "Anything illegal where you or your buyers are, or that helps someone break the law.",
  "Drugs, controlled substances and drug paraphernalia; prescription medicine without the required licence.",
  "Weapons, ammunition, explosives and their parts.",
  "Sexual content involving minors, non-consensual content, or any content that exploits people.",
  "Stolen goods or data, counterfeit or pirated goods, and anything that infringes someone else's rights.",
  "Fraud, scams, pyramid or Ponzi schemes, fake investment returns and deceptive offers.",
  "Gambling, lotteries or betting without the required licence.",
  "Money transmission, exchange or custody services offered to the public without the required licence.",
  "Sanctions evasion, or business with people or places under applicable sanctions.",
  "Malware, phishing, hacking services, spam and tools made to attack systems.",
  "Hate, harassment or content that promotes violence or terrorism.",
];

export default function AcceptableUsePage() {
  return (
    <LegalPage
      current="/legal/acceptable-use"
      title="Acceptable Use Policy"
      intro={<p>This policy applies to every merchant, endpoint and checkout on KasGate. It is part of the Terms of Service.</p>}
      sections={[
        {
          id: "prohibited",
          title: "Prohibited goods and services",
          body: (
            <ul className="list-disc space-y-1 pl-5">
              {PROHIBITED.map((p) => (
                <li key={p}>{p}</li>
              ))}
            </ul>
          ),
        },
        {
          id: "service-abuse",
          title: "Abuse of the Service",
          body: (
            <ul className="list-disc space-y-1 pl-5">
              <li>overloading, probing or attacking KasGate or other users, beyond normal use of the published APIs and limits;</li>
              <li>using KasGate to hide where funds come from or go to;</li>
              <li>pretending to be KasGate, another merchant or anyone else.</li>
            </ul>
          ),
        },
        {
          id: "enforcement",
          title: "Enforcement",
          body: (
            <p>
              We may remove endpoints or listings, block checkouts or suspend accounts that break this policy. KasGate is non-custodial, so enforcement never touches funds
              in anyone&apos;s wallet. Swap providers apply their own rules too.
            </p>
          ),
        },
        {
          id: "report",
          title: "Report abuse",
          body: (
            <p>
              Email{" "}
              <EmailOffLink href={"mailto:" + LEGAL_EMAIL} className="text-kas-400 hover:underline">
                {LEGAL_EMAIL}
              </EmailOffLink>{" "}
              with the page or endpoint URL and what you saw.
            </p>
          ),
        },
      ]}
    />
  );
}

import { IS_TESTNET } from "@/lib/config";
import type { Metadata } from "next";
import { LegalPage } from "@/components/legal-page";
import { pageMetadata } from "@/lib/seo";

export const metadata: Metadata = pageMetadata({ title: "Risk & Non Custodial Disclaimer", description: "Risks of paying and getting paid in KAS and stablecoins with KasGate: volatility, final onchain transactions, swaps and service availability.", path: "/legal/risk" });

export default function RiskPage() {
  return (
    <LegalPage
      current="/legal/risk"
      title="Risk & Non Custodial Disclaimer"
      intro={
        <p>
          Paying and getting paid in crypto has risks that card payments do not. Please read this before you pay or accept payments with KasGate. Nothing here is
          financial, investment, legal or tax advice.
        </p>
      }
      sections={[
        {
          id: "non-custodial",
          title: "KasGate is non custodial",
          body: (
            <p>
              For Direct KAS checkout and pay per call APIs, payments go from the buyer&apos;s wallet straight to the merchant on the Kaspa network (and, where a fee applies, to the KasGate fee address). For stablecoin rails, the buyer sends KAS to the instant swap partner&apos;s one time Kaspa deposit address, and the instant swap partner delivers the USDC or USDT to the merchant. KasGate never holds, controls or can move your funds, never asks for
              your private keys or seed phrase, and cannot recover funds sent to a wrong address or lost with a wallet.
            </p>
          ),
        },
        {
          id: "volatility",
          title: "KAS price volatility",
          body: (
            <p>
              The price of KAS can rise or fall sharply, even within minutes. A checkout locks a KAS amount for a short time; after that a new quote is needed. KAS you hold
              or receive may be worth less later. Merchants who want a fixed dollar amount can choose a stablecoin payout.
            </p>
          ),
        },
        {
          id: "irreversible",
          title: "Onchain transactions are final",
          body: (
            <p>
              A Kaspa transaction cannot be cancelled, reversed or charged back once it is broadcast. Always check the amount and address in the transaction preview before you
              sign. Refunds, if any, are made by the merchant under the merchant&apos;s own policy.
            </p>
          ),
        },
        {
          id: "swaps",
          title: "Stablecoin swaps via our swap liquidity partner",
          body: (
            <>
              <p>
                When a merchant is paid in USDC or USDT, the buyer&apos;s KAS is sent to a swap order at our swap liquidity partner, a third party exchange service, which pays the stablecoin to
                the merchant. The swap spread is shown before you pay.
              </p>
              <p>
                The swap liquidity partner may delay, review (including identity and anti money laundering checks), refund or decline a swap. If a swap does not complete, the KAS is
                refunded by the swap liquidity partner to the buyer&apos;s refund address. Stablecoins also carry their own risks, such as the issuer or the network they run on.
              </p>
            </>
          ),
        },
        {
          id: "network",
          title: "Network, wallet and software risks",
          body: (
            <p>
              The Kaspa network, wallets and browser extensions can have outages, bugs or congestion. Network fees are paid to Kaspa miners and are set by your wallet.
              Keep your wallet software up to date and your seed phrase offline.
            </p>
          ),
        },
        {
          id: "beta",
          title: "Service availability",
          body: (
            <>
              <p>
                KasGate may contain bugs, change without notice or be unavailable. {IS_TESTNET ? "On testnet-10, test KAS has no value. On mainnet, start" : "On mainnet, start"} with small
                amounts and use limits that match your risk.
              </p>
              <p>
                KasGate is non custodial: KasGate never holds funds or private keys. It has gone through an internal security review, and an independent third party security audit
                is planned. Start with small amounts.
              </p>
            </>
          ),
        },
        {
          id: "legal",
          title: "Legal and tax",
          body: (
            <p>
              Crypto rules differ by country and change often. You are responsible for knowing whether you may use crypto payments where you live and for reporting and
              paying any taxes. The dashboard exports (CSV and JSON) help with records but are not tax advice.
            </p>
          ),
        },
      ]}
    />
  );
}

import Link from "next/link";

export function PayoutHelpLinks({
  className = "",
  label = "Payout & wallet guides:",
}: {
  className?: string;
  label?: string;
}) {
  return (
    <nav
      aria-label="Payout and wallet help guides"
      data-payout-help-links=""
      className={"flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-zinc-400 " + className}
    >
      <span className="font-medium text-zinc-300">{label}</span>
      <Link href="/docs/pay#seller-faq" className="text-kas-300 underline decoration-kas-500/40 underline-offset-2 hover:text-kas-200">
        Seller FAQ
      </Link>
      <span aria-hidden="true" className="opacity-50">·</span>
      <Link href="/docs/pay#walletless-onboarding" className="text-kas-300 underline decoration-kas-500/40 underline-offset-2 hover:text-kas-200">
        No wallet guide
      </Link>
      <span aria-hidden="true" className="opacity-50">·</span>
      <Link href="/docs/pay#supported-wallets" className="text-kas-300 underline decoration-kas-500/40 underline-offset-2 hover:text-kas-200">
        Supported wallets
      </Link>
    </nav>
  );
}

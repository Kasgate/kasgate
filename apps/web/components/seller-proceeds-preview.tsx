import { SELLER_PREPAID_NOTE, sellerProceedsPreview } from "@/lib/fee-preview";

export function SellerProceedsPreview({
  currency,
  price,
  minOutputSompi,
}: {
  currency: "KAS" | "USD";
  price: string;
  minOutputSompi?: bigint;
}) {
  const preview = currency === "KAS" ? sellerProceedsPreview(price, minOutputSompi) : null;
  let message: string;
  if (currency === "USD") {
    message = "On a direct call, the platform fee is taken from the KAS equivalent at the rate locked when the buyer calls.";
  } else if (preview) {
    message = "On a direct call, you keep " + preview.kept + " KAS after a platform fee of " + preview.fee + " KAS.";
  } else if (price.trim() !== "" && sellerProceedsPreview(price, 0n) !== null) {
    message = "This price does not cover the platform fee for a direct call.";
  } else {
    message = "Enter a price in KAS to see what you keep on a direct call.";
  }
  return (
    <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4 text-sm" data-sell-proceeds="">
      <p className="break-words text-zinc-200" aria-live="polite" data-sell-proceeds-amount="">
        {message}
      </p>
      <p className="mt-2 break-words text-zinc-400" data-sell-prepaid-note="">
        {SELLER_PREPAID_NOTE}
      </p>
    </div>
  );
}

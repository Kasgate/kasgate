import { SELLER_PREPAID_NOTE, sellerProceedsPreview } from "@/lib/fee-preview";
import { parseUsdToMicros } from "@/lib/format";

export function SellerProceedsPreview({
  currency,
  price,
  priceUsd,
  minOutputSompi,
}: {
  currency: "KAS" | "USD";
  price: string;
  priceUsd?: string;
  minOutputSompi?: bigint;
}) {
  const preview = currency === "KAS" ? sellerProceedsPreview(price, minOutputSompi) : null;
  const exact = currency === "KAS" ? sellerProceedsPreview(price, minOutputSompi, "exact") : null;
  const usdExact = currency === "USD" && priceUsd !== undefined && parseUsdToMicros(priceUsd) !== null;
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
      {exact || usdExact ? (
        <p className="mt-2 break-words text-zinc-200" aria-live="polite" data-sell-exact-proceeds="">
          If the buyer pays with the <code className="font-mono">exact</code> scheme, you keep{" "}
          {exact
            ? "the full price of " + exact.kept + " KAS"
            : "the full KAS equivalent of $" + priceUsd!.trim()}{" "}
          with no platform fee.
        </p>
      ) : null}
      <p className="mt-2 break-words text-zinc-400" data-sell-prepaid-note="">
        {SELLER_PREPAID_NOTE}
      </p>
    </div>
  );
}

import { Gift, ShieldCheck } from "lucide-react";

/** Buyer guarantees that are already live: free trials and failed delivery auto credits. */
export function TrustGuarantees({ className = "" }: { className?: string }) {
  return (
    <section aria-labelledby="trust-guarantees-heading" className={"min-w-0 " + className} data-trust-guarantees="">
      <h2 id="trust-guarantees-heading" className="sr-only">
        Buyer guarantees
      </h2>
      <div className="grid min-w-0 gap-3 sm:grid-cols-2">
        <div className="card flex min-w-0 items-start gap-3 border-[#72b9a8]/40 bg-[#72b9a8]/[0.06] p-4 sm:p-5" data-trust-guarantee="free-trial">
          <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-kas-700/70 bg-kas-950/60">
            <Gift className="h-4 w-4 text-kas-300" aria-hidden />
          </span>
          <div className="min-w-0">
            <p className="text-base font-semibold text-zinc-50">Try free with no wallet</p>
            <p className="mt-1 text-sm text-zinc-400">Try supported endpoints with a free trial call before you fund a wallet.</p>
          </div>
        </div>
        <div className="card flex min-w-0 items-start gap-3 border-[#72b9a8]/40 bg-[#72b9a8]/[0.06] p-4 sm:p-5" data-trust-guarantee="failed-delivery">
          <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-kas-700/70 bg-kas-950/60">
            <ShieldCheck className="h-4 w-4 text-kas-300" aria-hidden />
          </span>
          <div className="min-w-0">
            <p className="text-base font-semibold text-zinc-50">Nothing is charged if the service cannot respond</p>
            <p className="mt-1 text-sm text-zinc-400">If you do not receive a successful response, the call is credited back automatically.</p>
          </div>
        </div>
      </div>
    </section>
  );
}

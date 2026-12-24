import { circuitBrokenDetail, disputeLabel, priceSpikeDetail, readDirectoryTrust, reputationLabel, type DirectoryTrustSource } from "@/lib/directory-trust";

/**
 * Pricing abuse resistance signals on a directory card: Price spike, Paused (circuit broken)
 * and a reputation line. Renders nothing when the gateway sends no signals (older responses).
 */
export function DirectoryTrustBadges({ entry }: { entry: DirectoryTrustSource }) {
  const t = readDirectoryTrust(entry);
  if (!t.priceSpikeWarning && !t.circuitBroken && !t.showReputation) return null;
  const spike = t.priceSpikeWarning ? priceSpikeDetail(entry) : null;
  const paused = t.circuitBroken ? circuitBrokenDetail(entry) : null;
  const disputes = disputeLabel(t);

  return (
    <div className="mt-3 min-w-0 break-words" data-directory-trust="">
      {spike !== null || paused !== null ? (
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          {spike !== null ? (
            <span className="badge max-w-full border-amber-800 bg-amber-500/10 text-amber-300" data-directory-badge="price-spike" title={spike}>
              Price spike
            </span>
          ) : null}
          {paused !== null ? (
            <span className="badge max-w-full border-rose-800 bg-rose-500/10 text-rose-300" data-directory-badge="circuit-broken" title={paused}>
              Paused
            </span>
          ) : null}
        </div>
      ) : null}
      {spike !== null ? (
        <p className="mt-1.5 min-w-0 break-words text-xs text-amber-200/80" data-directory-spike-detail="">
          {spike}
        </p>
      ) : null}
      {paused !== null ? (
        <p className="mt-1.5 min-w-0 break-words text-xs text-rose-200/80" data-directory-paused-detail="">
          {paused}
        </p>
      ) : null}
      {t.showReputation ? (
        <p className="mt-1.5 flex min-w-0 flex-wrap gap-x-2 break-words font-mono text-[11px] text-zinc-400" data-directory-reputation="">
          <span>{reputationLabel(t)}</span>
          {disputes !== null ? <span data-directory-disputes="">{disputes}</span> : null}
        </p>
      ) : null}
    </div>
  );
}

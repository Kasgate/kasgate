import type { FeePreviewLine } from "@/lib/fee-preview";

/** The unified 4-line pre-sign fee preview: Call / Order, KasGate Fee, L1 Network Fee and (stablecoin only) Swap Spread. */
export function FeePreview({ lines, title = "Before you sign", footnote }: { lines: readonly FeePreviewLine[]; title?: string; footnote?: string }) {
  return (
    <div className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950 p-4" data-fee-preview="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm font-medium text-zinc-100">{title}</p>
        <span className="badge border-kas-800 bg-kas-900/30 text-kas-300">No hidden fees</span>
      </div>
      <dl className="mt-3 divide-y divide-zinc-800/80">
        {lines.map((line) => (
          <div key={line.key} className="py-2" data-fee-line={line.key}>
            <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5">
              <dt className="text-sm text-zinc-300">{line.label}</dt>
              <dd className="text-right font-mono text-sm font-semibold text-zinc-100">{line.value}</dd>
            </div>
            <dd className="mt-0.5 text-xs text-zinc-500">
              {line.detail ? <span className="font-mono text-zinc-400">{line.detail}</span> : null}
              {line.detail ? " · " : null}
              {line.note}
            </dd>
          </div>
        ))}
      </dl>
      {footnote ? <p className="mt-2 text-xs text-zinc-500">{footnote}</p> : null}
    </div>
  );
}

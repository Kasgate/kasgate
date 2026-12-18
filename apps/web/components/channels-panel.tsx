"use client";

import { ChevronLeft, ChevronRight, Terminal } from "lucide-react";
import { useEffect, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import { buildCloseCommand, channelStatusChip, closableFromLabel, closableLabel, closeByLabel } from "@/lib/channels";
import { GATEWAY_PUBLIC_URL, TESTNET_EXPLORER_URL, IS_TESTNET } from "@/lib/config";
import { shortHash } from "@/lib/format";
import type { ChannelRead } from "@/lib/types";
import { CopyButton } from "./copy-button";
import { KasAmount } from "./kas-amount";
import { ErrorBanner, Spinner } from "./ui";

const PAGE_SIZE = 25;

function TxLink({ label, txId }: { label: string; txId: string | null }) {
  if (!txId) return null;
  return (
    <div className="font-mono text-[11px] text-zinc-500">
      {label}{" "}
      <a href={`${TESTNET_EXPLORER_URL}/transactions/${txId}`} target="_blank" rel="noreferrer" className="text-kas-300 hover:underline" title={txId}>
        {shortHash(txId)}
      </a>
    </div>
  );
}

export function ChannelsPanel({ reloadKey, onUnauthorized }: { reloadKey: number; onUnauthorized: () => void }) {
  const [page, setPage] = useState(0);
  const [rows, setRows] = useState<ChannelRead[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError(null);
    apiFetch<ChannelRead[]>(`/api/channels?limit=${PAGE_SIZE}&offset=${page * PAGE_SIZE}`)
      .then((result) => {
        if (!cancelled) setRows(result);
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        if (e instanceof ApiError && e.status === 401) {
          onUnauthorized();
          return;
        }
        setError(errorMessage(e));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [page, reloadKey, onUnauthorized]);

  return (
    <section className="space-y-3" aria-labelledby="channels-heading">
      <div className="flex flex-wrap items-end justify-between gap-2">
        <div>
          <div className="flex items-center gap-2">
            <h2 id="channels-heading" className="text-lg font-medium text-zinc-100">
              Channels
            </h2>
            <span className="badge border-amber-800 bg-amber-950/50 text-amber-300">{IS_TESTNET ? "Testnet" : "Mainnet Beta"}</span>
          </div>
          <p className="text-xs text-zinc-500">
            Non-custodial payment channels on {IS_TESTNET ? "Testnet-10" : "Kaspa mainnet"}. Amounts are KAS plus exact sompi. The gateway has no USD-at-settlement value for channels, so none is shown.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button type="button" className="btn-secondary px-2 py-1.5" onClick={() => setPage((p) => Math.max(0, p - 1))} disabled={page === 0 || loading} aria-label="Previous channels page">
            <ChevronLeft className="h-4 w-4" aria-hidden />
          </button>
          <span className="font-mono text-xs text-zinc-400">page {page + 1}</span>
          <button type="button" className="btn-secondary px-2 py-1.5" onClick={() => setPage((p) => p + 1)} disabled={rows.length < PAGE_SIZE || loading} aria-label="Next channels page">
            <ChevronRight className="h-4 w-4" aria-hidden />
          </button>
        </div>
      </div>
      <ErrorBanner message={error} />
      <div className="card overflow-x-auto">
        <table className="w-full min-w-[1100px]">
          <thead>
            <tr className="border-b border-zinc-800">
              <th className="th">Channel</th>
              <th className="th">Status</th>
              <th className="th text-right">Capacity</th>
              <th className="th text-right">Settled</th>
              <th className="th text-right">Close fee</th>
              <th className="th">Closable</th>
              <th className="th">Close by</th>
              <th className="th">Refund after</th>
              <th className="th">Transactions</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-zinc-800/70">
            {rows.map((row) => {
              const chip = channelStatusChip(row.status);
              const command = row.status === "open" ? buildCloseCommand(row.channel_id, GATEWAY_PUBLIC_URL) : null;
              return (
                <tr key={row.channel_id} className="align-top hover:bg-zinc-900/60">
                  <td className="td">
                    <div className="font-mono text-xs text-zinc-300">{row.slug}</div>
                    <div className="font-mono text-[11px] text-zinc-600" title={row.channel_id}>
                      {shortHash(row.channel_id, 8, 4)} · seq {row.last_sequence}
                    </div>
                  </td>
                  <td className="td">
                    <span className={`badge ${chip.tone}`}>{chip.label}</span>
                  </td>
                  <td className="td">
                    <KasAmount sompi={row.capacity_sompi} />
                  </td>
                  <td className="td">
                    <KasAmount sompi={row.last_settled_sompi} tone="text-kas-300" />
                  </td>
                  <td className="td">
                    <KasAmount sompi={row.close_fee_sompi} tone="text-amber-300" />
                  </td>
                  <td className="td text-xs text-zinc-300">
                    <div>{closableLabel(row.status, row.closable)}</div>
                    <div className="text-[11px] text-zinc-500">{closableFromLabel(row.min_closable_settled_sompi)}</div>
                  </td>
                  <td className="td font-mono text-xs text-zinc-300">{closeByLabel(row.status, row.close_by_daa, row.close_by_approx_at)}</td>
                  <td className="td font-mono text-xs text-zinc-300">DAA {row.refund_after_daa.toLocaleString("en-US")}</td>
                  <td className="td">
                    <TxLink label="funding" txId={row.funding_tx_id} />
                    <TxLink label="close" txId={row.close_tx_id} />
                    <details className="mt-1 text-[11px] text-zinc-500">
                      <summary className="cursor-pointer select-none hover:text-zinc-300">Script details</summary>
                      <dl className="mt-1 max-w-[220px] space-y-1 font-mono">
                        <div><dt className="text-zinc-600">merchant_pubkey</dt><dd className="break-all text-zinc-400">{row.merchant_pubkey}</dd></div>
                        <div><dt className="text-zinc-600">script_public_key</dt><dd className="break-all text-zinc-400">{row.script_public_key}</dd></div>
                      </dl>
                    </details>
                    {command ? (
                      <div className="mt-2 space-y-1">
                        <CopyButton value={command} label="Copy close command" />
                        <p className="max-w-[220px] text-[11px] text-zinc-500">
                          <Terminal className="mr-1 inline h-3 w-3" aria-hidden />
                          Run it where your key file lives. The key stays on your machine and broadcasting the close is your action.
                        </p>
                      </div>
                    ) : null}
                  </td>
                </tr>
              );
            })}
            {!loading && rows.length === 0 && !error ? (
              <tr>
                <td colSpan={9} className="td py-8 text-center text-zinc-500">
                  No channels yet. They appear here when a buyer opens a payment channel to one of your endpoints{IS_TESTNET ? " on Testnet-10" : ""}.
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
        {loading ? (
          <div className="border-t border-zinc-800 px-4 py-3">
            <Spinner label="Loading channels…" />
          </div>
        ) : null}
      </div>
    </section>
  );
}

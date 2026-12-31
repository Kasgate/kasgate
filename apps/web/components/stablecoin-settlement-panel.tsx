"use client";

import { ArrowRightLeft, RefreshCw, Search } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { isValidSessionId, kaspaPayPrefix, KUSDT_TILE } from "@/lib/kasgate-pay";
import { NETWORK_LABEL, IS_TESTNET } from "@/lib/config";
import {
  BETA_CAPS,
  COMING_SOON_CHECKOUT_RAILS,
  SELECTABLE_CHECKOUT_RAILS,
  checkoutCapError,
  getCheckoutRail,
  isValidSettlementId,
  parseStablecoinConfig,
  parseStablecoinQuote,
  parseStablecoinSettlement,
  feeRuleText,
  REFUND_ADDRESS_HELP,
  stablecoinErrorMessage,
  swapProviderLabel,
  STABLECOIN_USD_RE,
  TERMINAL_SWAP_STATUSES,
  twoOutputBreakdown,
  validateBuyerRefundAddress,
  validatePayoutAddress,
  type CheckoutRailId,
  type StablecoinConfig,
  type StablecoinQuote,
  type StablecoinSettlement,
} from "@/lib/kasgate-pay-stablecoin";
import { FeePreview } from "./fee-preview";
import { buildPayFeePreview } from "@/lib/fee-preview";
import { BetaCapsNotice, SettlementHashes, SwapLifecycle, TwoOutputBreakdownView } from "./stablecoin-views";
import { ErrorBanner } from "./ui";

class StableError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

/** Same-origin fetch of /api/pay/stablecoin/* (merchant session cookie); errors keep the gateway's stable code. */
async function stableFetch(path: string, init: { method?: string; body?: unknown } = {}): Promise<unknown> {
  let response: Response;
  try {
    response = await fetch(path, {
      method: init.method ?? "GET",
      headers: init.body !== undefined ? { "Content-Type": "application/json" } : undefined,
      body: init.body !== undefined ? JSON.stringify(init.body) : undefined,
      credentials: "same-origin",
      cache: "no-store",
    });
  } catch {
    throw new StableError("Network error — check your connection and try again.", 0);
  }
  const text = await response.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = null;
  }
  if (!response.ok) {
    // Handles {error: message, code} (KasGate proxy) and {error: code, message} (raw gateway); never shows a raw code.
    throw new StableError(stablecoinErrorMessage(data, response.status), response.status);
  }
  return data;
}

async function syncQuiet(id: string): Promise<StablecoinSettlement | null> {
  try {
    const data = await stableFetch("/api/pay/stablecoin/settlements/" + encodeURIComponent(id) + "/sync", { method: "POST" });
    const parsed = parseStablecoinSettlement(data);
    return parsed && parsed.id === id ? parsed : null;
  } catch {
    return null;
  }
}

const POLL_MS = 4000;

/** Dashboard: open, pay and track a non-custodial stablecoin settlement of a pending Pay order (TN10). */
export function StablecoinSettlementPanel({ onUnauthorized }: { onUnauthorized: () => void }) {
  const [config, setConfig] = useState<StablecoinConfig | null>(null);
  const [configError, setConfigError] = useState<string | null>(null);
  const [rail, setRail] = useState<CheckoutRailId>("base:usdc");
  const [sessionId, setSessionId] = useState("");
  const [amountUsd, setAmountUsd] = useState("");
  const [payout, setPayout] = useState("");
  const [refund, setRefund] = useState("");
  const [quote, setQuote] = useState<StablecoinQuote | null>(null);
  const [settlement, setSettlement] = useState<StablecoinSettlement | null>(null);
  const [txid, setTxid] = useState("");
  const [inspectId, setInspectId] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [touched, setTouched] = useState(false);
  const settlementRef = useRef<StablecoinSettlement | null>(null);
  settlementRef.current = settlement;

  const handle = useCallback(
    (err: unknown) => {
      if (err instanceof StableError && err.status === 401) {
        onUnauthorized();
        return;
      }
      setError(err instanceof Error ? err.message : "Something went wrong.");
    },
    [onUnauthorized],
  );

  useEffect(() => {
    let cancelled = false;
    stableFetch("/api/pay/stablecoin/config")
      .then((data) => {
        if (cancelled) return;
        const parsed = parseStablecoinConfig(data);
        if (parsed) setConfig(parsed);
        else setConfigError("The stablecoin configuration could not be read.");
      })
      .catch((err: unknown) => {
        if (!cancelled) setConfigError(err instanceof Error ? err.message : "Stablecoin settlement is unavailable.");
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const caps = config?.caps ?? BETA_CAPS;
  const railInfo = getCheckoutRail(rail);
  const stableRail = rail !== "direct:kas" ? rail : null;
  const payoutCheck = stableRail ? validatePayoutAddress(stableRail, payout.trim()) : null;
  const refundCheck = validateBuyerRefundAddress(refund, { treasuryAddress: quote?.treasury_address ?? settlement?.treasury_address ?? null });
  const amountError = amountUsd ? (STABLECOIN_USD_RE.test(amountUsd) ? checkoutCapError(amountUsd, caps) : "Enter a USD amount such as 49.99.") : "Enter the order's USD amount.";
  const sessionOk = isValidSessionId(sessionId.trim());
  const terminal = settlement ? TERMINAL_SWAP_STATUSES.includes(settlement.status) : true;
  const bound = Boolean(settlement?.buyer_kas_txid);
  const settlementId = settlement?.id ?? null;

  const settle = useCallback((next: StablecoinSettlement) => {
    setSettlement(next);
    setInspectId(next.id);
  }, []);

  async function previewQuote() {
    if (!stableRail || amountError) return;
    setBusy("quote");
    setError(null);
    try {
      const data = await stableFetch("/api/pay/stablecoin/quote", { method: "POST", body: { settlement_rail: stableRail, merchant_payout_usd: amountUsd } });
      const parsed = parseStablecoinQuote(data);
      if (!parsed) throw new StableError("The quote did not pass validation, so it is not shown.", 502);
      setQuote(parsed);
    } catch (err) {
      handle(err);
    } finally {
      setBusy(null);
    }
  }

  async function openSettlement() {
    setTouched(true);
    if (!stableRail || !sessionOk || !payoutCheck?.ok || !refundCheck.ok) return;
    setBusy("open");
    setError(null);
    try {
      const data = await stableFetch("/api/pay/stablecoin/settlements", {
        method: "POST",
        body: { session_id: sessionId.trim(), settlement_rail: stableRail, merchant_payout_address: payoutCheck.value, buyer_refund_address: refundCheck.value },
      });
      const parsed = parseStablecoinSettlement(data);
      if (!parsed) throw new StableError("The settlement did not pass validation, so it is not shown.", 502);
      settle(parsed);
    } catch (err) {
      handle(err);
    } finally {
      setBusy(null);
    }
  }

  async function submitPayment() {
    const current = settlementRef.current;
    if (!current || !/^[0-9a-fA-F]{64}$/.test(txid.trim())) return;
    setBusy("pay");
    setError(null);
    try {
      const data = await stableFetch("/api/pay/stablecoin/settlements/" + encodeURIComponent(current.id) + "/payment", {
        method: "POST",
        body: { buyer_kas_txid: txid.trim().toLowerCase() },
      });
      const parsed = parseStablecoinSettlement(data);
      if (!parsed || parsed.id !== current.id) throw new StableError("The settlement did not pass validation.", 502);
      settle(parsed);
    } catch (err) {
      handle(err);
    } finally {
      setBusy(null);
    }
  }

  async function refresh(id: string, mode: "read" | "sync") {
    if (!isValidSettlementId(id)) {
      setError("A settlement id is a UUID (8-4-4-4-12 hex).");
      return;
    }
    setBusy(mode);
    setError(null);
    try {
      const path = "/api/pay/stablecoin/settlements/" + encodeURIComponent(id) + (mode === "sync" ? "/sync" : "");
      const data = await stableFetch(path, mode === "sync" ? { method: "POST" } : {});
      const parsed = parseStablecoinSettlement(data);
      if (!parsed || parsed.id !== id) throw new StableError("The settlement did not pass validation.", 502);
      settle(parsed);
    } catch (err) {
      // A failed lookup must not leave the previous settlement on screen (or keep "Open settlement" disabled behind it).
      if (mode === "read" || settlementRef.current?.id !== id) {
        setSettlement(null);
        setTxid("");
      }
      handle(err);
    } finally {
      setBusy(null);
    }
  }

  // Once the buyer's txid is bound, keep syncing with the provider until the settlement reaches a terminal state.
  useEffect(() => {
    if (!settlementId || terminal || !bound) return;
    const timer = window.setInterval(() => {
      void syncQuiet(settlementId).then((next) => {
        if (next && settlementRef.current?.id === next.id) setSettlement(next);
      });
    }, POLL_MS);
    return () => window.clearInterval(timer);
  }, [settlementId, terminal, bound]);

  const breakdown = useMemo(() => {
    const source = settlement ?? quote;
    if (!source) return null;
    return twoOutputBreakdown(source.swap_input_sompi, source.protocol_fee_sompi, source.total_buyer_sompi, config?.platform_fee_bps, config?.platform_fee_min_sompi);
  }, [settlement, quote, config]);

  return (
    <section className="card min-w-0 p-4 sm:p-6" aria-labelledby="stablecoin-settlement" data-stablecoin-panel="">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 id="stablecoin-settlement" className="flex items-center gap-2 text-lg font-semibold text-zinc-50">
            <ArrowRightLeft className="h-5 w-5 text-kas-400" aria-hidden />
            Stablecoin settlement
          </h2>
          <p className="mt-1 text-sm text-zinc-400">
            Settle a pending KasGate Pay order in USDC on Base. Non-custodial: the buyer sends one {NETWORK_LABEL} transaction (two outputs, or one when no KasGate fee applies) and you receive the exact invoice amount.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <span className="badge border-amber-700 bg-amber-950/60 font-mono text-amber-200">{IS_TESTNET ? "Testnet-10" : "Mainnet"}</span>
          <span className="badge border-zinc-700 bg-zinc-900 font-mono text-zinc-300" data-provider-mode="">
            {config ? (config.provider_mode === "mock" ? "MockSwapProvider" : "Live provider") : "Provider: …"}
          </span>
        </div>
      </div>

      <BetaCapsNotice caps={caps} className="mt-4" />
      {configError ? <p className="mt-2 text-xs text-zinc-500">{configError}</p> : null}
      {config && !config.enabled ? <p className="mt-2 text-xs text-amber-300">Stablecoin settlement is not enabled on this gateway yet.</p> : null}

      <div className="mt-4 grid grid-cols-1 gap-2 sm:grid-cols-2" role="radiogroup" aria-label="Settlement rail">
        {SELECTABLE_CHECKOUT_RAILS.map((r) => {
          const active = r.id === rail;
          const enabled = r.id === "direct:kas" || !config || config.rails.includes(r.id);
          return (
            <button
              key={r.id}
              type="button"
              role="radio"
              aria-checked={active}
              disabled={!enabled}
              data-rail={r.id}
              onClick={() => {
                setRail(r.id);
                setQuote(null);
                setPayout("");
              }}
              className={
                "min-w-0 rounded-lg border px-3 py-2 text-left text-sm transition disabled:opacity-50 " +
                (active ? "border-kas-500 bg-kas-900/30 text-zinc-50" : "border-zinc-800 bg-zinc-950/60 text-zinc-300 hover:border-zinc-600")
              }
            >
              <span className="block font-medium">{r.label}</span>
              <span className="block truncate text-xs text-zinc-500">{r.stablecoin ? "Merchant receives " + r.asset + " · " + r.chain : "Standard KAS checkout"}</span>
            </button>
          );
        })}
        {COMING_SOON_CHECKOUT_RAILS.map((r) => (
          <button
            key={r.id}
            type="button"
            role="radio"
            aria-checked={false}
            aria-disabled="true"
            disabled
            data-rail={r.id}
            data-rail-status="coming_soon"
            title={r.label + ": Coming soon"}
            className="min-w-0 cursor-not-allowed rounded-lg border border-dashed border-zinc-800 bg-zinc-950/40 px-3 py-2 text-left text-sm text-zinc-400 disabled:opacity-60"
          >
            <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="font-medium">{r.label}</span>
              <span className="rounded-full border border-amber-700/70 bg-amber-950/50 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-amber-200">Coming soon</span>
            </span>
            <span className="block text-xs text-zinc-500">{"Merchant receives " + r.asset + " · " + r.chain}</span>
          </button>
        ))}
        {KUSDT_TILE.enabled ? (
        <button
          type="button"
          role="radio"
          aria-checked={false}
          aria-disabled={KUSDT_TILE.disabled ? true : undefined}
          disabled={KUSDT_TILE.disabled}
          data-rail={KUSDT_TILE.id}
          data-rail-status={KUSDT_TILE.enabled ? "experimental" : "coming_soon"}
          title={KUSDT_TILE.title + ". " + KUSDT_TILE.sub}
          className={
            "min-w-0 rounded-lg border px-3 py-2 text-left text-sm sm:col-span-2 " +
            (KUSDT_TILE.disabled ? "cursor-not-allowed border-dashed border-zinc-800 bg-zinc-950/40 text-zinc-400 disabled:opacity-60" : "cursor-default border-zinc-700 bg-zinc-950/60 text-zinc-300")
          }
        >
          <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className="font-medium">{KUSDT_TILE.label}</span>
            <span className="rounded-full border border-amber-700/70 bg-amber-950/50 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-amber-200">{KUSDT_TILE.status}</span>
          </span>
          <span className="block text-xs text-zinc-500">{KUSDT_TILE.sub}</span>
        </button>
        ) : null}
      </div>
      {KUSDT_TILE.enabled ? (
        <p className="mt-2 text-xs text-zinc-500" data-kusdt-note="">
          Direct kUSDT settles straight to your own kaspatest: address on Kaspa Testnet 10, with no swap. Buyers pay it from the checkout, so it is not opened from this swap panel.
        </p>
      ) : null}
      <p className="mt-2 text-xs text-zinc-500" data-coming-soon-note="">
        Direct KAS, USDC on Base, USDT on Base, USDT on BNB Smart Chain, and USDT on Solana are live on mainnet.
      </p>

      {!stableRail ? (
        <p className="mt-4 rounded-lg border border-zinc-800 bg-zinc-950/60 p-3 text-sm text-zinc-400" data-direct-kas-note="">
          Direct KAS orders settle through the standard checkout (Pay operations above): the buyer pays KAS to your own address, with no swap and no second output.
        </p>
      ) : (
        <div className="mt-4 grid min-w-0 gap-4 lg:grid-cols-2">
          <div className="min-w-0 space-y-3">
            <label className="block text-sm" htmlFor="sc-session">
              <span className="text-zinc-300">Pending Pay order (session id)</span>
              <input id="sc-session" className="input mt-1 font-mono text-xs" placeholder="pay_…" value={sessionId} onChange={(e) => setSessionId(e.target.value)} autoComplete="off" spellCheck={false} />
              {touched && !sessionOk ? <span className="mt-1 block text-xs text-red-300">Use the order&apos;s pay_ session id (Pay operations lists them).</span> : null}
            </label>
            <label className="block text-sm" htmlFor="sc-amount">
              <span className="text-zinc-300">Order amount (USD, for the quote preview)</span>
              <input id="sc-amount" className="input mt-1 font-mono text-xs" inputMode="decimal" placeholder="49.99" value={amountUsd} onChange={(e) => setAmountUsd(e.target.value.trim())} autoComplete="off" />
              {amountUsd && amountError ? <span className="mt-1 block text-xs text-red-300">{amountError}</span> : null}
            </label>
            <label className="block text-sm" htmlFor="sc-payout">
              <span className="text-zinc-300">Your payout address ({railInfo.label})</span>
              <input id="sc-payout" className="input mt-1 font-mono text-xs" placeholder={railInfo.payoutHint} value={payout} onChange={(e) => setPayout(e.target.value)} autoComplete="off" spellCheck={false} />
              {(touched || payout) && payoutCheck && !payoutCheck.ok ? <span className="mt-1 block text-xs text-red-300">{payoutCheck.error}</span> : null}
            </label>
            <label className="block text-sm" htmlFor="sc-refund">
              <span className="text-zinc-300">Buyer refund address (buyer-owned Kaspa address)</span>
              <input
                id="sc-refund"
                className="input mt-1 font-mono text-xs"
                placeholder={kaspaPayPrefix() + "…"}
                value={refund}
                onChange={(e) => setRefund(e.target.value)}
                aria-invalid={(touched || Boolean(refund)) && !refundCheck.ok}
                aria-describedby="sc-refund-help"
                autoComplete="off"
                spellCheck={false}
              />
              <span id="sc-refund-help" className="mt-1 block text-xs text-zinc-500">
                {REFUND_ADDRESS_HELP}
              </span>
              {(touched || refund) && !refundCheck.ok ? (
                <span className="mt-1 block text-xs text-red-300" data-refund-error="">
                  {refundCheck.error}
                </span>
              ) : null}
            </label>
            <div className="flex flex-wrap gap-2">
              <button type="button" className="btn-secondary" disabled={busy !== null || Boolean(amountError)} onClick={() => void previewQuote()} data-action="quote">
                {busy === "quote" ? "Quoting…" : "Preview quote"}
              </button>
              <button type="button" className="btn-primary" disabled={busy !== null || (Boolean(settlement) && !terminal)} onClick={() => void openSettlement()} data-action="open">
                {busy === "open" ? "Opening…" : "Open settlement"}
              </button>
            </div>
          </div>
          <div className="min-w-0 space-y-3">
            {breakdown ? (
              <>
              <TwoOutputBreakdownView
                breakdown={breakdown}
                depositAddress={settlement?.swap_deposit_address ?? null}
                treasuryAddress={settlement?.treasury_address ?? quote?.treasury_address ?? null}
                merchantPayoutUsd={settlement?.merchant_payout_usd ?? quote?.merchant_payout_usd ?? amountUsd}
                asset={settlement ? getCheckoutRail(settlement.rail).asset : railInfo.asset}
                feeBps={config?.platform_fee_bps}
                feeMinSompi={config?.platform_fee_min_sompi}
                spreadBps={quote?.spread_bps ?? settlement?.spread_bps ?? undefined}
              />
              <FeePreview
                lines={buildPayFeePreview({
                  amountUsd: settlement?.merchant_payout_usd ?? quote?.merchant_payout_usd ?? amountUsd,
                  orderSompi: breakdown.swapInputSompi,
                  feeBps: config?.platform_fee_bps,
                  swapSpreadBps: quote?.spread_bps ?? settlement?.spread_bps ?? null,
                })}
              />
              </>
            ) : (
              <p className="rounded-lg border border-dashed border-zinc-800 p-4 text-sm text-zinc-500">
                Preview a quote or open a settlement to see what the buyer pays: Output 1 to the swap provider&apos;s deposit address and Output 2, the protocol fee {feeRuleText(config?.platform_fee_bps, config?.platform_fee_min_sompi)}, to the KasGate treasury.
              </p>
            )}
          </div>
        </div>
      )}

      <ErrorBanner message={error} />

      <div className="mt-6 border-t border-zinc-800 pt-4">
        <h3 className="text-sm font-semibold text-zinc-100">Settlement inspector</h3>
        <div className="mt-2 flex flex-col gap-2 sm:flex-row">
          <input
            className="input min-w-0 flex-1 font-mono text-xs"
            placeholder="Settlement id (UUID)"
            aria-label="Settlement id"
            value={inspectId}
            onChange={(e) => setInspectId(e.target.value.trim())}
            autoComplete="off"
            spellCheck={false}
          />
          <div className="flex gap-2">
            <button type="button" className="btn-secondary" disabled={busy !== null || !inspectId} onClick={() => void refresh(inspectId, "read")} data-action="inspect">
              <Search className="h-4 w-4" aria-hidden />
              Look up
            </button>
            <button type="button" className="btn-secondary" disabled={busy !== null || !settlement} onClick={() => settlement && void refresh(settlement.id, "sync")} data-action="sync">
              <RefreshCw className={"h-4 w-4" + (busy === "sync" ? " animate-spin" : "")} aria-hidden />
              Sync
            </button>
          </div>
        </div>

        {settlement ? (
          <div className="mt-4 min-w-0 space-y-4" data-settlement-view={settlement.id}>
            <div className="flex flex-wrap items-center gap-2 text-xs text-zinc-400">
              <span className="break-all font-mono text-zinc-300">{settlement.id}</span>
              <span>· {getCheckoutRail(settlement.rail).label}</span>
              <span>· {swapProviderLabel(settlement.provider)}</span>
              <span>{"· $" + settlement.merchant_payout_usd}</span>
            </div>
            <SwapLifecycle status={settlement.status} providerStatus={settlement.provider_status} errorMessage={settlement.error_message} />
            {!bound && !terminal ? (
              <div className="flex flex-col gap-2 sm:flex-row">
                <input
                  className="input min-w-0 flex-1 font-mono text-xs"
                  placeholder={IS_TESTNET ? "Buyer's 64-hex TN10 txid" : "Buyer's 64-hex Kaspa txid"}
                  aria-label="Buyer KAS txid"
                  value={txid}
                  onChange={(e) => setTxid(e.target.value.trim())}
                  autoComplete="off"
                  spellCheck={false}
                />
                <button type="button" className="btn-primary" disabled={busy !== null || !/^[0-9a-fA-F]{64}$/.test(txid)} onClick={() => void submitPayment()} data-action="pay">
                  {busy === "pay" ? "Verifying…" : "Bind buyer txid"}
                </button>
              </div>
            ) : null}
            <SettlementHashes settlement={settlement} />
          </div>
        ) : null}
      </div>
    </section>
  );
}

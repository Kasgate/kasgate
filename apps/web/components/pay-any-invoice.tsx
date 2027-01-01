"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { CopyButton } from "@/components/copy-button";
import { QrCode } from "@/components/qr-code";
import { ADDRESS_PREFIX, GATEWAY_PUBLIC_URL } from "@/lib/config";
import { buildKaspaExplorerUrl, buildPayoutExplorerUrl } from "@/lib/buyer-receipt";
import { buildKaspaQrUri } from "@/lib/kaspa-qr";
import {
  DELAYED_NOTICE,
  DELIVERY_NOTICE,
  INCLUDED_COSTS_NOTICE,
  INVOICE_SWAPS_API_PATH,
  KASPA_FEE_NOTICE,
  NO_KASGATE_FEE_NOTICE,
  NOT_AVAILABLE_BODY,
  NOT_AVAILABLE_TITLE,
  OUTREACH_OPT_IN_LABEL,
  PARTNER_DISCLOSURE,
  REFUND_ADDRESS_WARNING,
  REFUND_NOTICE,
  REFUND_VERIFIED_NOTICE,
  REVIEW_NOTICE,
  SIMULATED_LABEL,
  SIMULATED_NOTICE,
  TEST_SCENARIOS,
  TRACKING_STORAGE_KEY,
  WRONG_ADDRESS_NOTICE,
  buildPaymentRequest,
  buildQuoteRequest,
  defaultInvoiceExpiryInput,
  errorText,
  expiryText,
  feePreviewLines,
  invoiceLimitsText,
  isTerminalStatus,
  localInputToIso,
  normalizeStoreDomain,
  pageAvailability,
  parseInvoicePayment,
  parseInvoiceQuote,
  parseInvoiceSwapConfig,
  parseInvoiceUri,
  parseTrackingHandle,
  railLabel,
  randomHex,
  secondsUntil,
  statusLabel,
  type InvoicePayment,
  type InvoiceQuote,
  type InvoiceSwapConfig,
  type TrackingHandle,
} from "@/lib/pay-any-invoice";

const API = GATEWAY_PUBLIC_URL + INVOICE_SWAPS_API_PATH;

type LoadState = "loading" | "ready" | "unavailable";

async function readJson(res: Response): Promise<unknown> {
  try {
    return await res.json();
  } catch {
    return null;
  }
}

export function SimulatedBadge() {
  return (
    <span
      className="badge border-amber-800 bg-amber-950/50 font-mono text-amber-300"
      data-testid="pay-any-invoice-simulated"
    >
      {SIMULATED_LABEL}
    </span>
  );
}

export function UnavailableState() {
  return (
    <section className="card p-6" data-testid="pay-any-invoice-unavailable">
      <h1 className="text-2xl font-bold tracking-tight text-zinc-50">{NOT_AVAILABLE_TITLE}</h1>
      <p className="mt-3 text-zinc-400">{NOT_AVAILABLE_BODY}</p>
    </section>
  );
}

export function FeePreview({
  quote,
}: {
  quote: { output_amount: string; asset: string; chain: string; total_buyer_kas: string; spread_bps: number };
}) {
  const lines = feePreviewLines(quote);
  return (
    <dl className="divide-y divide-zinc-800 rounded-lg border border-zinc-800" data-testid="pay-any-invoice-fee-preview">
      {lines.map((line) => (
        <div key={line.label} className="px-4 py-3" data-fee-line={line.label}>
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <dt className="text-sm text-zinc-400">{line.label}</dt>
            <dd className="break-all text-sm font-medium text-zinc-100">{line.value}</dd>
          </div>
          {line.note ? <p className="mt-2 text-xs leading-relaxed text-zinc-500">{line.note}</p> : null}
        </div>
      ))}
    </dl>
  );
}

export function OutreachOptIn({
  checked,
  domain,
  onChecked,
  onDomain,
}: {
  checked: boolean;
  domain: string;
  onChecked: (v: boolean) => void;
  onDomain: (v: string) => void;
}) {
  return (
    <div className="rounded-lg border border-zinc-800 p-4">
      <label className="flex items-start gap-3 text-sm text-zinc-300">
        <input
          type="checkbox"
          className="mt-1 h-4 w-4"
          checked={checked}
          onChange={(e) => onChecked(e.target.checked)}
          data-testid="pay-any-invoice-opt-in"
        />
        <span>{OUTREACH_OPT_IN_LABEL}</span>
      </label>
      {checked ? (
        <label className="mt-3 block text-sm text-zinc-400">
          Store website domain
          <input
            type="text"
            inputMode="url"
            autoComplete="off"
            className="mt-1 w-full rounded-md border border-zinc-700 bg-zinc-900 px-3 py-2 text-zinc-100"
            placeholder="shop.example.com"
            value={domain}
            onChange={(e) => onDomain(e.target.value)}
            data-testid="pay-any-invoice-store-domain"
          />
          <span className="mt-1 block text-xs text-zinc-500">
            Only the public domain is shared, and only after the store receives the payment.
          </span>
        </label>
      ) : null}
    </div>
  );
}

export function ExpiryCountdown({
  sendExpiresAt,
  quoteExpiresAt,
  nowMs,
}: {
  sendExpiresAt: string;
  quoteExpiresAt: string;
  nowMs: number;
}) {
  const sendLeft = secondsUntil(sendExpiresAt, nowMs);
  const quoteLeft = secondsUntil(quoteExpiresAt, nowMs);
  return (
    <p
      className={"text-sm " + (sendLeft > 0 ? "text-zinc-300" : "text-amber-300")}
      role="timer"
      aria-live="off"
      data-testid="pay-any-invoice-countdown"
    >
      {expiryText(sendLeft, quoteLeft)}
    </p>
  );
}

function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [active]);
  return now;
}

function Field({ label, children, hint }: { label: string; children: React.ReactNode; hint?: string }) {
  return (
    <label className="block text-sm text-zinc-300">
      <span className="mb-1 block">{label}</span>
      {children}
      {hint ? <span className="mt-1 block text-xs text-zinc-500">{hint}</span> : null}
    </label>
  );
}

const inputClass = "w-full min-w-0 rounded-md border border-zinc-700 bg-zinc-900 px-3 py-2 text-zinc-100";

export function PayAnyInvoiceClient() {
  const [load, setLoad] = useState<LoadState>("loading");
  const [config, setConfig] = useState<InvoiceSwapConfig | null>(null);

  const [uri, setUri] = useState("");
  const [railKey, setRailKey] = useState("");
  const [recipient, setRecipient] = useState("");
  const [amount, setAmount] = useState("");
  const [expiry, setExpiry] = useState("");
  const [refundAddress, setRefundAddress] = useState("");
  const [reference, setReference] = useState("");
  const [scenario, setScenario] = useState<string>("success");

  const [quote, setQuote] = useState<InvoiceQuote | null>(null);
  const [optIn, setOptIn] = useState(false);
  const [storeDomain, setStoreDomain] = useState("");
  const [payment, setPayment] = useState<InvoicePayment | null>(null);
  const handle = useRef<TrackingHandle | null>(null);
  const idem = useRef<{ quoteId: string; key: string; secret: string } | null>(null);

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [txid, setTxid] = useState("");

  useEffect(() => {
    setExpiry(defaultInvoiceExpiryInput(Date.now()));
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch(API + "/config", { headers: { Accept: "application/json" }, cache: "no-store" });
        const cfg = res.ok ? parseInvoiceSwapConfig(await readJson(res)) : null;
        if (cancelled) return;
        setConfig(cfg);
        setLoad(pageAvailability(cfg) === "available" ? "ready" : "unavailable");
        if (cfg && cfg.rails[0]) setRailKey(cfg.rails[0].rail);
      } catch {
        if (!cancelled) setLoad("unavailable");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // Resume a payment started in this tab.
  useEffect(() => {
    if (load !== "ready") return;
    let stored: TrackingHandle | null = null;
    try {
      stored = parseTrackingHandle(window.sessionStorage.getItem(TRACKING_STORAGE_KEY));
    } catch {
      stored = null;
    }
    if (!stored) return;
    handle.current = stored;
    void refreshPayment(stored);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [load]);

  const refreshPayment = useCallback(async (h: TrackingHandle) => {
    try {
      const res = await fetch(API + "/payments/" + encodeURIComponent(h.payment_id), {
        headers: { Accept: "application/json", "X-Payment-Secret": h.secret },
        cache: "no-store",
      });
      if (res.status === 404) {
        try {
          window.sessionStorage.removeItem(TRACKING_STORAGE_KEY);
        } catch {}
        handle.current = null;
        return;
      }
      const p = res.ok ? parseInvoicePayment(await readJson(res)) : null;
      if (p) setPayment(p);
    } catch {
      // Keep the last known state; the next poll retries.
    }
  }, []);

  const paymentActive = payment !== null && !isTerminalStatus(payment.status);
  useEffect(() => {
    if (!paymentActive) return;
    const id = window.setInterval(() => {
      if (handle.current) void refreshPayment(handle.current);
    }, 10_000);
    return () => window.clearInterval(id);
  }, [paymentActive, refreshPayment]);

  const now = useNow(quote !== null || payment !== null);
  const simulated = (config?.simulated ?? false) || (quote?.simulated ?? false) || (payment?.simulated ?? false);

  const rails = useMemo(() => config?.rails ?? [], [config]);
  const selectedRail = useMemo(() => rails.find((r) => r.rail === railKey) ?? rails[0], [rails, railKey]);

  function applyUri() {
    const parsed = parseInvoiceUri(uri);
    if (!parsed) {
      setError("That text is not a supported invoice link. Enter the details by hand instead.");
      return;
    }
    setError(null);
    if (parsed.recipient_address) setRecipient(parsed.recipient_address);
    if (parsed.amount) setAmount(parsed.amount);
    if (parsed.chain) {
      const match = rails.find((r) => r.chain === parsed.chain && (!parsed.asset || r.asset === parsed.asset));
      if (match) setRailKey(match.rail);
    }
  }

  async function requestQuote(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedRail) return;
    const iso = localInputToIso(expiry);
    if (!iso) {
      setError("Enter when the invoice expires.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const body = buildQuoteRequest(
        {
          chain: selectedRail.chain,
          asset: selectedRail.asset,
          recipient_address: recipient,
          amount,
          invoice_expires_at: iso,
          refund_address: refundAddress,
          invoice_reference: reference,
          test_scenario: scenario,
        },
        config?.simulated ?? false,
      );
      const res = await fetch(API + "/quotes", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify(body),
      });
      const json = await readJson(res);
      const q = res.ok ? parseInvoiceQuote(json) : null;
      if (!q) {
        setError(errorText(res.status, json));
        return;
      }
      setQuote(q);
      setOptIn(false);
      setStoreDomain("");
      idem.current = null;
    } catch {
      setError("Could not reach the payment service. Please try again.");
    } finally {
      setBusy(false);
    }
  }

  async function confirmQuote() {
    if (!quote) return;
    if (optIn && !normalizeStoreDomain(storeDomain)) {
      setError("Enter the store's public website domain, or untick the sharing box.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      if (!idem.current || idem.current.quoteId !== quote.quote_id) {
        idem.current = { quoteId: quote.quote_id, key: randomHex(16), secret: randomHex(32) };
      }
      const res = await fetch(API + "/payments", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
          "Idempotency-Key": idem.current.key,
          "X-Payment-Secret": idem.current.secret,
        },
        body: JSON.stringify(buildPaymentRequest(quote, optIn, storeDomain)),
      });
      const json = await readJson(res);
      const p = res.ok ? parseInvoicePayment(json) : null;
      if (!p) {
        setError(errorText(res.status, json));
        return;
      }
      const h = { payment_id: p.payment_id, secret: idem.current.secret };
      handle.current = h;
      try {
        window.sessionStorage.setItem(TRACKING_STORAGE_KEY, JSON.stringify(h));
      } catch {}
      setPayment(p);
    } catch {
      setError("Could not reach the payment service. Please try again.");
    } finally {
      setBusy(false);
    }
  }

  async function paymentAction(action: "sync" | "cancel" | "payment") {
    const h = handle.current;
    if (!h) return;
    setBusy(true);
    setError(null);
    try {
      const headers: Record<string, string> = { Accept: "application/json", "X-Payment-Secret": h.secret };
      let body: string | undefined;
      if (action === "payment") {
        if (!/^[0-9a-fA-F]{64}$/.test(txid.trim())) {
          setError("Enter the 64 character transaction id of your KAS payment.");
          setBusy(false);
          return;
        }
        headers["Content-Type"] = "application/json";
        body = JSON.stringify({ txid: txid.trim().toLowerCase() });
      }
      const res = await fetch(API + "/payments/" + encodeURIComponent(h.payment_id) + "/" + action, {
        method: "POST",
        headers,
        body,
      });
      const json = await readJson(res);
      const p = res.ok ? parseInvoicePayment(json) : null;
      if (!p) {
        setError(errorText(res.status, json));
        return;
      }
      setPayment(p);
      if (action === "payment") setTxid("");
    } catch {
      setError("Could not reach the payment service. Please try again.");
    } finally {
      setBusy(false);
    }
  }

  function startOver() {
    try {
      window.sessionStorage.removeItem(TRACKING_STORAGE_KEY);
    } catch {}
    handle.current = null;
    idem.current = null;
    setPayment(null);
    setQuote(null);
    setError(null);
    setExpiry(defaultInvoiceExpiryInput(Date.now()));
  }

  if (load === "loading") {
    return (
      <p className="text-sm text-zinc-400" data-testid="pay-any-invoice-loading">
        Loading…
      </p>
    );
  }
  if (load === "unavailable") return <UnavailableState />;

  return (
    <div className="space-y-6" data-testid="pay-any-invoice-app">
      <header>
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="text-3xl font-bold tracking-tight text-zinc-50">Pay any invoice with KAS</h1>
          {simulated ? <SimulatedBadge /> : null}
        </div>
        <p className="mt-3 text-zinc-400">{PARTNER_DISCLOSURE}</p>
        {simulated ? (
          <p className="mt-3 rounded-md border border-amber-800 bg-amber-950/40 px-3 py-2 text-sm text-amber-200" data-testid="pay-any-invoice-simulated-notice">
            {SIMULATED_LABEL} mode. {SIMULATED_NOTICE} Stablecoin delivery and refunds are simulated on this network.
          </p>
        ) : null}
      </header>

      {error ? (
        <p className="rounded-md border border-red-900 bg-red-950/40 px-3 py-2 text-sm text-red-200" role="alert" data-testid="pay-any-invoice-error">
          {error}
        </p>
      ) : null}

      {payment ? (
        <PaymentView
          payment={payment}
          nowMs={now}
          busy={busy}
          txid={txid}
          onTxid={setTxid}
          onAction={paymentAction}
          onStartOver={startOver}
        />
      ) : quote ? (
        <section className="card space-y-4 p-5" data-testid="pay-any-invoice-review">
          <h2 className="text-xl font-semibold text-zinc-100">Review your payment</h2>
          <div className="text-sm text-zinc-300">
            <p className="text-zinc-400">Store address</p>
            <p className="break-all font-mono text-zinc-100">{quote.recipient_address}</p>
          </div>
          <FeePreview quote={quote} />
          <p className="text-xs text-zinc-500">{INCLUDED_COSTS_NOTICE} {NO_KASGATE_FEE_NOTICE} {KASPA_FEE_NOTICE}</p>
          <ExpiryCountdown sendExpiresAt={quote.send_expires_at} quoteExpiresAt={quote.quote_expires_at} nowMs={now} />
          <p className="text-sm text-zinc-400">{DELIVERY_NOTICE}</p>
          {quote.duplicate_warning ? (
            <p className="text-sm text-amber-300">A similar invoice was paid recently. Check that this is a new invoice.</p>
          ) : null}
          <div className="text-sm text-zinc-300">
            <p className="text-zinc-400">Refund address</p>
            <p className="break-all font-mono text-zinc-100">{quote.refund_address}</p>
          </div>
          <p className="text-xs text-zinc-500">{WRONG_ADDRESS_NOTICE}</p>
          <p className="text-xs text-zinc-500">{REFUND_NOTICE}</p>
          <OutreachOptIn checked={optIn} domain={storeDomain} onChecked={setOptIn} onDomain={setStoreDomain} />
          <div className="flex flex-wrap gap-3">
            <button
              type="button"
              className="btn-primary px-5 py-2.5"
              disabled={busy || secondsUntil(quote.send_expires_at, now) === 0}
              onClick={() => void confirmQuote()}
              data-testid="pay-any-invoice-confirm"
            >
              Confirm and get payment details
            </button>
            <button type="button" className="btn-secondary px-5 py-2.5" disabled={busy} onClick={() => setQuote(null)}>
              Change details
            </button>
          </div>
        </section>
      ) : (
        <form className="card space-y-4 p-5" onSubmit={(e) => void requestQuote(e)} data-testid="pay-any-invoice-form">
          <h2 className="text-xl font-semibold text-zinc-100">Invoice details</h2>
          <Field label="Paste an invoice link (optional)" hint="Ethereum payment links on Base, or Solana Pay links.">
            <div className="flex flex-col gap-2 sm:flex-row">
              <input className={inputClass} value={uri} onChange={(e) => setUri(e.target.value)} autoComplete="off" data-testid="pay-any-invoice-uri" />
              <button type="button" className="btn-secondary px-4 py-2" onClick={applyUri}>
                Fill in
              </button>
            </div>
          </Field>
          <Field label="Chain and asset">
            <select className={inputClass} value={selectedRail?.rail ?? ""} onChange={(e) => setRailKey(e.target.value)} data-testid="pay-any-invoice-rail">
              {rails.map((r) => (
                <option key={r.rail} value={r.rail}>
                  {railLabel(r)}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Store address">
            <input className={inputClass} value={recipient} onChange={(e) => setRecipient(e.target.value)} required autoComplete="off" spellCheck={false} data-testid="pay-any-invoice-recipient" />
          </Field>
          <Field label={"Amount the store should receive" + (selectedRail ? " (" + selectedRail.asset + ")" : "")} hint={invoiceLimitsText(config?.limits)}>
            <input className={inputClass} value={amount} onChange={(e) => setAmount(e.target.value)} required inputMode="decimal" autoComplete="off" data-testid="pay-any-invoice-amount" />
          </Field>
          <Field label="Invoice expires at" hint="Your local time. The invoice needs at least four minutes left.">
            <input type="datetime-local" className={inputClass} value={expiry} onChange={(e) => setExpiry(e.target.value)} required data-testid="pay-any-invoice-expiry" />
          </Field>
          <Field label="Your KAS refund address" hint={REFUND_ADDRESS_WARNING}>
            <input className={inputClass} value={refundAddress} onChange={(e) => setRefundAddress(e.target.value)} required placeholder={ADDRESS_PREFIX + "…"} autoComplete="off" spellCheck={false} data-testid="pay-any-invoice-refund-address" />
          </Field>
          <Field label="Invoice reference (optional)">
            <input className={inputClass} value={reference} onChange={(e) => setReference(e.target.value)} autoComplete="off" maxLength={256} />
          </Field>
          {config?.simulated ? (
            <Field label="Simulated test scenario" hint="Testnet only. Chooses how the simulated payment behaves.">
              <select className={inputClass} value={scenario} onChange={(e) => setScenario(e.target.value)} data-testid="pay-any-invoice-scenario">
                {TEST_SCENARIOS.map((s) => (
                  <option key={s} value={s}>
                    {s.replace(/_/g, " ")}
                  </option>
                ))}
              </select>
            </Field>
          ) : null}
          <button type="submit" className="btn-primary px-5 py-2.5" disabled={busy} data-testid="pay-any-invoice-get-quote">
            Get a quote
          </button>
        </form>
      )}
    </div>
  );
}

function PaymentView({
  payment,
  nowMs,
  busy,
  txid,
  onTxid,
  onAction,
  onStartOver,
}: {
  payment: InvoicePayment;
  nowMs: number;
  busy: boolean;
  txid: string;
  onTxid: (v: string) => void;
  onAction: (a: "sync" | "cancel" | "payment") => Promise<void>;
  onStartOver: () => void;
}) {
  const awaiting = payment.status === "awaiting_payment";
  const sendLeft = secondsUntil(payment.send_expires_at, nowMs);
  let qr: string | null = null;
  if (awaiting && payment.deposit_address) {
    try {
      qr = buildKaspaQrUri({ address: payment.deposit_address, amountSompi: BigInt(payment.total_buyer_sompi) });
    } catch {
      qr = null;
    }
  }
  const kasUrl = buildKaspaExplorerUrl(payment.buyer_kas_txid, payment.simulated ? "kaspa:testnet-10" : null);
  const payoutUrl = payment.simulated ? null : buildPayoutExplorerUrl(payment.payout_tx_hash, payment.chain, null);
  const refundUrl = buildKaspaExplorerUrl(payment.refund_txid, payment.simulated ? "kaspa:testnet-10" : null);

  return (
    <section className="card space-y-4 p-5" data-testid="pay-any-invoice-tracking">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-xl font-semibold text-zinc-100">Payment status</h2>
        <span className="badge border-zinc-700 text-zinc-200" data-testid="pay-any-invoice-status">
          {statusLabel(payment.status)}
        </span>
      </div>

      {awaiting && payment.deposit_address ? (
        <div className="space-y-3" data-testid="pay-any-invoice-deposit">
          <p className="text-sm text-zinc-300">
            Send exactly <strong className="text-zinc-50">{payment.total_buyer_kas} KAS</strong> to this payment address in one transaction.
          </p>
          {qr ? (
            <div className="flex justify-center">
              <QrCode value={qr} label="QR code for the KAS payment" testId="pay-any-invoice-qr" />
            </div>
          ) : null}
          <div className="flex flex-wrap items-center gap-2">
            <code className="min-w-0 break-all rounded bg-zinc-900 px-2 py-1 text-xs text-kas-300">{payment.deposit_address}</code>
            <CopyButton value={payment.deposit_address} label="Copy address" />
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <code className="rounded bg-zinc-900 px-2 py-1 text-xs text-kas-300">{payment.total_buyer_kas} KAS</code>
            <CopyButton value={payment.total_buyer_kas} label="Copy amount" />
            {qr ? (
              <a className="btn-secondary px-3 py-1.5 text-sm" href={qr}>
                Open in wallet
              </a>
            ) : null}
          </div>
          <ExpiryCountdown sendExpiresAt={payment.send_expires_at} quoteExpiresAt={payment.quote_expires_at} nowMs={nowMs} />
          <p className="text-sm text-zinc-400">{DELIVERY_NOTICE}</p>
          {sendLeft > 0 ? (
            <div className="space-y-2">
              <label className="block text-sm text-zinc-300">
                After sending, paste your Kaspa transaction id (optional)
                <input className={inputClass + " mt-1"} value={txid} onChange={(e) => onTxid(e.target.value)} autoComplete="off" spellCheck={false} />
              </label>
              <button type="button" className="btn-secondary px-4 py-2" disabled={busy} onClick={() => void onAction("payment")}>
                I have sent the KAS
              </button>
            </div>
          ) : null}
        </div>
      ) : null}

      <FeePreview quote={payment} />

      <dl className="grid gap-2 text-sm sm:grid-cols-[auto_1fr]">
        <dt className="text-zinc-400">Store address</dt>
        <dd className="break-all font-mono text-zinc-100">{payment.recipient_address}</dd>
        {payment.payout_tx_hash ? (
          <>
            <dt className="text-zinc-400">Store payment transaction</dt>
            <dd className="break-all font-mono text-zinc-100">
              {payoutUrl ? (
                <a href={payoutUrl} target="_blank" rel="noopener noreferrer" className="text-kas-400 hover:underline">
                  {payment.payout_tx_hash}
                </a>
              ) : (
                payment.payout_tx_hash
              )}
              {payment.simulated ? <span className="ml-2 text-xs text-amber-300">(simulated)</span> : null}
            </dd>
          </>
        ) : null}
        {payment.buyer_kas_txid ? (
          <>
            <dt className="text-zinc-400">Your KAS transaction</dt>
            <dd className="break-all font-mono text-zinc-100">
              {kasUrl ? (
                <a href={kasUrl} target="_blank" rel="noopener noreferrer" className="text-kas-400 hover:underline">
                  {payment.buyer_kas_txid}
                </a>
              ) : (
                payment.buyer_kas_txid
              )}
            </dd>
          </>
        ) : null}
      </dl>

      {payment.late_delivery ? (
        <p className="text-sm text-amber-300">This payment arrived after the invoice expired. The store decides whether to accept it.</p>
      ) : null}
      {payment.excess_payout ? (
        <p className="text-sm text-amber-300">More than the invoice amount may have been sent. Please contact support before sending anything else.</p>
      ) : null}
      {payment.delayed ? <p className="text-sm text-amber-300">{DELAYED_NOTICE}</p> : null}
      {payment.status === "needs_review" ? <p className="text-sm text-amber-300">{REVIEW_NOTICE}</p> : null}

      {payment.status === "refund_pending" || payment.status === "refunded" ? (
        <div className="rounded-md border border-zinc-800 p-3 text-sm text-zinc-300" data-testid="pay-any-invoice-refund">
          <p>{REFUND_NOTICE}</p>
          <p className="mt-1">{REFUND_VERIFIED_NOTICE}</p>
          {payment.refund_amount_kas ? <p className="mt-1">Amount returned: {payment.refund_amount_kas} KAS</p> : null}
          {payment.refund_txid ? (
            <p className="mt-1 break-all">
              Refund transaction:{" "}
              {refundUrl ? (
                <a href={refundUrl} target="_blank" rel="noopener noreferrer" className="text-kas-400 hover:underline">
                  {payment.refund_txid}
                </a>
              ) : (
                payment.refund_txid
              )}
            </p>
          ) : null}
          <p className="mt-1 break-all">Refund address: {payment.refund_address}</p>
        </div>
      ) : (
        <p className="text-xs text-zinc-500">{REFUND_NOTICE}</p>
      )}

      <div className="flex flex-wrap gap-3">
        {!isTerminalStatus(payment.status) ? (
          <button type="button" className="btn-secondary px-4 py-2" disabled={busy} onClick={() => void onAction("sync")}>
            Refresh status
          </button>
        ) : null}
        {awaiting ? (
          <button type="button" className="btn-secondary px-4 py-2" disabled={busy} onClick={() => void onAction("cancel")}>
            Cancel unpaid payment
          </button>
        ) : null}
        {isTerminalStatus(payment.status) ? (
          <button type="button" className="btn-primary px-4 py-2" onClick={onStartOver}>
            Pay another invoice
          </button>
        ) : null}
      </div>
      <p className="text-xs text-zinc-500">Keep this tab open to follow your payment. This page updates automatically.</p>
    </section>
  );
}

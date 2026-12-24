"use client";

import { ShieldCheck, Wallet } from "lucide-react";
import { useEffect, useState } from "react";
import {
  KUSDT_EXPERIMENTAL_STATUS,
  KUSDT_WALLET_NOTE,
  kusdtConfirmBody,
  kusdtConfirmErrorMessage,
  kusdtConfirmPath,
  normalizeKusdtTxid,
  type KusdtPaymentDetails,
} from "@/lib/kusdt-checkout";
import { KUSDT_WALLET_LABEL, isKusdtWalletAvailable, sendKusdtWithWallet } from "@/lib/wallets/kusdt";
import { CopyButton } from "./copy-button";

/**
 * Direct kUSDT (KCC-20) payment panel for Kaspa Testnet 10 checkouts. Never renders a kaspa: QR code, because no
 * kUSDT URI or QR scheme exists. Offers kUSDT Wallet when injected, plus an honest manual fallback with copy buttons
 * and a transaction ID form wired to the Pay order confirmation endpoint.
 */
export function KusdtCheckoutPanel({
  sessionId,
  details,
  siteNetwork,
  onConfirmed,
}: {
  sessionId: string;
  details: KusdtPaymentDetails | null;
  siteNetwork: string;
  onConfirmed?: (session: unknown) => void;
}) {
  const [walletAvailable, setWalletAvailable] = useState(false);
  const [walletBusy, setWalletBusy] = useState(false);
  const [walletError, setWalletError] = useState<string | null>(null);
  const [txid, setTxid] = useState("");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const check = () => setWalletAvailable(isKusdtWalletAvailable());
    check();
    window.addEventListener("kusdt#initialized", check);
    const timer = window.setTimeout(check, 1000);
    return () => {
      window.removeEventListener("kusdt#initialized", check);
      window.clearTimeout(timer);
    };
  }, []);

  async function submitTxid(value: string) {
    const body = kusdtConfirmBody(value);
    if (!body) {
      setError("A transaction ID is exactly 64 hexadecimal characters (0 to 9, a to f).");
      return;
    }
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      const res = await fetch(kusdtConfirmPath(sessionId), {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify(body),
      });
      const data: unknown = await res.json().catch(() => null);
      if (!res.ok) {
        setError(kusdtConfirmErrorMessage(data, res.status));
        return;
      }
      setStatus("Transaction ID submitted. Checking the kUSDT transfer on Kaspa Testnet 10 now.");
      if (data && typeof data === "object") onConfirmed?.(data);
    } catch {
      setError("Network error while checking that transaction ID. Try again in a moment.");
    } finally {
      setBusy(false);
    }
  }

  async function payWithWallet() {
    if (!details) return;
    setWalletBusy(true);
    setWalletError(null);
    try {
      const { txid: sent } = await sendKusdtWithWallet({ to: details.address, amount: details.amount, siteNetwork });
      setStatus("kUSDT payment sent. Confirming on Kaspa Testnet 10 now.");
      await submitTxid(sent);
    } catch (err) {
      setWalletError(err instanceof Error ? err.message : "kUSDT Wallet could not complete the payment.");
    } finally {
      setWalletBusy(false);
    }
  }

  const rows = details
    ? [
        { key: "address", label: "Merchant address (Testnet 10)", value: details.address, copy: "Copy merchant address" },
        { key: "amount", label: "Exact amount (kUSDT, 6 decimals)", value: details.amount, copy: "Copy kUSDT amount" },
        { key: "covenant", label: "kUSDT covenant id (Testnet 10)", value: details.covenantId, copy: "Copy covenant id" },
      ]
    : [];

  return (
    <section
      className="min-w-0 space-y-4 rounded-xl border border-emerald-800/60 bg-zinc-950/70 p-4"
      data-testid="kusdt-checkout-panel"
      data-kusdt-qr="none"
      aria-labelledby="kusdt-panel-title"
    >
      <div className="flex flex-wrap items-center gap-2">
        <h2 id="kusdt-panel-title" className="text-sm font-semibold text-zinc-100">
          Pay with kUSDT on Kaspa L1
        </h2>
        <span className="rounded-full border border-amber-700/70 bg-amber-950/50 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-amber-200" data-kusdt-status="">
          {KUSDT_EXPERIMENTAL_STATUS}
        </span>
      </div>
      <p className="flex items-start gap-2 text-xs text-zinc-400">
        <ShieldCheck className="mt-0.5 h-4 w-4 flex-none text-teal-400" aria-hidden />
        <span>Direct Kaspa L1 settlement in kUSDT through a KCC-20 covenant, with 6 decimals and no cross chain swap. There is no QR code for kUSDT payments.</span>
      </p>

      {details ? (
        <>
          <dl className="min-w-0 space-y-3">
            {rows.map((row) => (
              <div key={row.key} className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-900/60 p-3" data-kusdt-field={row.key}>
                <dt className="text-xs font-medium uppercase tracking-wider text-teal-300">{row.label}</dt>
                <dd className="mt-1 break-all font-mono text-xs text-zinc-100" data-kusdt-value={row.key}>
                  {row.value}
                </dd>
                <dd className="mt-2">
                  <CopyButton value={row.value} label={row.copy} />
                </dd>
              </div>
            ))}
          </dl>

          {walletAvailable ? (
            <button
              type="button"
              className="btn-primary w-full justify-center text-sm"
              onClick={() => void payWithWallet()}
              disabled={walletBusy || busy}
              data-testid="kusdt-wallet-pay"
            >
              <Wallet className="h-4 w-4" aria-hidden />
              {walletBusy ? "Waiting for " + KUSDT_WALLET_LABEL : "Pay " + details.amount + " kUSDT with " + KUSDT_WALLET_LABEL}
            </button>
          ) : null}
          {walletError ? (
            <p className="text-xs text-red-300" role="alert" data-testid="kusdt-wallet-error">
              {walletError}
            </p>
          ) : null}

          <p className="text-xs text-zinc-400" data-kusdt-wallet-note="">
            {walletAvailable ? "You can also send the exact amount yourself and paste the transaction ID below." : KUSDT_WALLET_NOTE}
          </p>

          <form
            className="min-w-0 space-y-2"
            data-testid="kusdt-txid-form"
            onSubmit={(e) => {
              e.preventDefault();
              void submitTxid(txid);
            }}
          >
            <label className="block text-xs text-zinc-300" htmlFor="kusdt-txid">
              Already paid? Paste your Testnet 10 transaction ID
            </label>
            <input
              id="kusdt-txid"
              className="input w-full min-w-0 font-mono text-xs"
              value={txid}
              onChange={(e) => setTxid(e.target.value)}
              placeholder="64 character transaction ID"
              autoComplete="off"
              autoCapitalize="off"
              spellCheck={false}
              maxLength={80}
              aria-invalid={txid.trim() !== "" && normalizeKusdtTxid(txid) === null}
            />
            <button type="submit" className="btn-secondary w-full justify-center text-sm" disabled={busy || walletBusy} data-testid="kusdt-txid-submit">
              {busy ? "Checking" : "Submit transaction ID"}
            </button>
          </form>
        </>
      ) : (
        <p className="text-xs text-amber-200" role="status" data-testid="kusdt-details-unavailable">
          The kUSDT payment details for this order are not available yet. Do not send any payment until the merchant address and exact amount are shown.
        </p>
      )}
      {status ? (
        <p className="text-xs text-emerald-300" role="status" data-testid="kusdt-status">
          {status}
        </p>
      ) : null}
      {error ? (
        <p className="text-xs text-red-300" role="alert" data-testid="kusdt-error">
          {error}
        </p>
      ) : null}
    </section>
  );
}

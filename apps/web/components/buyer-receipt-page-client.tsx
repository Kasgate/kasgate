"use client";

import { AlertTriangle, RotateCcw } from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  BUYER_RECEIPT_COPY,
  normalizeBuyerTaxReceipt,
  type BuyerTaxReceipt as BuyerTaxReceiptData,
} from "@/lib/buyer-receipt";
import { BuyerTaxReceipt } from "./buyer-tax-receipt";
import { KasGateMark } from "./kasgate-mark";
import { KaspaLogo } from "./kaspa-logo";
import { ErrorBanner, Spinner } from "./ui";

export function BuyerReceiptPageClient({ sessionId }: { sessionId: string }) {
  const [receipt, setReceipt] = useState<BuyerTaxReceiptData | null>(null);
  const [loading, setLoading] = useState(true);
  const [notFound, setNotFound] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const autoPrinted = useRef(false);

  const loadReceipt = useCallback(async () => {
    setLoading(true);
    setNotFound(false);
    setError(null);
    try {
      const response = await fetch("/api/pay/receipts/" + encodeURIComponent(sessionId), {
        cache: "no-store",
        headers: { Accept: "application/json" },
      });
      if (response.status === 404) {
        setNotFound(true);
        setReceipt(null);
        return;
      }
      if (!response.ok) {
        const body = (await response.json().catch(() => null)) as { error?: string } | null;
        setError(body?.error ?? "Unable to load tax receipt right now.");
        setReceipt(null);
        return;
      }
      const data: unknown = await response.json();
      const normalized = normalizeBuyerTaxReceipt(data);
      if (!normalized) {
        setError("Receipt response could not be read.");
        setReceipt(null);
        return;
      }
      setReceipt(normalized);
    } catch {
      setError("Network error while loading the tax receipt.");
      setReceipt(null);
    } finally {
      setLoading(false);
    }
  }, [sessionId]);

  useEffect(() => {
    void loadReceipt();
  }, [loadReceipt]);

  useEffect(() => {
    if (!receipt || autoPrinted.current || typeof window === "undefined") return;
    const params = new URLSearchParams(window.location.search);
    if (params.get("print") === "1") {
      autoPrinted.current = true;
      window.setTimeout(() => window.print(), 250);
    }
  }, [receipt]);

  return (
    <div className="mx-auto max-w-3xl px-4 pb-12 pt-8 sm:pt-12" data-testid="buyer-receipt-page">
      <div className="print-hidden mb-6 flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <KasGateMark className="h-6 w-auto flex-none" />
          <KaspaLogo className="h-5 w-5 flex-none" />
          <span className="text-sm font-medium text-zinc-200">KasGate Pay</span>
        </div>
        <Link href="/" className="text-xs font-medium text-zinc-400 hover:text-zinc-200">
          {BUYER_RECEIPT_COPY.backToHome}
        </Link>
      </div>

      {loading ? (
        <div className="card p-8 text-center">
          <Spinner label={BUYER_RECEIPT_COPY.loadingReceipt} />
        </div>
      ) : notFound ? (
        <div className="card space-y-3 p-6 text-center" data-testid="receipt-not-found">
          <AlertTriangle className="mx-auto h-9 w-9 text-amber-400" aria-hidden />
          <h1 className="text-xl font-semibold text-zinc-100">{BUYER_RECEIPT_COPY.receiptNotFoundTitle}</h1>
          <p className="mx-auto max-w-md text-sm text-zinc-400">{BUYER_RECEIPT_COPY.receiptNotFoundBody}</p>
          <div className="pt-2">
            <Link href="/" className="btn-secondary text-xs">
              {BUYER_RECEIPT_COPY.backToHome}
            </Link>
          </div>
        </div>
      ) : error || !receipt ? (
        <div className="card space-y-4 p-6">
          <ErrorBanner message={error ?? "Unable to load tax receipt."} />
          <button type="button" className="btn-secondary text-xs" onClick={() => void loadReceipt()}>
            <RotateCcw className="h-3.5 w-3.5" aria-hidden />
            {BUYER_RECEIPT_COPY.retryLoad}
          </button>
        </div>
      ) : (
        <BuyerTaxReceipt receipt={receipt} isDedicatedPage testId="dedicated-buyer-tax-receipt" />
      )}
    </div>
  );
}

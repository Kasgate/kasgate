"use client";

import { ArrowRight, CheckCircle2, Eye, ExternalLink, ShieldCheck, Sparkles, X, Zap } from "lucide-react";
import Link from "next/link";
import { useEffect, useId, useMemo, useState } from "react";
import { IS_TESTNET } from "@/lib/config";
import { QrCode } from "./qr-code";

interface PreviewItem {
  id: string;
  label: string;
  usd: number;
}

const DEFAULT_PREVIEW_ITEM: PreviewItem = { id: "coffee", label: "$12 Coffee & Pastry", usd: 12 };

const PREVIEW_ITEMS: readonly PreviewItem[] = [
  DEFAULT_PREVIEW_ITEM,
  { id: "license", label: "$49 Digital License", usd: 49 },
  { id: "deposit", label: "$199 Consulting Deposit", usd: 199 },
];

/** Illustrative rate used strictly for the interactive preview calculator. */
const PREVIEW_USD_PER_KAS = 0.1;

const SAMPLE_MAINNET_ADDRESS = "kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e";
const SAMPLE_TESTNET_ADDRESS = "kaspatest:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq39t5z3c";

type PreviewRail = "kas" | "kusdt";

export function CheckoutPreviewTrigger({
  className = "btn-secondary min-h-[44px] px-4 py-2 text-sm",
  label = "Preview Live Checkout",
}: {
  className?: string;
  label?: string;
}) {
  const [open, setOpen] = useState(false);
  const [selectedItemId, setSelectedItemId] = useState<string>(DEFAULT_PREVIEW_ITEM.id);
  const [rail, setRail] = useState<PreviewRail>("kas");
  const titleId = useId();

  useEffect(() => {
    if (!open) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") setOpen(false);
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open]);

  const activeRail: PreviewRail = IS_TESTNET ? rail : "kas";
  const selectedItem = useMemo(
    () => PREVIEW_ITEMS.find((item) => item.id === selectedItemId) ?? DEFAULT_PREVIEW_ITEM,
    [selectedItemId],
  );

  const kasAmount = useMemo(() => Math.round((selectedItem.usd / PREVIEW_USD_PER_KAS) * 100) / 100, [selectedItem.usd]);
  const sampleAddress = IS_TESTNET ? SAMPLE_TESTNET_ADDRESS : SAMPLE_MAINNET_ADDRESS;

  const previewUri = useMemo(() => {
    if (activeRail === "kusdt") {
      return `${sampleAddress}?amount=${selectedItem.usd.toFixed(2)}&asset=kusdt-tn10&label=KasGatePreview`;
    }
    return `${sampleAddress}?amount=${kasAmount}&label=KasGatePreview`;
  }, [activeRail, kasAmount, sampleAddress, selectedItem.usd]);

  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className={className}
        data-checkout-preview-trigger=""
      >
        <Eye className="h-4 w-4" aria-hidden />
        {label}
      </button>

      {open ? (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-3 backdrop-blur-sm sm:p-6"
          role="dialog"
          aria-modal="true"
          aria-labelledby={titleId}
          data-checkout-preview-modal=""
          onClick={(e) => {
            if (e.target === e.currentTarget) setOpen(false);
          }}
        >
          <div className="relative max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-2xl border border-zinc-700 bg-zinc-950 p-4 shadow-2xl sm:p-6">
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="badge border-kas-700 bg-kas-950/70 font-mono text-[11px] text-kas-300">
                    Interactive Preview
                  </span>
                  <span className="badge border-zinc-700 bg-zinc-900 font-mono text-[11px] text-zinc-300">
                    {IS_TESTNET ? "Testnet 10" : "Mainnet"}
                  </span>
                </div>
                <h2 id={titleId} className="mt-2 text-lg font-semibold text-zinc-50 sm:text-xl">
                  KasGate Pay checkout preview
                </h2>
                <p className="mt-1 text-xs text-zinc-400">
                  Preview only. No real funds move here. Pick an item and rail to see what your buyers experience.
                </p>
              </div>
              <button
                type="button"
                onClick={() => setOpen(false)}
                aria-label="Close checkout preview"
                data-checkout-preview-close=""
                className="btn-ghost shrink-0 p-2 text-zinc-400 hover:text-zinc-100"
              >
                <X className="h-4 w-4" aria-hidden />
              </button>
            </div>

            <div className="mt-5 grid min-w-0 gap-5 md:grid-cols-2">
              <div className="min-w-0 space-y-4">
                <div>
                  <p className="text-xs font-medium uppercase tracking-wider text-zinc-400">1. Sample item</p>
                  <div className="mt-2 flex flex-col gap-2" role="group" aria-label="Select sample item">
                    {PREVIEW_ITEMS.map((item) => {
                      const active = item.id === selectedItem.id;
                      return (
                        <button
                          key={item.id}
                          type="button"
                          aria-pressed={active}
                          data-preview-item={item.id}
                          onClick={() => setSelectedItemId(item.id)}
                          className={
                            "flex min-h-[40px] items-center justify-between rounded-lg border px-3 py-2 text-left text-xs font-medium transition " +
                            (active
                              ? "border-kas-500 bg-kas-500/15 text-kas-100"
                              : "border-zinc-800 bg-zinc-900/70 text-zinc-300 hover:border-zinc-600")
                          }
                        >
                          <span className="truncate">{item.label}</span>
                          <span className="shrink-0 font-mono text-[11px] text-kas-300">
                            {activeRail === "kusdt"
                              ? `${item.usd.toFixed(2)} kUSDT`
                              : `${Math.round(item.usd / PREVIEW_USD_PER_KAS)} KAS`}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </div>

                <div>
                  <p className="text-xs font-medium uppercase tracking-wider text-zinc-400">2. Settlement rail</p>
                  <div className="mt-2 flex flex-wrap gap-2" role="group" aria-label="Select settlement rail">
                    <button
                      type="button"
                      aria-pressed={activeRail === "kas"}
                      data-preview-rail="kas"
                      onClick={() => setRail("kas")}
                      className={
                        "inline-flex min-h-[38px] items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium transition " +
                        (activeRail === "kas"
                          ? "border-kas-500 bg-kas-500/15 text-kas-100"
                          : "border-zinc-800 bg-zinc-900 text-zinc-300 hover:border-zinc-600")
                      }
                    >
                      <Zap className="h-3.5 w-3.5 text-kas-300" aria-hidden />
                      Kaspa (KAS)
                    </button>
                    {IS_TESTNET ? (
                      <button
                        type="button"
                        aria-pressed={activeRail === "kusdt"}
                        data-preview-rail="kusdt"
                        onClick={() => setRail("kusdt")}
                        className={
                          "inline-flex min-h-[38px] items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium transition " +
                          (activeRail === "kusdt"
                            ? "border-kas-500 bg-kas-500/15 text-kas-100"
                            : "border-zinc-800 bg-zinc-900 text-zinc-300 hover:border-zinc-600")
                        }
                      >
                        <Sparkles className="h-3.5 w-3.5 text-kas-300" aria-hidden />
                        kUSDT (Testnet 10)
                      </button>
                    ) : null}
                  </div>
                  {!IS_TESTNET ? (
                    <p className="mt-2 text-[11px] leading-relaxed text-zinc-500" data-preview-mainnet-note="">
                      Live Mainnet checkout settles in KAS directly to your wallet. kUSDT preview is available on Testnet 10 only.
                    </p>
                  ) : null}
                </div>

                <div className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-3">
                  <p className="text-xs font-medium text-zinc-200">Non custodial settlement flow</p>
                  <ol className="mt-2 space-y-1.5 text-xs text-zinc-400">
                    <li className="flex items-center gap-2">
                      <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-kas-400" aria-hidden />
                      <span>1. Customer pays directly from any Kaspa wallet</span>
                    </li>
                    <li className="flex items-center gap-2">
                      <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-kas-400" aria-hidden />
                      <span>2. Instant DAG confirmation and signed receipt</span>
                    </li>
                    <li className="flex items-center gap-2">
                      <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-kas-400" aria-hidden />
                      <span>3. Funds land directly in your wallet</span>
                    </li>
                  </ol>
                </div>
              </div>

              <div className="flex min-w-0 flex-col items-center justify-between rounded-xl border border-zinc-800 bg-zinc-900/60 p-4 text-center">
                <div className="w-full min-w-0">
                  <p className="text-xs text-zinc-400">{selectedItem.label}</p>
                  <p className="mt-1 font-mono text-2xl font-bold text-kas-300" data-preview-amount="">
                    {activeRail === "kusdt"
                      ? `${selectedItem.usd.toFixed(2)} kUSDT`
                      : `${kasAmount.toLocaleString("en-US")} KAS`}
                  </p>
                  <p className="mt-0.5 text-[11px] text-zinc-500">
                    {activeRail === "kusdt"
                      ? "Testnet 10 stablecoin preview"
                      : `Illustrative preview at $${PREVIEW_USD_PER_KAS.toFixed(2)} per KAS`}
                  </p>
                </div>

                <div className="my-4 rounded-xl bg-white p-2.5 shadow-inner">
                  <QrCode
                    value={sampleAddress}
                    size={160}
                    label="Interactive checkout preview QR code"
                    testId="checkout-preview-qr"
                  />
                </div>

                <div className="w-full min-w-0 text-left">
                  <p className="text-[11px] font-medium text-zinc-400">Sample payment URI</p>
                  <code
                    className="mt-1 block max-w-full overflow-x-auto rounded-md border border-zinc-800 bg-zinc-950 px-2.5 py-1.5 font-mono text-[11px] text-zinc-300"
                    data-preview-uri=""
                  >
                    {previewUri}
                  </code>
                </div>
              </div>
            </div>

            <div className="mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-zinc-800 pt-4">
              <div className="flex items-center gap-1.5 text-xs text-zinc-400">
                <ShieldCheck className="h-4 w-4 shrink-0 text-kas-400" aria-hidden />
                <span>Zero custody. Your keys stay with you.</span>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {IS_TESTNET ? (
                  <Link
                    href="/pay#pay-store"
                    onClick={() => setOpen(false)}
                    className="btn-secondary min-h-[40px] px-3.5 text-xs"
                    data-preview-sandbox-cta=""
                  >
                    Open Testnet 10 Sandbox
                    <ArrowRight className="h-3.5 w-3.5" aria-hidden />
                  </Link>
                ) : (
                  <a
                    href="https://testnet.kasgate.app/pay"
                    target="_blank"
                    rel="noopener noreferrer"
                    className="btn-secondary min-h-[40px] px-3.5 text-xs"
                    data-preview-sandbox-cta=""
                  >
                    Open Testnet 10 Sandbox
                    <ExternalLink className="h-3.5 w-3.5" aria-hidden />
                  </a>
                )}
                <Link
                  href="/onboarding"
                  onClick={() => setOpen(false)}
                  className="btn-primary min-h-[40px] px-4 text-xs"
                >
                  Create free merchant account
                  <ArrowRight className="h-3.5 w-3.5" aria-hidden />
                </Link>
              </div>
            </div>
          </div>
        </div>
      ) : null}
    </>
  );
}

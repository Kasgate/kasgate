"use client";

import Link from "next/link";
import { useMemo, useState } from "react";
import { IS_TESTNET } from "@/lib/config";
import { FeePreview } from "@/components/fee-preview";
import { buildPayFeePreview, PAY_FEE_RULE_TEXT } from "@/lib/fee-preview";
import { parseUsdToMicros } from "@/lib/format";

/** Example rate for the illustration only (the testnet-10 demo rate); real checkouts lock a live rate. */
const EXAMPLE_KAS_USD_MICROS = 100_000n; // $0.10
const MODES = [
  { id: "kas", label: "Direct KAS" },
  { id: "usdc", label: "USDC / USDT" },
] as const;

/** Interactive pre-sign preview for KasGate Pay: what a buyer sees before signing, for any amount. */
export function PayFeePreviewDemo() {
  const [usd, setUsd] = useState("4.99");
  const [mode, setMode] = useState<(typeof MODES)[number]["id"]>("kas");
  const micros = parseUsdToMicros(usd);
  const valid = micros !== null && micros > 0n && micros <= 1_000_000_000_000n;
  const lines = useMemo(() => {
    if (!valid || micros === null) return null;
    const orderSompi = (micros * 100_000_000n) / EXAMPLE_KAS_USD_MICROS;
    const amount = (Number(micros) / 1_000_000).toFixed(2);
    return buildPayFeePreview({ amountUsd: amount, orderSompi, swapSpreadBps: mode === "usdc" ? 50 : undefined });
  }, [micros, valid, mode]);

  return (
    <section className="card min-w-0 p-4 sm:p-6" aria-labelledby="pay-fee-preview">
      <h2 id="pay-fee-preview" className="text-lg font-semibold text-zinc-50">
        What the buyer sees before signing
      </h2>
      <p className="mt-1 text-sm text-zinc-400">
        Every checkout shows these lines before the buyer pays. KasGate Pay: {PAY_FEE_RULE_TEXT}. See the{" "}
        <Link href="/legal/fees" className="text-kas-400 hover:underline">
          fee disclosure
        </Link>
        .
      </p>
      <div className="mt-4 grid gap-4 md:grid-cols-2">
        <div className="min-w-0 space-y-3">
          <label className="block">
            <span className="label">Order amount (USD)</span>
            <input className="input" inputMode="decimal" value={usd} onChange={(e) => setUsd(e.target.value)} aria-invalid={!valid} />
          </label>
          <div role="radiogroup" aria-label="Payment mode" className="flex flex-wrap gap-2">
            {MODES.map((m) => (
              <button key={m.id} type="button" role="radio" aria-checked={mode === m.id} onClick={() => setMode(m.id)} className={mode === m.id ? "btn-primary" : "btn-secondary"}>
                {m.label}
              </button>
            ))}
          </div>
          <p className="text-xs text-zinc-500">Illustration at 1 KAS = $0.10 ({IS_TESTNET ? "testnet-10 demo rate" : "example rate"}) and a 0.5% example swap spread. A real checkout locks a live rate and shows the provider&apos;s actual spread.</p>
        </div>
        {lines ? <FeePreview lines={lines} /> : <p className="rounded-lg border border-dashed border-zinc-800 p-4 text-sm text-zinc-500">Enter an amount between $0.01 and $1,000,000.</p>}
      </div>
    </section>
  );
}

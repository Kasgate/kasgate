"use client";

import { Coins, Loader2 } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import {
  FIAT_CURRENCY_OPTIONS,
  STABLECOIN_USD_PEG_NOTE,
  readStoredPriceCurrency,
  writeStoredPriceCurrency,
  type FiatCurrency,
} from "@/lib/fiat-currency";
import {
  buildFilingCurrencyUpdate,
  readFilingCurrency,
  type MerchantRead,
} from "@/lib/types";
import { ErrorBanner } from "./ui";

/**
 * Merchant currency settings:
 * - filing_currency: persisted on the gateway via PATCH /api/merchant -> PATCH /v1/merchants/me
 * - default price currency: remembered locally for pre-selecting the currency picker in pay links, POS, and /pay setup
 */
export function CurrencySettings({
  merchant,
  onSaved,
  onUnauthorized,
}: {
  merchant: MerchantRead;
  onSaved: (next: MerchantRead) => void;
  onUnauthorized: () => void;
}) {
  const currentFiling = readFilingCurrency(merchant);
  const [filingCurrency, setFilingCurrency] = useState<FiatCurrency>(currentFiling ?? "USD");
  const [priceCurrency, setPriceCurrency] = useState<FiatCurrency>(currentFiling ?? "USD");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState<string | null>(null);

  useEffect(() => {
    if (currentFiling) setFilingCurrency(currentFiling);
    setPriceCurrency(readStoredPriceCurrency(currentFiling ?? "USD"));
  }, [currentFiling]);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setSaved(null);
    setBusy(true);
    setError(null);
    try {
      writeStoredPriceCurrency(priceCurrency);
      if (currentFiling !== null) {
        const next = await apiFetch<MerchantRead>("/api/merchant", {
          method: "PATCH",
          body: buildFilingCurrencyUpdate(filingCurrency),
        });
        onSaved(next);
        const stored = readFilingCurrency(next);
        if (stored) setFilingCurrency(stored);
      }
      setSaved("Saved: filing currency " + filingCurrency + ", default price currency " + priceCurrency + ".");
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) onUnauthorized();
      else setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      onSubmit={submit}
      className="card space-y-3 p-4"
      noValidate
      aria-labelledby="currency-settings-heading"
      data-testid="currency-settings"
    >
      <div className="flex items-center gap-2">
        <Coins className="h-4 w-4 text-kas-400" aria-hidden />
        <h3 id="currency-settings-heading" className="text-sm font-medium text-zinc-100">
          Currency settings
        </h3>
      </div>

      <div className="grid gap-3 sm:grid-cols-2">
        <div>
          <label htmlFor="merchant-filing-currency" className="label">
            Tax filing currency
          </label>
          <select
            id="merchant-filing-currency"
            className="input mt-1 w-full"
            value={filingCurrency}
            onChange={(e) => setFilingCurrency(e.target.value as FiatCurrency)}
            data-testid="filing-currency-select"
          >
            {FIAT_CURRENCY_OPTIONS.map((c) => (
              <option key={c.code} value={c.code}>
                {c.code} ({c.name})
              </option>
            ))}
          </select>
          <p className="mt-1 text-xs text-zinc-500">
            Used for the filing currency rate columns in CSV exports.
          </p>
        </div>

        <div>
          <label htmlFor="merchant-price-currency" className="label">
            Default price currency
          </label>
          <select
            id="merchant-price-currency"
            className="input mt-1 w-full"
            value={priceCurrency}
            onChange={(e) => setPriceCurrency(e.target.value as FiatCurrency)}
            data-testid="default-price-currency-select"
          >
            {FIAT_CURRENCY_OPTIONS.map((c) => (
              <option key={c.code} value={c.code}>
                {c.code} ({c.name})
              </option>
            ))}
          </select>
          <p className="mt-1 text-xs text-zinc-500">
            Pre-selected when you create payment links, POS charges, or checkout buttons.
          </p>
        </div>
      </div>

      <p className="text-xs text-zinc-400" data-testid="stablecoin-usd-peg-note">
        {STABLECOIN_USD_PEG_NOTE}
      </p>

      <button type="submit" className="btn-secondary" disabled={busy}>
        {busy ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : null}
        Save currency settings
      </button>

      {saved ? (
        <p className="text-xs text-emerald-300" role="status" data-testid="currency-settings-saved">
          {saved}
        </p>
      ) : null}
      {error ? <ErrorBanner message={error} /> : null}
    </form>
  );
}

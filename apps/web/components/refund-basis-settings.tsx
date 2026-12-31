"use client";

import { Loader2, Undo2 } from "lucide-react";
import { useState, type FormEvent } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import {
  REFUND_BASIS_OPTIONS,
  buildRefundBasisUpdate,
  readRefundBasisDefault,
  type MerchantRead,
  type RefundBasisDefault,
} from "@/lib/types";
import { ErrorBanner } from "./ui";

/**
 * Merchant default refund basis (PATCH /api/merchant -> PATCH /v1/merchants/me).
 * Shown only when the merchant record carries refund_basis_default, so it stays hidden until the gateway supports it.
 */
export function RefundBasisSettings({
  merchant,
  onSaved,
  onUnauthorized,
}: {
  merchant: MerchantRead;
  onSaved: (next: MerchantRead) => void;
  onUnauthorized: () => void;
}) {
  const current = readRefundBasisDefault(merchant);
  const [choice, setChoice] = useState<RefundBasisDefault>(current ?? "usd_value");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState<string | null>(null);

  if (current === null) return null;

  async function submit(event: FormEvent) {
    event.preventDefault();
    setSaved(null);
    setBusy(true);
    setError(null);
    try {
      const next = await apiFetch<MerchantRead>("/api/merchant", { method: "PATCH", body: buildRefundBasisUpdate(choice) });
      onSaved(next);
      const stored = readRefundBasisDefault(next);
      if (stored) setChoice(stored);
      setSaved("Saved: new refunds default to the " + (stored === "kas_amount" ? "original KAS amount." : "original USD value."));
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) onUnauthorized();
      else setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form onSubmit={submit} className="card space-y-3 p-4" noValidate aria-labelledby="refund-basis-heading" data-testid="refund-basis-settings">
      <div className="flex items-center gap-2">
        <Undo2 className="h-4 w-4 text-kas-400" aria-hidden />
        <h3 id="refund-basis-heading" className="text-sm font-medium text-zinc-100">
          Default refund basis
        </h3>
      </div>
      <fieldset className="space-y-2">
        <legend className="sr-only">Default refund basis</legend>
        {REFUND_BASIS_OPTIONS.map((option) => (
          <label key={option.value} className="flex items-start gap-2 text-sm text-zinc-200">
            <input
              type="radio"
              name="refund-basis-default"
              value={option.value}
              checked={choice === option.value}
              onChange={() => setChoice(option.value)}
              className="mt-1"
              data-testid={"refund-basis-" + option.value}
            />
            <span>{option.label}</span>
          </label>
        ))}
      </fieldset>
      <p className="text-xs text-zinc-500">
        Original USD value refunds the dollar value of the original payment. Original KAS amount refunds the KAS amount of the
        original payment. This default applies to new refunds.
      </p>
      <button type="submit" className="btn-secondary" disabled={busy}>
        {busy ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : null}
        Save refund basis
      </button>
      {saved ? (
        <p className="text-xs text-emerald-300" role="status" data-testid="refund-basis-saved">
          {saved}
        </p>
      ) : null}
      {error ? <ErrorBanner message={error} /> : null}
    </form>
  );
}

"use client";

import { ExternalLink, Link2, Plus, Power, Trash2 } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { FIAT_CURRENCY_OPTIONS, readStoredPriceCurrency, type FiatCurrency } from "@/lib/fiat-currency";
import {
  formatFiatDisplay,
  PAYMENT_LINK_ASSETS,
  paymentLinkPublicUrl,
  type MerchantPaymentLink,
  type PaymentLinkAmountMode,
  type PaymentLinkSettlementAsset,
} from "@/lib/pay-links";
import { classifyPayout409Error, type Payout409Info } from "@/lib/walletless";
import { CopyButton } from "./copy-button";
import { PayoutRequiredBanner } from "./payout-required-banner";
import { ErrorBanner, Spinner } from "./ui";

async function linksFetch<T>(url: string, init?: { method?: string; body?: unknown }): Promise<T> {
  const res = await fetch(url, {
    method: init?.method ?? "GET",
    credentials: "same-origin",
    cache: "no-store",
    headers: init?.body !== undefined ? { "Content-Type": "application/json" } : undefined,
    body: init?.body !== undefined ? JSON.stringify(init.body) : undefined,
  });
  if (res.status === 401) {
    const err = new Error("Not signed in") as Error & { status?: number };
    err.status = 401;
    throw err;
  }
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  let parsed: unknown = null;
  try {
    parsed = text ? JSON.parse(text) : null;
  } catch {
    parsed = null;
  }
  if (!res.ok) {
    const msg =
      parsed && typeof parsed === "object" && "error" in parsed && typeof (parsed as { error?: unknown }).error === "string"
        ? (parsed as { error: string }).error
        : "Request failed (HTTP " + res.status + ").";
    const code =
      parsed && typeof parsed === "object" && "code" in parsed && typeof (parsed as { code?: unknown }).code === "string"
        ? (parsed as { code: string }).code
        : undefined;
    const err = new Error(msg) as Error & { status?: number; code?: string };
    err.status = res.status;
    err.code = code;
    throw err;
  }
  return parsed as T;
}

function normalizeLinksPayload(payload: unknown): MerchantPaymentLink[] {
  if (Array.isArray(payload)) return payload as MerchantPaymentLink[];
  if (payload && typeof payload === "object") {
    const obj = payload as Record<string, unknown>;
    if (Array.isArray(obj.links)) return obj.links as MerchantPaymentLink[];
    if (Array.isArray(obj.items)) return obj.items as MerchantPaymentLink[];
  }
  return [];
}

function statusBadgeClass(status: string): string {
  if (status === "active") return "border-emerald-800 bg-emerald-950/60 text-emerald-300";
  if (status === "completed") return "border-teal-800 bg-teal-950/60 text-teal-300";
  if (status === "expired") return "border-amber-800 bg-amber-950/60 text-amber-300";
  return "border-zinc-700 bg-zinc-900 text-zinc-400";
}

export function PaymentLinksPanel({ reloadKey, onUnauthorized, onJumpToPayout }: { reloadKey: number; onUnauthorized: () => void; onJumpToPayout?: () => void }) {
  const [links, setLinks] = useState<MerchantPaymentLink[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [payout409, setPayout409] = useState<Payout409Info | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  const [showCreate, setShowCreate] = useState(false);
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [amountMode, setAmountMode] = useState<PaymentLinkAmountMode>("fixed");
  const [fiatCurrency, setFiatCurrency] = useState<FiatCurrency>("USD");
  const [fiatAmount, setFiatAmount] = useState("");
  const [minFiat, setMinFiat] = useState("");
  const [maxFiat, setMaxFiat] = useState("");
  const [asset, setAsset] = useState<PaymentLinkSettlementAsset>("KAS");
  const [reusable, setReusable] = useState(true);
  const [expiresAt, setExpiresAt] = useState("");
  const [creating, setCreating] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const raw = await linksFetch<unknown>("/api/pay/links");
      setLinks(normalizeLinksPayload(raw));
    } catch (e) {
      if ((e as { status?: number }).status === 401) {
        onUnauthorized();
        return;
      }
      setError(e instanceof Error ? e.message : "Payment links could not be loaded.");
    } finally {
      setLoading(false);
    }
  }, [onUnauthorized]);

  useEffect(() => {
    setFiatCurrency(readStoredPriceCurrency("USD"));
  }, []);

  useEffect(() => {
    void load();
  }, [load, reloadKey]);

  async function handleCreate(e: React.FormEvent) {
    e.preventDefault();
    setFormError(null);
    if (!title.trim()) {
      setFormError("Enter a link title.");
      return;
    }
    const payload: Record<string, unknown> = {
      title: title.trim(),
      amount_mode: amountMode,
      fiat_currency: fiatCurrency,
      settlement_asset: asset,
      reusable,
    };
    if (description.trim()) payload.description = description.trim();
    if (amountMode === "fixed") {
      payload.fiat_amount = fiatAmount.trim();
    } else {
      if (minFiat.trim()) payload.min_fiat_amount = minFiat.trim();
      if (maxFiat.trim()) payload.max_fiat_amount = maxFiat.trim();
    }
    if (expiresAt.trim()) {
      const parsed = new Date(expiresAt.trim());
      if (Number.isNaN(parsed.getTime())) {
        setFormError("Enter a valid expiration date and time.");
        return;
      }
      payload.expires_at = parsed.toISOString();
    }

    setCreating(true);
    setPayout409(null);
    try {
      const created = await linksFetch<MerchantPaymentLink>("/api/pay/links", { method: "POST", body: payload });
      setLinks((prev) => [created, ...prev]);
      setTitle("");
      setDescription("");
      setFiatAmount("");
      setMinFiat("");
      setMaxFiat("");
      setExpiresAt("");
      setShowCreate(false);
    } catch (e) {
      if ((e as { status?: number }).status === 401) {
        onUnauthorized();
        return;
      }
      const p409 = classifyPayout409Error(e);
      if (p409) setPayout409(p409);
      else setFormError(e instanceof Error ? e.message : "Payment link could not be created.");
    } finally {
      setCreating(false);
    }
  }

  async function handleToggleActive(link: MerchantPaymentLink) {
    const nextActive = link.status !== "active";
    setBusyId(link.id);
    setError(null);
    setPayout409(null);
    try {
      const updated = await linksFetch<MerchantPaymentLink>("/api/pay/links/" + encodeURIComponent(link.id), {
        method: "PATCH",
        body: { is_active: nextActive },
      });
      setLinks((prev) =>
        prev.map((item) =>
          item.id === link.id
            ? { ...item, ...updated, status: updated?.status ?? (nextActive ? "active" : "inactive") }
            : item,
        ),
      );
    } catch (e) {
      if ((e as { status?: number }).status === 401) {
        onUnauthorized();
        return;
      }
      const p409 = classifyPayout409Error(e);
      if (p409) setPayout409(p409);
      else setError(e instanceof Error ? e.message : "Could not update payment link status.");
    } finally {
      setBusyId(null);
    }
  }

  async function handleDelete(link: MerchantPaymentLink) {
    if (!window.confirm('Deactivate payment link "' + link.title + '"? Buyers will no longer be able to pay through it.')) return;
    setBusyId(link.id);
    setError(null);
    try {
      const result = await linksFetch<MerchantPaymentLink | undefined>("/api/pay/links/" + encodeURIComponent(link.id), { method: "DELETE" });
      if (result && typeof result === "object" && result.id) {
        setLinks((prev) => prev.map((item) => (item.id === link.id ? { ...item, ...result, status: result.status ?? "inactive" } : item)));
      } else {
        setLinks((prev) => prev.filter((item) => item.id !== link.id));
      }
    } catch (e) {
      if ((e as { status?: number }).status === 401) {
        onUnauthorized();
        return;
      }
      setError(e instanceof Error ? e.message : "Could not deactivate payment link.");
    } finally {
      setBusyId(null);
    }
  }

  return (
    <section className="space-y-4" aria-labelledby="pay-links-heading" data-testid="payment-links-panel">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div className="min-w-0">
          <h3 id="pay-links-heading" className="flex items-center gap-2 text-base font-medium text-zinc-100">
            <Link2 className="h-4 w-4 text-teal-400" aria-hidden />
            Payment links
          </h3>
          <p className="text-xs text-zinc-500">
            No code hosted checkout links ready to drop into invoices, social bios, or DMs.
          </p>
        </div>
        <button
          type="button"
          className="btn-primary px-3 py-1.5 text-xs"
          onClick={() => setShowCreate((v) => !v)}
          data-testid="toggle-create-link"
        >
          <Plus className="h-3.5 w-3.5" aria-hidden />
          {showCreate ? "Close form" : "New payment link"}
        </button>
      </div>

      {showCreate ? (
        <form onSubmit={handleCreate} className="card space-y-4 p-4" data-testid="create-link-form">
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="min-w-0">
              <label htmlFor="pl-title" className="label">
                Title
              </label>
              <input
                id="pl-title"
                className="input w-full"
                placeholder="Design consultation"
                maxLength={120}
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                required
                data-testid="pl-title"
              />
            </div>
            <div className="min-w-0">
              <label htmlFor="pl-asset" className="label">
                Settlement asset
              </label>
              <select
                id="pl-asset"
                className="input w-full"
                value={asset}
                onChange={(e) => setAsset(e.target.value as PaymentLinkSettlementAsset)}
                data-testid="pl-asset"
              >
                {PAYMENT_LINK_ASSETS.map((a) => (
                  <option key={a} value={a}>
                    {a}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div>
            <label htmlFor="pl-description" className="label">
              Description (optional)
            </label>
            <input
              id="pl-description"
              className="input w-full"
              placeholder="Short note shown to the buyer"
              maxLength={500}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              data-testid="pl-description"
            />
          </div>

          <div className="grid gap-3 sm:grid-cols-4">
            <div>
              <label htmlFor="pl-currency" className="label">
                Currency
              </label>
              <select
                id="pl-currency"
                className="input w-full"
                value={fiatCurrency}
                onChange={(e) => setFiatCurrency(e.target.value as FiatCurrency)}
                data-testid="pl-currency"
              >
                {FIAT_CURRENCY_OPTIONS.map((c) => (
                  <option key={c.code} value={c.code}>
                    {c.code} ({c.name})
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label htmlFor="pl-mode" className="label">
                Pricing mode
              </label>
              <select
                id="pl-mode"
                className="input w-full"
                value={amountMode}
                onChange={(e) => setAmountMode(e.target.value as PaymentLinkAmountMode)}
                data-testid="pl-mode"
              >
                <option value="fixed">Fixed amount</option>
                <option value="custom">Customer enters amount</option>
              </select>
            </div>

            {amountMode === "fixed" ? (
              <div>
                <label htmlFor="pl-amount" className="label">
                  Amount ({fiatCurrency})
                </label>
                <input
                  id="pl-amount"
                  type="text"
                  inputMode="decimal"
                  className="input w-full font-mono"
                  placeholder="e.g. 25.00"
                  value={fiatAmount}
                  onChange={(e) => setFiatAmount(e.target.value)}
                  required
                  data-testid="pl-amount"
                />
              </div>
            ) : (
              <>
                <div>
                  <label htmlFor="pl-min" className="label">
                    Min USD (optional)
                  </label>
                  <input
                    id="pl-min"
                    type="text"
                    inputMode="decimal"
                    className="input w-full font-mono"
                    placeholder="5.00"
                    value={minFiat}
                    onChange={(e) => setMinFiat(e.target.value)}
                    data-testid="pl-min"
                  />
                </div>
                <div>
                  <label htmlFor="pl-max" className="label">
                    Max USD (optional)
                  </label>
                  <input
                    id="pl-max"
                    type="text"
                    inputMode="decimal"
                    className="input w-full font-mono"
                    placeholder="500.00"
                    value={maxFiat}
                    onChange={(e) => setMaxFiat(e.target.value)}
                    data-testid="pl-max"
                  />
                </div>
              </>
            )}

            <div>
              <label htmlFor="pl-expires" className="label">
                Expires (optional)
              </label>
              <input
                id="pl-expires"
                type="datetime-local"
                className="input w-full"
                value={expiresAt}
                onChange={(e) => setExpiresAt(e.target.value)}
                data-testid="pl-expires"
              />
            </div>
          </div>

          <label className="flex items-center gap-2 text-xs text-zinc-300">
            <input
              type="checkbox"
              checked={reusable}
              onChange={(e) => setReusable(e.target.checked)}
              data-testid="pl-reusable"
            />
            Reusable link (uncheck for a single use invoice link)
          </label>

          {formError ? (
            <p className="text-sm text-red-400" role="alert" data-testid="pl-form-error">
              {formError}
            </p>
          ) : null}

          <div className="flex justify-end gap-2">
            <button type="button" className="btn-secondary text-xs" onClick={() => setShowCreate(false)}>
              Cancel
            </button>
            <button type="submit" className="btn-primary text-xs" disabled={creating} data-testid="pl-submit">
              {creating ? "Creating…" : "Create payment link"}
            </button>
          </div>
        </form>
      ) : null}

      <PayoutRequiredBanner info={payout409} onJumpToPayout={onJumpToPayout} />
      <ErrorBanner message={error} />

      {loading ? (
        <div className="card p-4">
          <Spinner label="Loading payment links…" />
        </div>
      ) : links.length === 0 ? (
        <div className="card p-5 text-center text-sm text-zinc-500" data-testid="payment-links-empty">
          No payment links yet. Create one to share a hosted checkout URL.
        </div>
      ) : (
        <ul className="space-y-2.5" data-testid="payment-links-list">
          {links.map((link) => {
            const shareUrl = paymentLinkPublicUrl(link.slug);
            const busy = busyId === link.id;
            const rangeText =
              link.min_fiat_amount || link.max_fiat_amount
                ? " (" +
                  (link.min_fiat_amount ? formatFiatDisplay(link.min_fiat_amount, link.fiat_currency) : "any") +
                  " to " +
                  (link.max_fiat_amount ? formatFiatDisplay(link.max_fiat_amount, link.fiat_currency) : "any") +
                  ")"
                : "";
            return (
              <li
                key={link.id}
                data-testid={"payment-link-row-" + link.slug}
                className="card flex flex-col gap-3 p-4 sm:flex-row sm:items-center sm:justify-between"
              >
                <div className="min-w-0 space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="truncate text-sm font-medium text-zinc-100">{link.title}</span>
                    <span
                      className={"badge font-mono text-[11px] " + statusBadgeClass(link.status)}
                      data-testid={"pl-status-" + link.slug}
                    >
                      {link.status}
                    </span>
                    <span className="badge border-zinc-700 bg-zinc-900 font-mono text-[11px] text-zinc-300">
                      {link.settlement_asset}
                    </span>
                    <span className="text-[11px] text-zinc-500">{link.reusable ? "Reusable" : "Single use"}</span>
                  </div>
                  <p className="text-xs text-zinc-400">
                    {link.amount_mode === "fixed"
                      ? formatFiatDisplay(link.fiat_amount, link.fiat_currency)
                      : "Customer enters amount" + rangeText}
                  </p>
                  <p className="truncate font-mono text-xs text-teal-400/90" title={shareUrl}>
                    {shareUrl}
                  </p>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  <CopyButton value={shareUrl} label="Copy Pay Link" className="text-xs" />
                  <a
                    href={"/pay/" + encodeURIComponent(link.slug)}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="btn-secondary px-2.5 py-1.5 text-xs"
                    aria-label={"Open " + link.title}
                  >
                    <ExternalLink className="h-3.5 w-3.5" aria-hidden />
                    Open
                  </a>
                  {link.status === "active" || link.status === "inactive" ? (
                    <button
                      type="button"
                      className="btn-secondary px-2.5 py-1.5 text-xs"
                      disabled={busy}
                      onClick={() => void handleToggleActive(link)}
                      data-testid={"pl-toggle-" + link.slug}
                    >
                      <Power className="h-3.5 w-3.5" aria-hidden />
                      {link.status === "active" ? "Pause" : "Activate"}
                    </button>
                  ) : null}
                  <button
                    type="button"
                    className="btn-secondary px-2.5 py-1.5 text-xs text-red-300 hover:border-red-700"
                    disabled={busy}
                    onClick={() => void handleDelete(link)}
                    aria-label={"Deactivate " + link.title}
                    data-testid={"pl-deactivate-" + link.slug}
                  >
                    <Trash2 className="h-3.5 w-3.5" aria-hidden />
                    Deactivate
                  </button>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

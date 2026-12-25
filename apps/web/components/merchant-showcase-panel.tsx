"use client";

import { CheckCircle2, Circle, ExternalLink } from "lucide-react";
import Link from "next/link";
import { useCallback, useEffect, useState, type FormEvent, type ReactNode } from "react";
import { ApiError, errorMessage } from "@/lib/api-client";
import {
  MERCHANT_CATEGORIES,
  MERCHANT_CHANNELS,
  SHOWCASE_DESCRIPTION_MAX,
  merchantInitials,
  normalizeShowcaseSelf,
  safeHttpsUrl,
  showcaseStatusBadge,
  validateShowcaseForm,
  type ModerationItem,
  type ShowcaseFormErrors,
  type ShowcaseFormInput,
  type ShowcaseSelfPayload,
} from "@/lib/merchants-showcase";

const EMPTY_FORM: ShowcaseFormInput = {
  opted_in: false,
  business_name: "",
  channel_type: "",
  website_url: "",
  category: "",
  short_description: "",
  city: "",
  country: "",
  logo_url: "",
  pay_link_slug: "",
};

function formFromPayload(data: ShowcaseSelfPayload): ShowcaseFormInput {
  const p = data.profile;
  if (!p) return { ...EMPTY_FORM };
  return {
    opted_in: p.opted_in,
    business_name: p.business_name,
    channel_type: p.channel_type,
    website_url: p.website_url,
    category: p.category,
    short_description: p.short_description,
    city: p.city ?? "",
    country: p.country ?? "",
    logo_url: p.logo_url ?? "",
    pay_link_slug: p.pay_link_slug ?? "",
  };
}

const TONE_CLASS: Record<string, string> = {
  neutral: "border-zinc-700 bg-zinc-900/70 text-zinc-300",
  pending: "border-amber-800 bg-amber-950/50 text-amber-300",
  live: "border-kas-800 bg-kas-950/60 text-kas-300",
  changes: "border-red-900/70 bg-red-950/40 text-red-300",
};

function LogoPreview({ logoUrl, name }: { logoUrl: string; name: string }) {
  const safe = safeHttpsUrl(logoUrl);
  const [failed, setFailed] = useState(false);
  useEffect(() => setFailed(false), [safe]);
  if (safe && !failed) {
    return (
      // eslint-disable-next-line @next/next/no-img-element
      <img
        src={safe}
        alt="Logo preview"
        width={56}
        height={56}
        referrerPolicy="no-referrer"
        onError={() => setFailed(true)}
        className="h-14 w-14 flex-none rounded-xl border border-[#72b9a8]/20 bg-zinc-950 object-cover"
        data-showcase-preview="image"
      />
    );
  }
  return (
    <div
      aria-hidden
      className="flex h-14 w-14 flex-none items-center justify-center rounded-xl border border-[#72b9a8]/30 bg-kas-950/70 text-lg font-semibold text-kas-200"
      data-showcase-preview="monogram"
    >
      {merchantInitials(name)}
    </div>
  );
}

function ChecklistItem({ done, label, children }: { done: boolean; label: string; children?: ReactNode }) {
  return (
    <li className="flex min-w-0 items-start gap-2" data-showcase-eligibility-item={done ? "done" : "todo"}>
      {done ? <CheckCircle2 className="mt-0.5 h-4 w-4 flex-none text-kas-400" aria-hidden /> : <Circle className="mt-0.5 h-4 w-4 flex-none text-zinc-600" aria-hidden />}
      <div className="min-w-0 text-sm">
        <span className={done ? "text-zinc-200" : "text-zinc-300"}>{label}</span>
        <span className="sr-only">{done ? " (complete)" : " (not complete)"}</span>
        {!done && children ? <div className="mt-0.5 text-xs text-zinc-500">{children}</div> : null}
      </div>
    </li>
  );
}

export function MerchantShowcasePanel({ reloadKey = 0, onUnauthorized }: { reloadKey?: number; onUnauthorized?: () => void }) {
  const [data, setData] = useState<ShowcaseSelfPayload | null>(null);
  const [form, setForm] = useState<ShowcaseFormInput>({ ...EMPTY_FORM });
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [unavailable, setUnavailable] = useState(false);
  const [errors, setErrors] = useState<ShowcaseFormErrors>({});
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [saved, setSaved] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const res = await fetch("/api/merchant/showcase", { credentials: "same-origin", cache: "no-store" });
      if (res.status === 401) {
        onUnauthorized?.();
        return;
      }
      const body: unknown = await res.json().catch(() => null);
      if (res.status === 503 || (res.ok && body !== null && typeof body === "object" && (body as { unavailable?: unknown }).unavailable === true)) {
        setUnavailable(true);
        setData({ profile: null, eligibility: { email_verified: false, has_active_pay_link: false, has_connected_store: false, eligible: false, reasons: [] } });
        return;
      }
      if (!res.ok) {
        const msg = body && typeof body === "object" && typeof (body as { error?: unknown }).error === "string" ? (body as { error: string }).error : "Could not load your showcase listing.";
        setLoadError(msg);
        return;
      }
      const normalized = normalizeShowcaseSelf(body);
      setUnavailable(false);
      setData(normalized);
      setForm(formFromPayload(normalized));
    } catch (e) {
      setLoadError(errorMessage(e));
    } finally {
      setLoading(false);
    }
  }, [onUnauthorized]);

  useEffect(() => {
    void load();
  }, [load, reloadKey]);

  function update<K extends keyof ShowcaseFormInput>(key: K, value: ShowcaseFormInput[K]) {
    setForm((prev) => ({ ...prev, [key]: value }));
    setSaved(null);
    setErrors((prev) => (prev[key] ? { ...prev, [key]: undefined } : prev));
  }

  async function save(event: FormEvent) {
    event.preventDefault();
    setSaveError(null);
    setSaved(null);
    const found = validateShowcaseForm(form);
    setErrors(found);
    if (Object.values(found).some(Boolean)) return;
    setSaving(true);
    try {
      const opt = (v: string) => (v.trim() ? v.trim() : null);
      const res = await fetch("/api/merchant/showcase", {
        method: "PUT",
        credentials: "same-origin",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          opted_in: form.opted_in,
          business_name: form.business_name.trim(),
          channel_type: form.channel_type,
          website_url: form.website_url.trim(),
          category: form.category,
          short_description: form.short_description.trim(),
          city: opt(form.city),
          country: opt(form.country),
          logo_url: opt(form.logo_url),
          pay_link_slug: opt(form.pay_link_slug),
        }),
      });
      if (res.status === 401) {
        onUnauthorized?.();
        return;
      }
      const body: unknown = await res.json().catch(() => null);
      if (!res.ok) {
        const msg = body && typeof body === "object" && typeof (body as { error?: unknown }).error === "string" ? (body as { error: string }).error : "Could not save your showcase listing.";
        setSaveError(msg);
        return;
      }
      const normalized = normalizeShowcaseSelf(body);
      const next = normalized.profile || !data ? normalized : { ...normalized, profile: data.profile };
      setData(next);
      if (normalized.profile) setForm(formFromPayload(normalized));
      setSaved(form.opted_in ? "Saved. Your listing is sent for review before it appears on the Merchants page." : "Saved. Your store is not listed on the Merchants page.");
    } catch (e) {
      setSaveError(e instanceof ApiError ? e.message : errorMessage(e));
    } finally {
      setSaving(false);
    }
  }

  const profile = data?.profile ?? null;
  const badge = showcaseStatusBadge(profile?.status, profile?.opted_in === true);
  const eligibility = data?.eligibility;
  const descCount = [...form.short_description].length;
  const wasApproved = profile?.status === "approved";

  return (
    <div className="min-w-0 space-y-8">
      <section id="dash-showcase" aria-labelledby="showcase-heading" className="card min-w-0 scroll-mt-32 p-5 sm:p-6 lg:scroll-mt-24" data-showcase-panel="">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0">
            <h2 id="showcase-heading" className="text-lg font-medium text-zinc-100">
              Merchants showcase
            </h2>
            <p className="mt-1 text-xs leading-relaxed text-zinc-400">
              Opt in to appear on the public{" "}
              <Link href="/merchants" className="text-kas-400 hover:underline">
                Merchants Accepting KasGate
              </Link>{" "}
              page. Listing is free, and every submission is reviewed before it goes live.
            </p>
          </div>
          {!loading && data ? (
            <span className={"badge " + (TONE_CLASS[badge.tone] ?? TONE_CLASS.neutral)} data-showcase-status={badge.label}>
              {badge.label}
            </span>
          ) : null}
        </div>

        {loading ? <p className="mt-4 text-sm text-zinc-500">Loading your showcase listing…</p> : null}
        {loadError ? (
          <p className="mt-4 text-sm text-red-300" role="alert">
            {loadError}
          </p>
        ) : null}
        {unavailable ? (
          <p className="mt-4 rounded-lg border border-zinc-800 bg-zinc-950/60 p-3 text-sm text-zinc-400" data-showcase-unavailable="">
            The merchants showcase is not available on this network yet. Check back soon.
          </p>
        ) : null}

        {!loading && data && !loadError ? (
          <>
            {profile?.status === "rejected" && profile.opted_in ? (
              <div className="mt-4 rounded-lg border border-red-900/70 bg-red-950/30 p-3 text-sm text-red-200" role="status" data-showcase-rejection="">
                <p className="font-medium">Your listing needs changes.</p>
                <p className="mt-1 text-red-200/90">{profile.rejection_reason ?? "Update your listing details and save to submit it for a new review."}</p>
              </div>
            ) : null}

            <div className="mt-5 rounded-lg border border-zinc-800/80 bg-zinc-950/50 p-4" data-showcase-eligibility="">
              <p className="text-sm font-medium text-zinc-100">Eligibility checklist</p>
              <ul className="mt-3 space-y-2">
                <ChecklistItem done={eligibility?.email_verified === true} label="Verified email">
                  Verify your email in{" "}
                  <a href="#dash-payout" className="text-kas-400 hover:underline">
                    Payout settings
                  </a>
                  .
                </ChecklistItem>
                <ChecklistItem
                  done={eligibility?.has_active_pay_link === true || eligibility?.has_connected_store === true}
                  label="Active KasGate Pay link or connected store"
                >
                  Create a{" "}
                  <a href="#dash-pay" className="text-kas-400 hover:underline">
                    Pay Link
                  </a>{" "}
                  or connect your store with{" "}
                  <Link href="/docs/woocommerce" className="text-kas-400 hover:underline">
                    WooCommerce
                  </Link>{" "}
                  or{" "}
                  <Link href="/docs/shopify" className="text-kas-400 hover:underline">
                    Shopify
                  </Link>
                  .
                </ChecklistItem>
              </ul>
              {eligibility && eligibility.reasons.length > 0 && !eligibility.eligible ? (
                <ul className="mt-3 list-disc space-y-1 pl-5 text-xs text-amber-300/90" data-showcase-eligibility-reasons="">
                  {eligibility.reasons.map((r) => (
                    <li key={r}>{r}</li>
                  ))}
                </ul>
              ) : null}
            </div>

            <form className="mt-5 min-w-0 space-y-4" onSubmit={save} noValidate data-showcase-form="">
              <label className="flex min-w-0 cursor-pointer items-start gap-3 rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
                <input
                  type="checkbox"
                  role="switch"
                  className="mt-0.5 h-5 w-5 flex-none accent-[#72b9a8]"
                  checked={form.opted_in}
                  onChange={(e) => update("opted_in", e.target.checked)}
                  data-showcase-opt-in=""
                />
                <span className="min-w-0 text-sm">
                  <span className="block font-medium text-zinc-100">List my store on the Merchants page</span>
                  <span className="block text-xs text-zinc-500">Off by default. Turn off any time to remove your listing.</span>
                </span>
              </label>

              <div className="grid min-w-0 gap-4 sm:grid-cols-2">
                <div className="min-w-0">
                  <label className="label" htmlFor="showcase-business-name">
                    Business name
                  </label>
                  <input
                    id="showcase-business-name"
                    className="input min-h-[44px]"
                    value={form.business_name}
                    maxLength={120}
                    onChange={(e) => update("business_name", e.target.value)}
                    aria-invalid={errors.business_name ? true : undefined}
                    data-showcase-field="business_name"
                  />
                  {errors.business_name ? <p className="mt-1 text-xs text-red-300">{errors.business_name}</p> : null}
                </div>
                <div className="min-w-0">
                  <label className="label" htmlFor="showcase-channel">
                    Channel type
                  </label>
                  <select
                    id="showcase-channel"
                    className="input min-h-[44px]"
                    value={form.channel_type}
                    onChange={(e) => update("channel_type", e.target.value)}
                    aria-invalid={errors.channel_type ? true : undefined}
                    data-showcase-field="channel_type"
                  >
                    <option value="">Choose a channel</option>
                    {MERCHANT_CHANNELS.map((c) => (
                      <option key={c.slug} value={c.slug}>
                        {c.label}
                      </option>
                    ))}
                  </select>
                  {errors.channel_type ? <p className="mt-1 text-xs text-red-300">{errors.channel_type}</p> : null}
                </div>
                <div className="min-w-0">
                  <label className="label" htmlFor="showcase-website">
                    Website URL (https://)
                  </label>
                  <input
                    id="showcase-website"
                    className="input min-h-[44px]"
                    type="url"
                    inputMode="url"
                    placeholder="https://yourstore.example"
                    value={form.website_url}
                    onChange={(e) => update("website_url", e.target.value)}
                    aria-invalid={errors.website_url ? true : undefined}
                    data-showcase-field="website_url"
                  />
                  {errors.website_url ? <p className="mt-1 text-xs text-red-300">{errors.website_url}</p> : null}
                </div>
                <div className="min-w-0">
                  <label className="label" htmlFor="showcase-category">
                    Category
                  </label>
                  <select
                    id="showcase-category"
                    className="input min-h-[44px]"
                    value={form.category}
                    onChange={(e) => update("category", e.target.value)}
                    aria-invalid={errors.category ? true : undefined}
                    data-showcase-field="category"
                  >
                    <option value="">Choose a category</option>
                    {MERCHANT_CATEGORIES.map((c) => (
                      <option key={c.slug} value={c.slug}>
                        {c.label}
                      </option>
                    ))}
                  </select>
                  {errors.category ? <p className="mt-1 text-xs text-red-300">{errors.category}</p> : null}
                </div>
              </div>

              <div className="min-w-0">
                <div className="flex items-baseline justify-between gap-2">
                  <label className="label" htmlFor="showcase-description">
                    Short description
                  </label>
                  <span className={"text-xs " + (descCount > SHOWCASE_DESCRIPTION_MAX ? "text-red-300" : "text-zinc-500")} data-showcase-counter="">
                    {descCount} / {SHOWCASE_DESCRIPTION_MAX}
                  </span>
                </div>
                <textarea
                  id="showcase-description"
                  className="input min-h-[88px]"
                  rows={3}
                  value={form.short_description}
                  onChange={(e) => update("short_description", e.target.value)}
                  aria-invalid={errors.short_description ? true : undefined}
                  data-showcase-field="short_description"
                />
                {errors.short_description ? <p className="mt-1 text-xs text-red-300">{errors.short_description}</p> : null}
              </div>

              <div className="grid min-w-0 gap-4 sm:grid-cols-2">
                <div className="min-w-0">
                  <label className="label" htmlFor="showcase-city">
                    City (optional)
                  </label>
                  <input id="showcase-city" className="input min-h-[44px]" value={form.city} maxLength={80} onChange={(e) => update("city", e.target.value)} data-showcase-field="city" />
                  {errors.city ? <p className="mt-1 text-xs text-red-300">{errors.city}</p> : null}
                </div>
                <div className="min-w-0">
                  <label className="label" htmlFor="showcase-country">
                    Country (optional)
                  </label>
                  <input
                    id="showcase-country"
                    className="input min-h-[44px]"
                    value={form.country}
                    maxLength={80}
                    onChange={(e) => update("country", e.target.value)}
                    data-showcase-field="country"
                  />
                  {errors.country ? <p className="mt-1 text-xs text-red-300">{errors.country}</p> : null}
                </div>
              </div>

              <div className="min-w-0">
                <label className="label" htmlFor="showcase-logo">
                  Logo URL (optional, https://)
                </label>
                <div className="flex min-w-0 items-start gap-3">
                  <LogoPreview logoUrl={form.logo_url} name={form.business_name} />
                  <div className="min-w-0 flex-1">
                    <input
                      id="showcase-logo"
                      className="input min-h-[44px]"
                      type="url"
                      inputMode="url"
                      placeholder="https://yourstore.example/logo.png"
                      value={form.logo_url}
                      onChange={(e) => update("logo_url", e.target.value)}
                      aria-invalid={errors.logo_url ? true : undefined}
                      data-showcase-field="logo_url"
                    />
                    <p className="mt-1 text-xs text-zinc-500">Without a logo, your listing shows your initials.</p>
                  </div>
                </div>
                {errors.logo_url ? <p className="mt-1 text-xs text-red-300">{errors.logo_url}</p> : null}
              </div>

              <div className="min-w-0">
                <label className="label" htmlFor="showcase-pay-slug">
                  Pay Link slug (optional)
                </label>
                <input
                  id="showcase-pay-slug"
                  className="input min-h-[44px]"
                  placeholder="my-store"
                  value={form.pay_link_slug}
                  maxLength={100}
                  onChange={(e) => update("pay_link_slug", e.target.value)}
                  aria-invalid={errors.pay_link_slug ? true : undefined}
                  data-showcase-field="pay_link_slug"
                />
                <p className="mt-1 text-xs text-zinc-500">Adds a Pay with KasGate button to your listing that opens this Pay Link.</p>
                {errors.pay_link_slug ? <p className="mt-1 text-xs text-red-300">{errors.pay_link_slug}</p> : null}
              </div>

              {wasApproved ? (
                <p className="text-xs text-zinc-500" data-showcase-review-note="">
                  Saving edits to an approved listing sends it for a quick new review.
                </p>
              ) : (
                <p className="text-xs text-zinc-500" data-showcase-review-note="">
                  Saving a listing sends it for a quick review before it appears publicly.
                </p>
              )}

              {saveError ? (
                <p className="text-sm text-red-300" role="alert" data-showcase-save-error="">
                  {saveError}
                </p>
              ) : null}
              {saved ? (
                <p className="text-sm text-kas-300" role="status" data-showcase-saved="">
                  {saved}
                </p>
              ) : null}

              <button type="submit" className="btn-primary min-h-[44px] w-full justify-center sm:w-auto" disabled={saving || unavailable} data-showcase-save="">
                {saving ? "Saving…" : "Save showcase listing"}
              </button>
            </form>
          </>
        ) : null}
      </section>

      <ShowcaseModerationQueue />
    </div>
  );
}

type QueueState = { kind: "hidden" } | { kind: "shown"; items: ModerationItem[] };

/** Admin only moderation queue. Hidden completely unless the probe reports admin access. */
export function ShowcaseModerationQueue() {
  const [state, setState] = useState<QueueState>({ kind: "hidden" });
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const probe = useCallback(async () => {
    try {
      const res = await fetch("/api/admin/merchants/showcase?status=pending", { credentials: "same-origin", cache: "no-store" });
      if (res.status !== 200) {
        setState({ kind: "hidden" });
        return;
      }
      const body = (await res.json().catch(() => null)) as { admin?: unknown; items?: unknown } | null;
      if (!body || body.admin !== true || !Array.isArray(body.items)) {
        setState({ kind: "hidden" });
        return;
      }
      setState({ kind: "shown", items: body.items as ModerationItem[] });
    } catch {
      setState({ kind: "hidden" });
    }
  }, []);

  useEffect(() => {
    void probe();
  }, [probe]);

  async function review(item: ModerationItem, decision: "approve" | "reject") {
    const reason = (reasons[item.id] ?? "").trim();
    if (decision === "reject" && !reason) {
      setNotice(null);
      setError("Add a reason before rejecting " + item.business_name + ".");
      return;
    }
    setBusy(item.id);
    setError(null);
    setNotice(null);
    try {
      const res = await fetch("/api/admin/merchants/showcase/" + encodeURIComponent(item.id) + "/review", {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(decision === "reject" ? { decision, reason } : { decision }),
      });
      if (!res.ok) {
        const body = (await res.json().catch(() => null)) as { error?: unknown } | null;
        setError(typeof body?.error === "string" ? body.error : "Could not save the review.");
        return;
      }
      setState((prev) => (prev.kind === "shown" ? { kind: "shown", items: prev.items.filter((i) => i.id !== item.id) } : prev));
      setNotice((decision === "approve" ? "Approved " : "Rejected ") + item.business_name + ".");
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(null);
    }
  }

  if (state.kind !== "shown") return null;

  return (
    <section aria-labelledby="showcase-moderation-heading" className="card min-w-0 p-5 sm:p-6" data-showcase-moderation="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="showcase-moderation-heading" className="text-lg font-medium text-zinc-100">
          Showcase moderation queue
        </h2>
        <span className="badge border-amber-800 bg-amber-950/50 text-amber-300" data-showcase-moderation-count="">
          {state.items.length} pending
        </span>
      </div>
      {notice ? (
        <p className="mt-3 text-sm text-kas-300" role="status">
          {notice}
        </p>
      ) : null}
      {error ? (
        <p className="mt-3 text-sm text-red-300" role="alert">
          {error}
        </p>
      ) : null}
      {state.items.length === 0 ? (
        <p className="mt-3 text-sm text-zinc-500">No pending showcase submissions.</p>
      ) : (
        <ul className="mt-4 space-y-3">
          {state.items.map((item) => {
            const location = [item.city, item.country].filter(Boolean).join(", ");
            return (
              <li key={item.id} className="min-w-0 rounded-lg border border-zinc-800 bg-zinc-950/50 p-4" data-showcase-moderation-item={item.id}>
                <div className="flex min-w-0 items-start gap-3">
                  <LogoPreview logoUrl={item.logo_url ?? ""} name={item.business_name} />
                  <div className="min-w-0 flex-1">
                    <p className="break-words text-sm font-medium text-zinc-100">{item.business_name}</p>
                    <div className="mt-1 flex flex-wrap gap-1.5">
                      {item.channel_label ? <span className="badge border-zinc-700 bg-zinc-900/70 text-zinc-300">{item.channel_label}</span> : null}
                      {item.category_label ? <span className="badge border-kas-800 bg-kas-950/50 text-kas-300">{item.category_label}</span> : null}
                    </div>
                    {location ? <p className="mt-1 text-xs text-zinc-500">{location}</p> : null}
                    {item.website_url ? (
                      <a
                        href={item.website_url}
                        target="_blank"
                        rel="noopener noreferrer nofollow"
                        className="mt-1 inline-flex max-w-full items-center gap-1 break-all text-xs text-kas-400 hover:underline"
                      >
                        {item.website_url}
                        <ExternalLink className="h-3 w-3 flex-none" aria-hidden />
                      </a>
                    ) : null}
                    {item.short_description ? <p className="mt-2 break-words text-xs leading-relaxed text-zinc-400">{item.short_description}</p> : null}
                  </div>
                </div>
                <div className="mt-3 flex min-w-0 flex-col gap-2 sm:flex-row sm:items-center">
                  <input
                    className="input min-h-[40px] sm:flex-1"
                    placeholder="Reason (required to reject, shown to the merchant)"
                    aria-label={"Rejection reason for " + item.business_name}
                    maxLength={300}
                    value={reasons[item.id] ?? ""}
                    onChange={(e) => setReasons((prev) => ({ ...prev, [item.id]: e.target.value }))}
                    data-showcase-moderation-reason=""
                  />
                  <div className="flex gap-2">
                    <button
                      type="button"
                      className="btn-primary min-h-[40px] flex-1 px-3 py-1.5 text-xs sm:flex-none"
                      disabled={busy === item.id}
                      onClick={() => review(item, "approve")}
                      data-showcase-approve=""
                    >
                      Approve
                    </button>
                    <button
                      type="button"
                      className="btn-danger min-h-[40px] flex-1 px-3 py-1.5 text-xs sm:flex-none"
                      disabled={busy === item.id}
                      onClick={() => review(item, "reject")}
                      data-showcase-reject=""
                    >
                      Reject
                    </button>
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

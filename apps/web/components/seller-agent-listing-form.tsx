"use client";

import { Loader2 } from "lucide-react";
import Link from "next/link";
import { useEffect, useId, useMemo, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import { merchantInitials } from "@/lib/merchants-showcase";
import { formatKas } from "@/lib/sompi";
import { usePricing } from "@/lib/use-pricing";
import {
  AGENT_CATEGORIES,
  agentCategoryLabel,
  agentPriceFloorError,
  isAgentLogo,
  AGENT_CONNECTION_LABELS,
  AGENT_CONNECTION_TYPES,
  AGENT_DESCRIPTION_MAX,
  AGENT_FRAMEWORK_MAX,
  AGENT_FRAMEWORK_SUGGESTIONS,
  AGENT_LOGO_URL_MAX,
  AGENT_NAME_MAX,
  buildAgentListingPayload,
  confirmsAgentListing,
  mapAgentListingFailure,
  validateAgentListing,
  type AgentListingDraft,
  type AgentListingFailure,
  type AgentVisibility,
} from "@/lib/seller-agent-listing";
import { CurrencyToggle, Field } from "./ui";

function AgentLogoPreview({ logoUrl, name }: { logoUrl: string; name: string }) {
  const safe = isAgentLogo(logoUrl) ? logoUrl.trim() : null;
  const [failed, setFailed] = useState(false);
  useEffect(() => setFailed(false), [safe]);
  if (safe && !failed) {
    return (
      // eslint-disable-next-line @next/next/no-img-element
      <img
        src={safe}
        alt="Agent logo preview"
        width={56}
        height={56}
        referrerPolicy="no-referrer"
        onError={() => setFailed(true)}
        className="h-14 w-14 flex-none rounded-xl border border-zinc-800 bg-zinc-950 object-cover"
        data-agent-logo="image"
      />
    );
  }
  return (
    <div
      aria-hidden
      className="flex h-14 w-14 flex-none items-center justify-center rounded-xl border border-kas-800/60 bg-kas-950/70 text-lg font-semibold text-kas-200"
      data-agent-logo="monogram"
    >
      {merchantInitials(name)}
    </div>
  );
}

export function SellerAgentListingForm({ signedIn, signedOut, payoutMissing = false, onSignedOut }: { signedIn: boolean; signedOut: boolean; payoutMissing?: boolean; onSignedOut: () => void }) {
  const uid = useId();
  const pricing = usePricing();
  const [draft, setDraft] = useState<AgentListingDraft>({
    name: "",
    framework: "",
    category: "",
    connectionType: "",
    logoUrl: "",
    description: "",
    visibility: "public",
    upstreamUrl: "",
    priceCurrency: "KAS",
    price: "",
  });
  const [touched, setTouched] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<AgentListingFailure | null>(null);
  const [saved, setSaved] = useState<{ name: string; visibility: AgentVisibility } | null>(null);

  const errors = useMemo(() => {
    const e = validateAgentListing(draft);
    if (!e.price && pricing.status === "ready") {
      const floor = agentPriceFloorError(draft, pricing.minOutput, pricing.minPrice);
      if (floor) e.price = floor;
    }
    return e;
  }, [draft, pricing]);
  const show = (key: string) => (touched ? (errors[key] ?? null) : null);
  const set = (key: keyof AgentListingDraft) => (value: string) => setDraft((d) => ({ ...d, [key]: value }));

  async function submit() {
    setTouched(true);
    if (Object.keys(errors).length > 0) return;
    if (!signedIn) {
      setFailure({ kind: "signed_out", title: "Please sign in first", message: "Sign in to publish your agent listing and return here automatically." });
      return;
    }
    if (payoutMissing) {
      setFailure(mapAgentListingFailure(409, "kaspa_payout_required", ""));
      return;
    }
    setBusy(true);
    setFailure(null);
    try {
      const result = await apiFetch<unknown>("/api/endpoints", { method: "POST", body: buildAgentListingPayload(draft) });
      if (!confirmsAgentListing(result)) {
        setFailure({
          kind: "other",
          title: "We could not confirm this agent listing",
          message: "The server did not confirm this agent listing, so it may not have been saved as an agent. Check your dashboard before trying again.",
        });
        return;
      }
      const returned = (result as { visibility?: unknown }).visibility;
      if (returned === "public" || returned === "private") {
        if (returned !== draft.visibility) {
          setFailure({ kind: "other", title: "Check the visibility of this agent", message: "The server saved this agent as " + returned + ", which differs from the visibility you chose. Check your dashboard before trying again." });
          return;
        }
      }
      setSaved({ name: draft.name.trim(), visibility: draft.visibility as AgentVisibility });
      window.scrollTo({ top: 0, behavior: "smooth" });
    } catch (e) {
      if (e instanceof ApiError) {
        if (e.status === 401) onSignedOut();
        setFailure(mapAgentListingFailure(e.status, e.code, e.message));
      } else {
        setFailure(mapAgentListingFailure(0, undefined, errorMessage(e)));
      }
    } finally {
      setBusy(false);
    }
  }

  if (saved) {
    return (
      <section className="card min-w-0 space-y-4 p-4 sm:p-6" data-agent-saved="">
        <h2 className="text-lg font-semibold text-zinc-100">Agent listing saved</h2>
        <p className="break-words text-sm text-zinc-300 [overflow-wrap:anywhere]">
          {saved.name} is saved as {saved.visibility === "public" ? "a public" : "a private"} agent listing.
        </p>
        <Link href="/dashboard" className="btn-secondary">
          Open dashboard
        </Link>
      </section>
    );
  }

  return (
    <section className="card min-w-0 space-y-5 p-4 sm:p-6" aria-labelledby={`${uid}-agent`} data-agent-form="">
      <div>
        <h2 id={`${uid}-agent`} className="text-lg font-semibold text-zinc-100">
          Your agent
        </h2>
        <p className="mt-1 text-sm text-zinc-400">Describe your agent and how other agents and developers connect to it.</p>
      </div>

      <Field label="Name" htmlFor={`${uid}-name`} error={show("name")}>
        <input id={`${uid}-name`} className="input" value={draft.name} onChange={(e) => set("name")(e.target.value)} maxLength={AGENT_NAME_MAX} placeholder="Research helper" autoComplete="off" />
      </Field>

      <div className="grid gap-5 sm:grid-cols-2">
        <Field label="Framework (optional)" htmlFor={`${uid}-fw`} error={show("framework")} hint="Type your own, or pick a suggestion.">
          <input
            id={`${uid}-fw`}
            className="input"
            list={`${uid}-fw-list`}
            value={draft.framework}
            onChange={(e) => set("framework")(e.target.value)}
            maxLength={AGENT_FRAMEWORK_MAX}
            autoComplete="off"
          />
          <datalist id={`${uid}-fw-list`}>
            {AGENT_FRAMEWORK_SUGGESTIONS.map((f) => (
              <option key={f} value={f} />
            ))}
          </datalist>
        </Field>
        <Field label="Category (optional)" htmlFor={`${uid}-cat`} error={show("category")}>
          <select id={`${uid}-cat`} className="input" value={draft.category} onChange={(e) => set("category")(e.target.value)}>
            <option value="">Choose a category</option>
            {AGENT_CATEGORIES.map((c) => (
              <option key={c} value={c}>
                {agentCategoryLabel(c)}
              </option>
            ))}
          </select>
        </Field>
      </div>

      <fieldset>
        <legend className="label">Connection type</legend>
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {AGENT_CONNECTION_TYPES.map((c) => (
            <label
              key={c}
              className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 text-sm ${
                draft.connectionType === c ? "border-kas-600 bg-kas-950/40 text-kas-200" : "border-zinc-800 bg-zinc-950 text-zinc-300"
              }`}
            >
              <input
                type="radio"
                name={`${uid}-conn`}
                value={c}
                checked={draft.connectionType === c}
                onChange={() => set("connectionType")(c)}
                className="h-4 w-4 accent-emerald-500"
              />
              {AGENT_CONNECTION_LABELS[c]}
            </label>
          ))}
        </div>
        {show("connectionType") ? (
          <p className="mt-1.5 text-xs text-red-400" role="alert">
            {errors.connectionType}
          </p>
        ) : null}
      </fieldset>

      <Field
        label="Agent URL (optional)"
        htmlFor={`${uid}-upstream`}
        error={show("upstreamUrl")}
        hint="Without an agent URL, this listing is a profile only and is not charged."
      >
        <input
          id={`${uid}-upstream`}
          className="input font-mono"
          value={draft.upstreamUrl ?? ""}
          onChange={(e) => set("upstreamUrl")(e.target.value)}
          placeholder="https://api.example.com/agent"
          inputMode="url"
          autoComplete="off"
          spellCheck={false}
        />
      </Field>

      {(draft.upstreamUrl ?? "").trim() !== "" ? (
        <div className="grid gap-5 sm:grid-cols-2">
          <div>
            <span className="label">Price currency</span>
            <CurrencyToggle
              id={`${uid}-cur`}
              value={draft.priceCurrency ?? "KAS"}
              onChange={(currency) => setDraft((d) => ({ ...d, priceCurrency: currency, price: "" }))}
            />
          </div>
          <Field
            label={draft.priceCurrency === "USD" ? "Price per call (USD, optional)" : "Price per call (KAS, optional)"}
            htmlFor={`${uid}-price`}
            error={show("price")}
            hint={"Leave empty to charge 0.6 KAS per call." + (pricing.status === "ready" && (draft.priceCurrency ?? "KAS") === "KAS" ? " Minimum " + formatKas(pricing.minPrice) + " KAS." : "")}
          >
            <input
              id={`${uid}-price`}
              className="input font-mono"
              value={draft.price ?? ""}
              onChange={(e) => set("price")(e.target.value)}
              placeholder={draft.priceCurrency === "USD" ? "0.6 KAS by default" : "0.6"}
              inputMode="decimal"
              autoComplete="off"
            />
          </Field>
        </div>
      ) : null}

      <Field label="Logo URL (optional)" htmlFor={`${uid}-logo`} error={show("logoUrl")} hint="An https:// image address.">
        <div className="flex min-w-0 items-center gap-3">
          <AgentLogoPreview logoUrl={draft.logoUrl} name={draft.name} />
          <input
            id={`${uid}-logo`}
            className="input min-w-0 flex-1 font-mono"
            value={draft.logoUrl}
            onChange={(e) => set("logoUrl")(e.target.value)}
            maxLength={AGENT_LOGO_URL_MAX}
            placeholder="https://example.com/logo.png"
            inputMode="url"
            autoComplete="off"
            spellCheck={false}
          />
        </div>
      </Field>

      <Field
        label="Description (optional)"
        htmlFor={`${uid}-desc`}
        error={show("description")}
        hint={`What does your agent do? Up to ${AGENT_DESCRIPTION_MAX} characters (${draft.description.trim().length} used).`}
      >
        <textarea
          id={`${uid}-desc`}
          className="input min-h-24"
          value={draft.description}
          onChange={(e) => set("description")(e.target.value)}
          maxLength={AGENT_DESCRIPTION_MAX}
          placeholder="Answers research questions and returns short summaries with sources."
        />
      </Field>

      <fieldset>
        <legend className="label">Visibility</legend>
        <div className="grid gap-2 sm:grid-cols-2">
          {(
            [
              ["public", "Public", "Anyone can find this agent in the directory."],
              ["private", "Private", "Only you can see this agent."],
            ] as const
          ).map(([value, label, hint]) => (
            <label
              key={value}
              className={`flex cursor-pointer items-start gap-2 rounded-lg border px-3 py-2 text-sm ${
                draft.visibility === value ? "border-kas-600 bg-kas-950/40 text-kas-200" : "border-zinc-800 bg-zinc-950 text-zinc-300"
              }`}
            >
              <input
                type="radio"
                name={`${uid}-vis`}
                value={value}
                checked={draft.visibility === value}
                onChange={() => set("visibility")(value)}
                className="mt-0.5 h-4 w-4 accent-emerald-500"
              />
              <span>
                <span className="block font-medium">{label}</span>
                <span className="block text-xs text-zinc-500">{hint}</span>
              </span>
            </label>
          ))}
        </div>
        {show("visibility") ? (
          <p className="mt-1.5 text-xs text-red-400" role="alert">
            {errors.visibility}
          </p>
        ) : null}
      </fieldset>

      {payoutMissing && failure?.kind !== "payout_required" ? (
        <div className="rounded-lg border border-amber-800/70 bg-amber-950/30 p-3 text-sm text-amber-200" data-agent-payout="">
          A Kaspa payout address is required for every agent listing.{" "}
          <Link href="/dashboard#dash-payout" className="underline">
            Add one in your dashboard
          </Link>
        </div>
      ) : null}

      {failure ? (
        <div className="rounded-lg border border-amber-800/70 bg-amber-950/30 p-4" role="alert" data-agent-failure={failure.kind}>
          <p className="text-sm font-semibold text-amber-200">{failure.title}</p>
          <p className="mt-1 break-words text-sm text-amber-100/90">{failure.message}</p>
          {failure.kind === "payout_required" ? (
            <Link href="/dashboard#dash-payout" className="btn-secondary mt-3">
              Open payout setup
            </Link>
          ) : null}
          {failure.kind === "signed_out" ? (
            <Link href="/login?next=/sell" className="btn-secondary mt-3">
              Sign in
            </Link>
          ) : null}
        </div>
      ) : null}

      <div className="flex flex-wrap items-center justify-end gap-3">
        {signedOut ? <p className="text-sm text-zinc-400">Sign in above to publish your agent listing.</p> : null}
        <button type="button" className="btn-primary" disabled={busy} onClick={() => void submit()} data-agent-submit="">
          {busy ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : null}
          Publish agent listing
        </button>
      </div>
    </section>
  );
}

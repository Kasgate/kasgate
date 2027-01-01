"use client";

import { ArrowLeft, ArrowRight, Check, ExternalLink, Loader2, Lock } from "lucide-react";
import Link from "next/link";
import { useEffect, useId, useMemo, useState } from "react";
import { ApiError, apiFetch, errorMessage } from "@/lib/api-client";
import { GATEWAY_PUBLIC_URL, IS_TESTNET } from "@/lib/config";
import { parseUsdToMicros } from "@/lib/format";
import {
  SELLER_CATEGORIES,
  checkListingUpstreamUrl,
  buildListingPayload,
  mapListingFailure,
  proxyUrlFor,
  publicGatewayOrigin,
  sanitizeSlugInput,
  suggestSlug,
  testSnippet,
  validateStepOne,
  type ListingDraft,
  type ListingFailure,
  type PriceCurrencyChoice,
} from "@/lib/seller-listing";
import { formatKas, meetsOutputFloor, parseKasToSompi } from "@/lib/sompi";
import { usePricing } from "@/lib/use-pricing";
import type { EndpointRead, MerchantRead } from "@/lib/types";
import { CopyButton } from "./copy-button";
import { SellerAgentListingForm } from "./seller-agent-listing-form";
import type { ListingTypeChoice } from "@/lib/seller-agent-listing";
import { SellerProceedsPreview } from "./seller-proceeds-preview";
import { CurrencyToggle, Field } from "./ui";

type SessionState = "checking" | "signedIn" | "signedOut";

const STEPS = ["Your API", "Price and directory", "Live result"] as const;

const NETWORK_LABEL = IS_TESTNET ? "Kaspa testnet-10" : "Kaspa mainnet";

export function SellerListingWizard({ initialSignedIn }: { initialSignedIn: boolean }) {
  const uid = useId();
  const pricing = usePricing();
  const gatewayOrigin = publicGatewayOrigin(GATEWAY_PUBLIC_URL, IS_TESTNET);

  // Visitors without a session cookie are signed out without a probe request; signed in visitors confirm with the gateway.
  const [session, setSession] = useState<SessionState>(initialSignedIn ? "checking" : "signedOut");
  const [merchant, setMerchant] = useState<MerchantRead | null>(null);
  const [step, setStep] = useState<1 | 2 | 3>(1);
  const [listingType, setListingType] = useState<ListingTypeChoice>("api");

  const [upstreamUrl, setUpstreamUrl] = useState("");
  const [name, setName] = useState("");
  const [slug, setSlug] = useState("");
  const [slugEdited, setSlugEdited] = useState(false);
  const [category, setCategory] = useState("");
  const [description, setDescription] = useState("");
  const [headerName, setHeaderName] = useState("");
  const [headerValue, setHeaderValue] = useState("");

  const [currency, setCurrency] = useState<PriceCurrencyChoice>("KAS");
  const [priceKas, setPriceKas] = useState("1");
  const [priceUsd, setPriceUsd] = useState("0.10");
  const [listed, setListed] = useState(true);

  const [touched1, setTouched1] = useState(false);
  const [touched2, setTouched2] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<ListingFailure | null>(null);
  const [created, setCreated] = useState<EndpointRead | null>(null);

  useEffect(() => {
    if (!initialSignedIn) return;
    let cancelled = false;
    apiFetch<MerchantRead>("/api/merchant")
      .then((m) => {
        if (cancelled) return;
        setMerchant(m);
        setSession("signedIn");
      })
      .catch(() => {
        if (!cancelled) setSession("signedOut");
      });
    return () => {
      cancelled = true;
    };
  }, [initialSignedIn]);

  const sompi = useMemo(() => parseKasToSompi(priceKas), [priceKas]);
  const micros = useMemo(() => parseUsdToMicros(priceUsd), [priceUsd]);

  // Step 1 checks the URL on its own; the https rule for public listings is checked in step 2, where the toggle lives.
  const stepOneErrors = useMemo(
    () => validateStepOne({ name, slug, upstreamUrl, description, category, headerName, headerValue, isPublicListed: false }),
    [name, slug, upstreamUrl, description, category, headerName, headerValue],
  );
  const publicUrlError = useMemo(() => {
    if (!listed) return null;
    const check = checkListingUpstreamUrl(upstreamUrl, true);
    return check.publicOnly ? check.error : null;
  }, [listed, upstreamUrl]);

  const priceError = useMemo(() => {
    if (currency === "USD") return micros === null || micros <= 0n ? "Enter a price in USD, for example 0.10" : null;
    if (sompi === null || sompi <= 0n) return "Enter a price in KAS, for example 1";
    if (pricing.status === "ready" && !meetsOutputFloor(sompi, pricing.minOutput)) return `Minimum price is ${formatKas(pricing.minPrice)} KAS per call`;
    return null;
  }, [currency, micros, sompi, pricing]);

  const draft: ListingDraft = {
    name,
    slug,
    upstreamUrl,
    category,
    description,
    headerName,
    headerValue,
    currency,
    priceSompi: sompi === null ? null : sompi.toString(),
    priceUsdMicros: micros === null ? null : micros.toString(),
    isPublicListed: listed,
  };

  const payoutMissing = merchant !== null && merchant.kaspa_address === null;
  const previewSlug = slug.trim() || suggestSlug(name) || "your-api";

  function changeName(value: string) {
    setName(value);
    if (!slugEdited) setSlug(suggestSlug(value));
  }

  function goStep2() {
    setTouched1(true);
    if (Object.keys(stepOneErrors).length > 0) return;
    setStep(2);
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  async function publish(asListed: boolean) {
    setTouched2(true);
    if (priceError || publicUrlError || Object.keys(stepOneErrors).length > 0) return;
    setBusy(true);
    setFailure(null);
    try {
      const result = await apiFetch<EndpointRead>("/api/endpoints", { method: "POST", body: buildListingPayload(draft, asListed) });
      setCreated(result);
      setStep(3);
      window.scrollTo({ top: 0, behavior: "smooth" });
    } catch (e) {
      if (e instanceof ApiError) {
        if (e.status === 401) setSession("signedOut");
        setFailure(mapListingFailure(e.status, e.code, e.message, asListed));
      } else {
        setFailure(mapListingFailure(0, undefined, errorMessage(e), asListed));
      }
    } finally {
      setBusy(false);
    }
  }

  function reset() {
    setCreated(null);
    setFailure(null);
    setStep(1);
    setTouched1(false);
    setTouched2(false);
    setName("");
    setSlug("");
    setSlugEdited(false);
    setUpstreamUrl("");
    setDescription("");
    setHeaderName("");
    setHeaderValue("");
  }

  const show1 = (key: string) => (touched1 ? (stepOneErrors[key] ?? null) : null);
  const priceLabel = currency === "USD" ? `$${priceUsd.trim()} USD per call` : `${priceKas.trim()} KAS per call`;

  return (
    <div className="min-w-0">
      <fieldset className="mb-6" data-sell-type="">
        <legend className="label">What are you listing?</legend>
        <div className="grid gap-2 sm:grid-cols-2">
          {(
            [
              ["api", "API", "A public HTTPS API that buyers pay per call."],
              ["agent", "Agent", "An agent built on AI that others connect to over REST, Webhook, MCP or A2A."],
            ] as const
          ).map(([value, label, hint]) => (
            <label
              key={value}
              className={`flex cursor-pointer items-start gap-3 rounded-lg border p-3 text-sm ${listingType === value ? "border-kas-600 bg-kas-950/40" : "border-zinc-800 bg-zinc-950"}`}
            >
              <input
                type="radio"
                name={`${uid}-type`}
                value={value}
                checked={listingType === value}
                onChange={() => setListingType(value)}
                className="mt-0.5 h-4 w-4 accent-emerald-500"
                data-sell-type-option={value}
              />
              <span className="min-w-0">
                <span className="block font-medium text-zinc-100">{label}</span>
                <span className="block text-xs text-zinc-500">{hint}</span>
              </span>
            </label>
          ))}
        </div>
      </fieldset>

      {listingType === "api" ? (
      <ol className="mb-6 grid grid-cols-3 gap-2" aria-label="Listing steps">
        {STEPS.map((label, i) => {
          const n = (i + 1) as 1 | 2 | 3;
          const active = step === n;
          const done = step > n;
          return (
            <li
              key={label}
              aria-current={active ? "step" : undefined}
              className={`flex min-w-0 flex-col items-center justify-center gap-1 rounded-lg border px-1.5 py-2 text-center text-xs sm:flex-row sm:gap-2 sm:px-3 sm:text-left sm:text-sm ${
                active ? "border-kas-700 bg-kas-950/40 text-kas-200" : done ? "border-zinc-700 bg-zinc-900/60 text-zinc-300" : "border-zinc-800 bg-zinc-950 text-zinc-500"
              }`}
            >
              <span className={`flex h-6 w-6 shrink-0 items-center justify-center rounded-full font-mono text-xs ${active || done ? "bg-kas-500/20 text-kas-300" : "bg-zinc-800 text-zinc-400"}`}>
                {done ? <Check className="h-3.5 w-3.5" aria-hidden /> : n}
              </span>
              <span className="min-w-0 leading-tight">{label}</span>
            </li>
          );
        })}
      </ol>
      ) : null}

      {session === "signedOut" && step !== 3 ? (
        <div className="card mb-6 flex flex-col gap-3 border-kas-800/60 bg-kas-950/20 p-4 sm:flex-row sm:items-center sm:justify-between" data-sell-signin="">
          <div className="min-w-0">
            <p className="text-sm font-medium text-zinc-100">Sign in to publish your API</p>
            <p className="mt-1 text-sm text-zinc-400">
              Use a 6 digit email code, a passkey, or your Kaspa wallet. Sign in before filling out your listing, and you will return here automatically.
            </p>
          </div>
          <div className="flex shrink-0 flex-wrap gap-2">
            <Link href="/login?next=/sell" className="btn-primary whitespace-nowrap">
              Sign in
            </Link>
            <Link href="/onboarding" className="btn-secondary whitespace-nowrap">
              Create account
            </Link>
          </div>
        </div>
      ) : null}

      {listingType === "agent" ? (
        <SellerAgentListingForm payoutMissing={payoutMissing} signedIn={session === "signedIn"} signedOut={session === "signedOut"} onSignedOut={() => setSession("signedOut")} />
      ) : null}

      {listingType === "api" && step === 1 ? (
        <section className="card min-w-0 space-y-5 p-4 sm:p-6" aria-labelledby={`${uid}-s1`}>
          <div>
            <h2 id={`${uid}-s1`} className="text-lg font-semibold text-zinc-100">
              Step 1: Your API
            </h2>
            <p className="mt-1 text-sm text-zinc-400">Tell us where your API lives and how buyers should see it.</p>
          </div>
          <Field
            label="Public API URL"
            htmlFor={`${uid}-url`}
            error={show1("upstreamUrl")}
            hint="The HTTPS address KasGate sends paid requests to, for example https://api.example.com/v1/forecast"
          >
            <input
              id={`${uid}-url`}
              className="input font-mono"
              value={upstreamUrl}
              onChange={(e) => setUpstreamUrl(e.target.value)}
              placeholder="https://api.example.com/v1"
              inputMode="url"
              autoComplete="off"
              spellCheck={false}
            />
          </Field>
          <div className="grid gap-5 sm:grid-cols-2">
            <Field label="Endpoint name" htmlFor={`${uid}-name`} error={show1("name")}>
              <input id={`${uid}-name`} className="input" value={name} onChange={(e) => changeName(e.target.value)} placeholder="Weather Forecast API" maxLength={120} autoComplete="off" />
            </Field>
            <Field label="URL slug" htmlFor={`${uid}-slug`} error={show1("slug")} hint="Auto suggested from the name. Lowercase letters, digits and hyphens.">
              <input
                id={`${uid}-slug`}
                className="input font-mono"
                value={slug}
                onChange={(e) => {
                  setSlugEdited(true);
                  setSlug(sanitizeSlugInput(e.target.value));
                }}
                placeholder="weather-forecast-api"
                maxLength={64}
                autoComplete="off"
                spellCheck={false}
              />
            </Field>
          </div>
          <p className="-mt-2 break-all font-mono text-xs text-zinc-500">
            {gatewayOrigin}/p/{previewSlug}
          </p>
          <Field label="Category" htmlFor={`${uid}-cat`} error={show1("category")} hint="Helps buyers filter the public directory">
            <select id={`${uid}-cat`} className="input" value={category} onChange={(e) => setCategory(e.target.value)}>
              <option value="">Choose a category</option>
              {SELLER_CATEGORIES.map((c) => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Plain English description" htmlFor={`${uid}-desc`} error={show1("description")} hint="What does one paid call return? Keep it short and clear.">
            <textarea
              id={`${uid}-desc`}
              className="input min-h-24"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="Returns the 7 day weather forecast for a city as JSON."
              maxLength={2000}
            />
          </Field>
          <details className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-3">
            <summary className="cursor-pointer text-sm text-zinc-300">Secret header your API checks (optional)</summary>
            <p className="mt-2 text-xs text-zinc-500">
              If your API needs its own key, add it here. It is stored encrypted and sent with each paid request to your API, so buyers never see it.
            </p>
            <div className="mt-3 grid gap-4 sm:grid-cols-2">
              <Field label="Header name" htmlFor={`${uid}-hn`} error={show1("header")}>
                <input id={`${uid}-hn`} className="input font-mono" value={headerName} onChange={(e) => setHeaderName(e.target.value)} placeholder="X-API-Key" autoComplete="off" spellCheck={false} />
              </Field>
              <Field label="Header value" htmlFor={`${uid}-hv`}>
                <input id={`${uid}-hv`} type="password" className="input font-mono" value={headerValue} onChange={(e) => setHeaderValue(e.target.value)} placeholder="secret value" autoComplete="new-password" />
              </Field>
            </div>
          </details>
          <div className="flex justify-end">
            <button type="button" className="btn-primary" onClick={goStep2}>
              Continue to price
              <ArrowRight className="h-4 w-4" aria-hidden />
            </button>
          </div>
        </section>
      ) : null}

      {listingType === "api" && step === 2 ? (
        <section className="card min-w-0 space-y-5 p-4 sm:p-6" aria-labelledby={`${uid}-s2`}>
          <div>
            <h2 id={`${uid}-s2`} className="text-lg font-semibold text-zinc-100">
              Step 2: Price and directory
            </h2>
            <p className="mt-1 text-sm text-zinc-400">Choose what one call costs and whether buyers can find you in the public directory.</p>
          </div>
          <div className="grid gap-5 sm:grid-cols-2">
            <div>
              <span className="label">Price currency</span>
              <CurrencyToggle id={`${uid}-cur`} value={currency} onChange={setCurrency} />
            </div>
            {currency === "KAS" ? (
              <Field
                label="Price per call (KAS)"
                htmlFor={`${uid}-kas`}
                error={touched2 ? priceError : null}
                hint={pricing.status === "ready" ? `Fixed KAS price. Minimum ${formatKas(pricing.minPrice)} KAS.` : "Fixed KAS price per call."}
              >
                <input id={`${uid}-kas`} className="input font-mono" value={priceKas} onChange={(e) => setPriceKas(e.target.value)} inputMode="decimal" autoComplete="off" />
              </Field>
            ) : (
              <Field label="Price per call (USD)" htmlFor={`${uid}-usd`} error={touched2 ? priceError : null} hint="Buyers pay the KAS equivalent at the rate locked when they call.">
                <input id={`${uid}-usd`} className="input font-mono" value={priceUsd} onChange={(e) => setPriceUsd(e.target.value)} inputMode="decimal" autoComplete="off" />
              </Field>
            )}
          </div>

          <SellerProceedsPreview
            currency={currency}
            price={priceKas}
            priceUsd={priceUsd}
            minOutputSompi={pricing.status === "ready" ? pricing.minOutput : undefined}
          />

          <div className="rounded-lg border border-zinc-800 bg-zinc-950/60 p-4">
            <label htmlFor={`${uid}-listed`} className="flex cursor-pointer items-start gap-3">
              <input id={`${uid}-listed`} type="checkbox" className="mt-1 h-4 w-4 accent-emerald-500" checked={listed} onChange={(e) => setListed(e.target.checked)} />
              <span className="min-w-0">
                <span className="block text-sm font-medium text-zinc-100">
                  Publish to public directory (<code className="font-mono text-xs">/v1/directory</code> and <code className="font-mono text-xs">/openapi.json</code>)
                </span>
                <span className="mt-1 block text-xs text-zinc-500">
                  On by default. Listed APIs appear on the directory page and in the machine readable feeds that agents built on AI read. You can change this later in your dashboard.
                </span>
              </span>
            </label>
          </div>

          <div className="rounded-lg border border-zinc-800 p-4" data-sell-review="">
            <h3 className="text-sm font-semibold text-zinc-100">Review</h3>
            <dl className="mt-3 grid gap-2 text-sm sm:grid-cols-[10rem_1fr]">
              <dt className="text-zinc-500">Name</dt>
              <dd className="min-w-0 break-words text-zinc-200">{name}</dd>
              <dt className="text-zinc-500">Your API</dt>
              <dd className="min-w-0 break-all font-mono text-xs text-zinc-300">{upstreamUrl}</dd>
              <dt className="text-zinc-500">Paid link</dt>
              <dd className="min-w-0 break-all font-mono text-xs text-zinc-300">
                {gatewayOrigin}/p/{previewSlug}
              </dd>
              <dt className="text-zinc-500">Category</dt>
              <dd className="text-zinc-200">{category || "None"}</dd>
              <dt className="text-zinc-500">Price</dt>
              <dd className="text-zinc-200">{priceLabel}</dd>
              <dt className="text-zinc-500">Public directory</dt>
              <dd className="text-zinc-200">{listed ? "Listed" : "Unlisted (paid link only)"}</dd>
              <dt className="text-zinc-500">Secret header</dt>
              <dd className="text-zinc-200">{headerName.trim() ? `${headerName.trim()} (stored encrypted)` : "None"}</dd>
              <dt className="text-zinc-500">Network</dt>
              <dd className="text-zinc-200">{NETWORK_LABEL}</dd>
            </dl>
          </div>

          {publicUrlError ? (
            <div className="rounded-lg border border-amber-800/70 bg-amber-950/30 p-3 text-sm text-amber-200" role="alert">
              {publicUrlError}
            </div>
          ) : null}

          {payoutMissing ? (
            <div className="rounded-lg border border-amber-800/70 bg-amber-950/30 p-3 text-sm text-amber-200">
              Your account has no Kaspa payout address yet.{" "}
              <Link href="/dashboard#dash-payout" className="underline">
                Add one in your dashboard
              </Link>{" "}
              before publishing.
            </div>
          ) : null}

          {failure ? (
            <div className="rounded-lg border border-amber-800/70 bg-amber-950/30 p-4" role="alert" data-sell-failure={failure.kind}>
              <p className="text-sm font-semibold text-amber-200">{failure.title}</p>
              <p className="mt-1 text-sm text-amber-100/90">{failure.message}</p>
              <div className="mt-3 flex flex-wrap gap-2">
                {failure.offerUnlisted ? (
                  <button type="button" className="btn-primary" disabled={busy} onClick={() => void publish(false)}>
                    {busy ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : null}
                    Create as unlisted now
                  </button>
                ) : null}
                {failure.kind === "payout_required" ? (
                  <Link href="/dashboard#dash-payout" className="btn-secondary">
                    Open payout setup
                  </Link>
                ) : null}
                {failure.kind === "signed_out" ? (
                  <Link href="/login?next=/sell" className="btn-secondary">
                    Sign in
                  </Link>
                ) : null}
                {failure.kind === "slug_taken" ? (
                  <button type="button" className="btn-secondary" onClick={() => setStep(1)}>
                    Change URL slug
                  </button>
                ) : null}
              </div>
            </div>
          ) : null}

          <div className="flex flex-wrap items-center justify-between gap-3">
            <button type="button" className="btn-secondary" onClick={() => setStep(1)} disabled={busy}>
              <ArrowLeft className="h-4 w-4" aria-hidden />
              Back
            </button>
            {session === "signedOut" ? (
              <Link href="/login?next=/sell" className="btn-primary">
                <Lock className="h-4 w-4" aria-hidden />
                Sign in to publish
              </Link>
            ) : (
              <button type="button" className="btn-primary" disabled={busy || session === "checking" || publicUrlError !== null} onClick={() => void publish(listed)}>
                {busy ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : null}
                {listed ? "Publish my API" : "Create my API"}
              </button>
            )}
          </div>
        </section>
      ) : null}

      {listingType === "api" && step === 3 && created ? (
        <section className="card min-w-0 space-y-5 p-4 sm:p-6" aria-labelledby={`${uid}-s3`} data-sell-result="">
          <div>
            <h2 id={`${uid}-s3`} className="text-lg font-semibold text-zinc-100">
              Step 3: Your paid API is live
            </h2>
            <p className="mt-1 text-sm text-zinc-400">
              {created.is_public_listed
                ? "Your API is published and listed in the public directory."
                : "Your API is published as unlisted. Anyone with the paid link can call it and pay per call."}
            </p>
          </div>
          <div>
            <span className="label">Your paid endpoint URL</span>
            <div className="flex min-w-0 items-center gap-2">
              <code className="min-w-0 flex-1 overflow-x-auto rounded border border-zinc-800 bg-zinc-950 px-2 py-1.5 font-mono text-xs text-zinc-300">
                {created.proxy_url || proxyUrlFor(gatewayOrigin, created.slug)}
              </code>
              <CopyButton value={created.proxy_url || proxyUrlFor(gatewayOrigin, created.slug)} />
            </div>
          </div>
          <div>
            <span className="label">Quick test (an unpaid call answers HTTP 402 with the payment terms)</span>
            <div className="flex min-w-0 items-center gap-2">
              <code className="min-w-0 flex-1 overflow-x-auto rounded border border-zinc-800 bg-zinc-950 px-2 py-1.5 font-mono text-xs text-zinc-300">
                {testSnippet(created.proxy_url || proxyUrlFor(gatewayOrigin, created.slug))}
              </code>
              <CopyButton value={testSnippet(created.proxy_url || proxyUrlFor(gatewayOrigin, created.slug))} label="Copy test" />
            </div>
          </div>
          <div className="flex flex-wrap gap-2">
            {created.is_public_listed ? (
              <Link href="/directory" className="btn-primary">
                View in directory
                <ExternalLink className="h-4 w-4" aria-hidden />
              </Link>
            ) : null}
            <Link href="/dashboard#dash-endpoints" className="btn-secondary">
              Manage in dashboard
            </Link>
            <Link href="/docs/mcp" className="btn-secondary">
              Connect agents
            </Link>
            <button type="button" className="btn-ghost" onClick={reset}>
              List another API
            </button>
          </div>
        </section>
      ) : null}
    </div>
  );
}

"use client";

import { BadgeCheck, ExternalLink, MapPin, Search, Store } from "lucide-react";
import Link from "next/link";
import { useMemo, useState, type ReactNode } from "react";
import { STORE_ONBOARDING_PATH } from "@/lib/store-onboarding";
import {
  MERCHANT_CATEGORIES,
  MERCHANT_CHANNELS,
  filterMerchants,
  merchantInitials,
  shouldShowFoundingMerchants,
  type PublicMerchant,
  type PublicMerchantsPayload,
} from "@/lib/merchants-showcase";

function MerchantLogo({ merchant }: { merchant: PublicMerchant }) {
  const [failed, setFailed] = useState(false);
  if (merchant.logo_url && !failed) {
    return (
      // eslint-disable-next-line @next/next/no-img-element
      <img
        src={merchant.logo_url}
        alt=""
        width={48}
        height={48}
        loading="lazy"
        referrerPolicy="no-referrer"
        onError={() => setFailed(true)}
        className="h-12 w-12 flex-none rounded-xl border border-[#72b9a8]/20 bg-zinc-950 object-cover"
        data-merchant-logo="image"
      />
    );
  }
  return (
    <div
      aria-hidden
      className="flex h-12 w-12 flex-none items-center justify-center rounded-xl border border-[#72b9a8]/30 bg-kas-950/70 text-base font-semibold text-kas-200"
      data-merchant-logo="monogram"
    >
      {merchantInitials(merchant.business_name)}
    </div>
  );
}

function MerchantCard({ merchant }: { merchant: PublicMerchant }) {
  const location = [merchant.city, merchant.country].filter(Boolean).join(", ");
  return (
    <li className="card flex min-w-0 flex-col p-5" data-merchant-card={merchant.slug || merchant.id}>
      <div className="flex min-w-0 items-start gap-3">
        <MerchantLogo merchant={merchant} />
        <div className="min-w-0 flex-1">
          <h3 className="flex min-w-0 items-center gap-1.5 text-base font-semibold text-zinc-100">
            <span className="min-w-0 break-words">{merchant.business_name}</span>
            <BadgeCheck className="h-4 w-4 flex-none text-kas-300" aria-label="Verified KasGate merchant" />
          </h3>
          {location ? (
            <p className="mt-0.5 flex items-center gap-1 text-xs text-zinc-500" data-merchant-location="">
              <MapPin className="h-3 w-3 flex-none" aria-hidden />
              <span className="min-w-0 break-words">{location}</span>
            </p>
          ) : null}
        </div>
      </div>
      <div className="mt-3 flex flex-wrap gap-1.5">
        {merchant.channel_label ? (
          <span className="badge border-zinc-700 bg-zinc-900/70 text-zinc-300" data-merchant-channel={merchant.channel_type}>
            {merchant.channel_label}
          </span>
        ) : null}
        {merchant.category_label ? (
          <span className="badge border-kas-800 bg-kas-950/50 text-kas-300" data-merchant-category={merchant.category}>
            {merchant.category_label}
          </span>
        ) : null}
      </div>
      {merchant.short_description ? <p className="mt-3 break-words text-sm leading-relaxed text-zinc-400">{merchant.short_description}</p> : null}
      {merchant.website_url || merchant.pay_link_href ? (
        <div className="mt-auto flex flex-wrap items-center gap-2 pt-4">
          {merchant.pay_link_href ? (
            <Link href={merchant.pay_link_href} className="btn-primary min-h-[40px] px-3 py-1.5 text-xs" data-merchant-pay-link="">
              Pay with KasGate
            </Link>
          ) : null}
          {merchant.website_url ? (
            <a
              href={merchant.website_url}
              target="_blank"
              rel="noopener noreferrer nofollow"
              className="btn-secondary min-h-[40px] px-3 py-1.5 text-xs"
              data-merchant-website=""
            >
              Visit website
              <ExternalLink className="h-3.5 w-3.5" aria-hidden />
              <span className="sr-only"> (opens in a new tab)</span>
            </a>
          ) : null}
        </div>
      ) : null}
    </li>
  );
}

function Pill({ active, onClick, children, attr }: { active: boolean; onClick: () => void; children: ReactNode; attr: Record<string, string> }) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      {...attr}
      className={
        "inline-flex min-h-[36px] max-w-full items-center rounded-full border px-3 py-1 text-xs font-medium transition " +
        (active ? "border-[#72b9a8]/60 bg-kas-950/70 text-kas-200" : "border-zinc-800 bg-zinc-950/60 text-zinc-400 hover:border-zinc-600 hover:text-zinc-200")
      }
    >
      {children}
    </button>
  );
}

export function FoundingMerchants({ listStoreHref = STORE_ONBOARDING_PATH }: { listStoreHref?: string }) {
  return (
    <section
      aria-labelledby="founding-merchants-heading"
      className="card relative mt-10 min-w-0 overflow-hidden border-[#72b9a8]/30 p-6 sm:p-8"
      data-founding-merchants=""
    >
      <div className="hero-glow pointer-events-none absolute inset-0" aria-hidden />
      <div className="relative min-w-0">
        <span className="badge border-kas-800 bg-kas-950/60 text-kas-300">
          <Store className="mr-1 h-3 w-3" aria-hidden />
          Founding Merchants
        </span>
        <h2 id="founding-merchants-heading" className="mt-3 text-xl font-semibold text-zinc-50 sm:text-2xl">
          Be among the first featured merchants
        </h2>
        <p className="mt-2 max-w-2xl text-sm leading-relaxed text-zinc-400">
          The showcase is opt in and free. List your store to reach buyers who want to pay with Kaspa, and join the founding group of merchants accepting KasGate.
        </p>
        <ul className="mt-5 grid min-w-0 gap-3 sm:grid-cols-3">
          {[
            ["Free discovery", "Get listed on this public page at no cost, with search and filters by category and channel."],
            ["Verified KasGate merchant badge", "Every listed store is reviewed, so buyers can see it accepts KasGate payments."],
            ["Direct non custodial Kaspa settlement", "Direct KAS settles straight to your own address, and stablecoin payouts are delivered by the instant swap partner to your destination address. KasGate never holds your funds."],
          ].map(([title, body]) => (
            <li key={title} className="min-w-0 rounded-lg border border-zinc-800/80 bg-zinc-950/50 p-4">
              <p className="text-sm font-medium text-zinc-100">{title}</p>
              <p className="mt-1 text-xs leading-relaxed text-zinc-400">{body}</p>
            </li>
          ))}
        </ul>
        <div className="mt-6 flex flex-col gap-2 sm:flex-row sm:flex-wrap">
          <Link href={listStoreHref} className="btn-primary min-h-[44px] justify-center" data-founding-list-store="">
            List your store
          </Link>
          <Link href="/pay" className="btn-secondary min-h-[44px] justify-center" data-founding-explore-pay="">
            Explore KasGate Pay
          </Link>
        </div>
      </div>
    </section>
  );
}

export function MerchantsShowcaseExplorer({ initial, listStoreHref = STORE_ONBOARDING_PATH }: { initial: PublicMerchantsPayload; listStoreHref?: string }) {
  const [query, setQuery] = useState("");
  const [category, setCategory] = useState("all");
  const [channel, setChannel] = useState("all");

  const merchants = initial.merchants;
  const approvedCount = Math.max(initial.total, merchants.length);
  const filtersActive = query.trim() !== "" || category !== "all" || channel !== "all";
  const filtered = useMemo(() => filterMerchants(merchants, query, category, channel), [merchants, query, category, channel]);
  const founding = shouldShowFoundingMerchants(approvedCount);

  function clearFilters() {
    setQuery("");
    setCategory("all");
    setChannel("all");
  }

  const categoryFacets = MERCHANT_CATEGORIES.map((c) => ({ ...c, count: initial.categories.find((f) => f.slug === c.slug)?.count ?? 0 }));
  const channelFacets = MERCHANT_CHANNELS.map((c) => ({ ...c, count: initial.channel_types.find((f) => f.slug === c.slug)?.count ?? 0 }));
  const showFilters = merchants.length > 0 || filtersActive;

  return (
    <div className="min-w-0" data-merchants-explorer="">
      {showFilters ? (
        <div className="mb-6 min-w-0 space-y-3" data-merchants-filters="">
          <div className="relative min-w-0">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-zinc-500" aria-hidden />
            <input
              className="input min-h-[44px] pl-9"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search merchants, places, categories"
              aria-label="Search merchants"
              data-merchants-search=""
            />
          </div>
          <div className="flex min-w-0 flex-wrap gap-1.5" role="group" aria-label="Filter by category" data-merchants-category-pills="">
            <Pill active={category === "all"} onClick={() => setCategory("all")} attr={{ "data-merchants-category": "all" }}>
              All categories
            </Pill>
            {categoryFacets.map((c) => (
              <Pill key={c.slug} active={category === c.slug} onClick={() => setCategory(c.slug)} attr={{ "data-merchants-category": c.slug }}>
                {c.label}
                {c.count > 0 ? <span className="ml-1 text-zinc-500">{c.count}</span> : null}
              </Pill>
            ))}
          </div>
          <div className="flex min-w-0 flex-wrap gap-1.5" role="group" aria-label="Filter by channel" data-merchants-channel-pills="">
            <Pill active={channel === "all"} onClick={() => setChannel("all")} attr={{ "data-merchants-channel": "all" }}>
              All channels
            </Pill>
            {channelFacets.map((c) => (
              <Pill key={c.slug} active={channel === c.slug} onClick={() => setChannel(c.slug)} attr={{ "data-merchants-channel": c.slug }}>
                {c.label}
                {c.count > 0 ? <span className="ml-1 text-zinc-500">{c.count}</span> : null}
              </Pill>
            ))}
          </div>
        </div>
      ) : null}

      {filtered.length > 0 ? (
        <>
          <p className="mb-3 text-xs text-zinc-500" data-merchants-count="">
            {filtersActive ? filtered.length + " of " + merchants.length : approvedCount} {approvedCount === 1 && !filtersActive ? "merchant" : "merchants"} accepting KasGate
          </p>
          <ul className="grid min-w-0 gap-4 sm:grid-cols-2 lg:grid-cols-3" data-merchants-grid="">
            {filtered.map((m) => (
              <MerchantCard key={m.id} merchant={m} />
            ))}
          </ul>
        </>
      ) : filtersActive && merchants.length > 0 ? (
        <div className="card min-w-0 p-8 text-center" data-merchants-no-match="">
          <p className="text-sm text-zinc-300">No merchants match your filters.</p>
          <button type="button" className="btn-secondary mt-4 min-h-[40px]" onClick={clearFilters} data-merchants-clear-filters="">
            Clear filters
          </button>
        </div>
      ) : null}

      {founding ? <FoundingMerchants listStoreHref={listStoreHref} /> : null}
    </div>
  );
}

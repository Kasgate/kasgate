/**
 * Opt in "Merchants Accepting KasGate" showcase: shared constants, validators and normalizers.
 *
 * Pure module (no server only imports) so the public page, the dashboard panels, the BFF routes and the unit
 * tests can share it. Every gateway response is normalized defensively: missing or null optional fields never throw.
 */

export interface MerchantOption {
  slug: string;
  label: string;
}

/** Channel types, exact slugs and labels from the showcase contract. */
export const MERCHANT_CHANNELS: readonly MerchantOption[] = [
  { slug: "online_store", label: "Online Store" },
  { slug: "shopify", label: "Shopify" },
  { slug: "woocommerce", label: "WooCommerce" },
  { slug: "brick_and_mortar", label: "Brick & Mortar" },
  { slug: "website", label: "Website" },
];

/** Categories, exact slugs and labels from the showcase contract. */
export const MERCHANT_CATEGORIES: readonly MerchantOption[] = [
  { slug: "retail", label: "Retail & Goods" },
  { slug: "food-and-drink", label: "Food & Drink" },
  { slug: "digital-goods", label: "Digital Goods" },
  { slug: "services", label: "Services" },
  { slug: "hospitality", label: "Hospitality & Travel" },
  { slug: "gaming", label: "Gaming & Media" },
  { slug: "other", label: "Other" },
];

export const SHOWCASE_DESCRIPTION_MAX = 240;
export const SHOWCASE_NAME_MAX = 120;
export const FOUNDING_MERCHANTS_THRESHOLD = 3;

/** Dashboard deep link for the showcase opt in panel. */
export const SHOWCASE_DASHBOARD_PATH = "/dashboard?tab=showcase";
/** Sign in link that returns to the showcase opt in panel after sign in. */
export const SHOWCASE_LOGIN_PATH = "/login?next=/dashboard%3Ftab%3Dshowcase";

function titleCaseSlug(slug: string): string {
  return slug
    .split(/[\s_-]+/)
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
}

function normalizeSlug(raw: unknown): string {
  return typeof raw === "string" ? raw.trim().toLowerCase() : "";
}

export function isMerchantChannel(slug: unknown): boolean {
  const s = normalizeSlug(slug);
  return MERCHANT_CHANNELS.some((c) => c.slug === s);
}

export function isMerchantCategory(slug: unknown): boolean {
  const s = normalizeSlug(slug);
  return MERCHANT_CATEGORIES.some((c) => c.slug === s);
}

/** Label for a channel type. Unknown values fall back to a readable title case. */
export function merchantChannelLabel(slug: unknown): string {
  const s = normalizeSlug(slug);
  if (!s) return "";
  return MERCHANT_CHANNELS.find((c) => c.slug === s)?.label ?? titleCaseSlug(s);
}

/** Label for a category. Unknown values fall back to a readable title case. */
export function merchantCategoryLabel(slug: unknown): string {
  const s = normalizeSlug(slug);
  if (!s) return "";
  return MERCHANT_CATEGORIES.find((c) => c.slug === s)?.label ?? titleCaseSlug(s);
}

const CONTROL_OR_SPACE = /[\s\u0000-\u001f\u007f-\u009f\u00a0\u1680\u2000-\u200f\u2028-\u202f\u205f\u3000\ufeff]/;
const HOSTNAME_RE = /^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

/**
 * Strict https URL validator for merchant website and logo URLs. Accepts only absolute https:// URLs with a valid
 * dotted hostname. Rejects http:, javascript:, data:, relative paths, credentials, whitespace and control characters.
 * Returns the original trimmed URL string when valid, otherwise null.
 */
export function safeHttpsUrl(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const raw = value.trim();
  if (!raw || raw.length > 500) return null;
  if (CONTROL_OR_SPACE.test(raw)) return null;
  if (!/^https:\/\//i.test(raw)) return null;
  if (raw.includes("\\")) return null;
  let url: URL;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  if (url.protocol !== "https:") return null;
  if (url.username || url.password) return null;
  const host = url.hostname.toLowerCase();
  if (!HOSTNAME_RE.test(host)) return null;
  return raw;
}

/** One or two uppercase initials for a monogram avatar, with a safe "M" fallback. */
export function merchantInitials(businessName: unknown): string {
  if (typeof businessName !== "string") return "M";
  const words = businessName
    .normalize("NFKC")
    .split(/[^\p{L}\p{N}]+/u)
    .filter(Boolean);
  if (words.length === 0) return "M";
  const first = [...(words[0] ?? "")];
  const letters = words.length === 1 ? first.slice(0, 2) : [first[0] ?? "", [...(words[1] ?? "")][0] ?? ""];
  const out = letters.join("").toUpperCase();
  return out || "M";
}

const PAY_LINK_SLUG_RE = /^[a-z0-9](?:[a-z0-9-]{0,98}[a-z0-9])?$/;

/** Returns /pay/<slug> for a safe Pay Link slug, otherwise null. Rejects slashes, "..", and other characters. */
export function safePayLinkHref(slug: unknown): string | null {
  if (typeof slug !== "string") return null;
  const s = slug.trim().toLowerCase();
  if (!s || s.includes("/") || s.includes("..") || s.includes("\\")) return null;
  if (!PAY_LINK_SLUG_RE.test(s)) return null;
  return "/pay/" + encodeURIComponent(s);
}

export type ShowcaseBadgeLabel = "Not listed" | "Pending review" | "Approved and live" | "Needs changes";
export type ShowcaseBadgeTone = "neutral" | "pending" | "live" | "changes";

export interface ShowcaseBadge {
  label: ShowcaseBadgeLabel;
  tone: ShowcaseBadgeTone;
}

/** Maps a profile status (and opt in flag) to one of the four merchant facing status badges. */
export function showcaseStatusBadge(status: unknown, optedIn: unknown): ShowcaseBadge {
  const s = normalizeSlug(status);
  if (optedIn !== true || !s || s === "not_listed" || s === "draft") return { label: "Not listed", tone: "neutral" };
  if (s === "pending") return { label: "Pending review", tone: "pending" };
  if (s === "approved") return { label: "Approved and live", tone: "live" };
  if (s === "rejected") return { label: "Needs changes", tone: "changes" };
  return { label: "Not listed", tone: "neutral" };
}

/** The Founding Merchants section shows whenever fewer than 3 approved merchants are listed. */
export function shouldShowFoundingMerchants(approvedCount: unknown): boolean {
  const n = typeof approvedCount === "number" && Number.isFinite(approvedCount) ? approvedCount : 0;
  return n < FOUNDING_MERCHANTS_THRESHOLD;
}

// ---- Normalization ---------------------------------------------------------------------------------------------

type Rec = Record<string, unknown>;

function rec(value: unknown): Rec | null {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Rec) : null;
}

function str(value: unknown, max = 1000): string | null {
  if (typeof value !== "string") return null;
  const s = value.trim();
  return s ? s.slice(0, max) : null;
}

function int(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return Math.max(0, Math.floor(value));
  if (typeof value === "string" && /^\d{1,9}$/.test(value.trim())) return Number(value.trim());
  return null;
}

export interface PublicMerchant {
  id: string;
  slug: string;
  business_name: string;
  channel_type: string;
  channel_label: string;
  website_url: string | null;
  category: string;
  category_label: string;
  short_description: string;
  city: string | null;
  country: string | null;
  logo_url: string | null;
  pay_link_href: string | null;
  approved_at: string | null;
}

export interface FacetCount {
  slug: string;
  label: string;
  count: number;
}

export interface PublicMerchantsPayload {
  merchants: PublicMerchant[];
  total: number;
  categories: FacetCount[];
  channel_types: FacetCount[];
}

export const EMPTY_PUBLIC_MERCHANTS: PublicMerchantsPayload = { merchants: [], total: 0, categories: [], channel_types: [] };

export function normalizePublicMerchant(value: unknown, index = 0): PublicMerchant | null {
  const m = rec(value);
  if (!m) return null;
  const name = str(m.business_name, SHOWCASE_NAME_MAX);
  if (!name) return null;
  const slug = str(m.slug, 120) ?? "";
  const channel = normalizeSlug(m.channel_type);
  const category = normalizeSlug(m.category);
  return {
    id: str(m.id, 120) ?? (slug || "merchant-" + index),
    slug,
    business_name: name,
    channel_type: channel,
    channel_label: merchantChannelLabel(channel),
    website_url: safeHttpsUrl(m.website_url),
    category,
    category_label: merchantCategoryLabel(category),
    short_description: str(m.short_description, SHOWCASE_DESCRIPTION_MAX) ?? "",
    city: str(m.city, 80),
    country: str(m.country, 80),
    logo_url: safeHttpsUrl(m.logo_url),
    pay_link_href: safePayLinkHref(m.pay_link_slug),
    approved_at: str(m.approved_at, 64),
  };
}

function normalizeFacets(value: unknown, label: (slug: unknown) => string, known: readonly MerchantOption[]): FacetCount[] {
  const counts = new Map<string, number>();
  if (Array.isArray(value)) {
    for (const item of value) {
      const f = rec(item);
      const slug = f ? normalizeSlug(f.slug) : normalizeSlug(item);
      if (!slug) continue;
      counts.set(slug, f ? (int(f.count) ?? 0) : 0);
    }
  }
  const out: FacetCount[] = [];
  for (const k of known) out.push({ slug: k.slug, label: k.label, count: counts.get(k.slug) ?? 0 });
  for (const [slug, count] of counts) {
    if (!known.some((k) => k.slug === slug)) out.push({ slug, label: label(slug), count });
  }
  return out;
}

/** Normalizes GET /v1/merchants. Anything unreadable becomes an empty, valid payload. */
export function normalizePublicMerchants(value: unknown): PublicMerchantsPayload {
  const root = rec(value);
  const list = root && Array.isArray(root.merchants) ? root.merchants : Array.isArray(value) ? value : [];
  const merchants = list.map((m, i) => normalizePublicMerchant(m, i)).filter((m): m is PublicMerchant => m !== null);
  const total = root ? int(root.total) : null;
  return {
    merchants,
    total: total ?? merchants.length,
    categories: normalizeFacets(root?.categories, merchantCategoryLabel, MERCHANT_CATEGORIES),
    channel_types: normalizeFacets(root?.channel_types, merchantChannelLabel, MERCHANT_CHANNELS),
  };
}

/** Client side search and filter over normalized merchants. */
export function filterMerchants(merchants: readonly PublicMerchant[], query: string, category: string, channel: string): PublicMerchant[] {
  const q = query.trim().toLowerCase();
  return merchants.filter((m) => {
    if (category !== "all" && m.category !== category) return false;
    if (channel !== "all" && m.channel_type !== channel) return false;
    if (!q) return true;
    return [m.business_name, m.short_description, m.city ?? "", m.country ?? "", m.category_label, m.channel_label].some((f) =>
      f.toLowerCase().includes(q),
    );
  });
}

export type ShowcaseStatus = "draft" | "pending" | "approved" | "rejected" | "not_listed" | string;

export interface ShowcaseProfile {
  id: string;
  slug: string;
  opted_in: boolean;
  status: ShowcaseStatus;
  business_name: string;
  channel_type: string;
  website_url: string;
  category: string;
  short_description: string;
  city: string | null;
  country: string | null;
  logo_url: string | null;
  pay_link_slug: string | null;
  submitted_at: string | null;
  reviewed_at: string | null;
  rejection_reason: string | null;
}

export interface ShowcaseEligibility {
  email_verified: boolean;
  has_active_pay_link: boolean;
  has_connected_store: boolean;
  eligible: boolean;
  reasons: string[];
}

export interface ShowcaseSelfPayload {
  profile: ShowcaseProfile | null;
  eligibility: ShowcaseEligibility;
}

export function normalizeShowcaseProfile(value: unknown): ShowcaseProfile | null {
  const p = rec(value);
  if (!p) return null;
  return {
    id: str(p.id, 120) ?? "",
    slug: str(p.slug, 120) ?? "",
    opted_in: p.opted_in === true,
    status: normalizeSlug(p.status) || "draft",
    business_name: str(p.business_name, SHOWCASE_NAME_MAX) ?? "",
    channel_type: normalizeSlug(p.channel_type),
    website_url: str(p.website_url, 500) ?? "",
    category: normalizeSlug(p.category),
    short_description: typeof p.short_description === "string" ? p.short_description.slice(0, SHOWCASE_DESCRIPTION_MAX) : "",
    city: str(p.city, 80),
    country: str(p.country, 80),
    logo_url: str(p.logo_url, 500),
    pay_link_slug: str(p.pay_link_slug, 100),
    submitted_at: str(p.submitted_at, 64),
    reviewed_at: str(p.reviewed_at, 64),
    rejection_reason: str(p.rejection_reason, 300),
  };
}

export function normalizeEligibility(value: unknown): ShowcaseEligibility {
  const e = rec(value) ?? {};
  const email_verified = e.email_verified === true;
  const has_active_pay_link = e.has_active_pay_link === true;
  const has_connected_store = e.has_connected_store === true;
  const eligible = typeof e.eligible === "boolean" ? e.eligible : email_verified && (has_active_pay_link || has_connected_store);
  const reasons = Array.isArray(e.reasons) ? e.reasons.map((r) => str(r, 300)).filter((r): r is string => r !== null) : [];
  return { email_verified, has_active_pay_link, has_connected_store, eligible, reasons };
}

/** Normalizes GET/PUT /api/merchant/showcase. Accepts { profile, eligibility } or a bare profile. */
export function normalizeShowcaseSelf(value: unknown): ShowcaseSelfPayload {
  const root = rec(value);
  if (!root) return { profile: null, eligibility: normalizeEligibility(null) };
  const profile = "profile" in root ? normalizeShowcaseProfile(root.profile) : "business_name" in root ? normalizeShowcaseProfile(root) : null;
  return { profile, eligibility: normalizeEligibility(root.eligibility) };
}

export interface ModerationItem {
  id: string;
  business_name: string;
  channel_label: string;
  category_label: string;
  website_url: string | null;
  short_description: string;
  city: string | null;
  country: string | null;
  logo_url: string | null;
  submitted_at: string | null;
  status: string;
}

export function normalizeModerationItem(value: unknown): ModerationItem | null {
  const p = rec(value);
  if (!p) return null;
  const id = str(p.id, 120) ?? str(p.profile_id, 120);
  if (!id) return null;
  return {
    id,
    business_name: str(p.business_name, SHOWCASE_NAME_MAX) ?? "Unnamed merchant",
    channel_label: merchantChannelLabel(p.channel_type),
    category_label: merchantCategoryLabel(p.category),
    website_url: safeHttpsUrl(p.website_url),
    short_description: str(p.short_description, SHOWCASE_DESCRIPTION_MAX) ?? "",
    city: str(p.city, 80),
    country: str(p.country, 80),
    logo_url: safeHttpsUrl(p.logo_url),
    submitted_at: str(p.submitted_at, 64),
    status: normalizeSlug(p.status) || "pending",
  };
}

/** Normalizes the admin queue. Accepts an array or { profiles | items | submissions | merchants | pending }. */
export function normalizeModerationQueue(value: unknown): ModerationItem[] {
  let list: unknown[] = [];
  if (Array.isArray(value)) list = value;
  else {
    const root = rec(value);
    if (root) {
      for (const key of ["profiles", "items", "submissions", "merchants", "pending", "results"]) {
        if (Array.isArray(root[key])) {
          list = root[key] as unknown[];
          break;
        }
      }
    }
  }
  return list.map(normalizeModerationItem).filter((m): m is ModerationItem => m !== null);
}

export interface ShowcaseFormInput {
  opted_in: boolean;
  business_name: string;
  channel_type: string;
  website_url: string;
  category: string;
  short_description: string;
  city: string;
  country: string;
  logo_url: string;
  pay_link_slug: string;
}

export type ShowcaseFormErrors = Partial<Record<keyof ShowcaseFormInput, string>>;

/** Client and BFF validation of the opt in form. The gateway requires the listing fields on every save, including when opting out. */
export function validateShowcaseForm(form: ShowcaseFormInput): ShowcaseFormErrors {
  const errors: ShowcaseFormErrors = {};
  const name = form.business_name.trim();
  const required = true;
  if ((required || name) && !name) errors.business_name = "Enter your business name.";
  if (name.length > SHOWCASE_NAME_MAX) errors.business_name = "Business name must be 120 characters or fewer.";
  if ((required || form.channel_type) && !isMerchantChannel(form.channel_type)) errors.channel_type = "Choose a channel type.";
  const site = form.website_url.trim();
  if ((required || site) && !site) errors.website_url = "Enter your website URL.";
  else if (site && !safeHttpsUrl(site)) errors.website_url = "Website URL must start with https:// and have a valid domain.";
  if ((required || form.category) && !isMerchantCategory(form.category)) errors.category = "Choose a category.";
  const desc = form.short_description.trim();
  if ([...desc].length < 10) errors.short_description = "Short description must be 10 to 240 characters.";
  if ([...form.short_description].length > SHOWCASE_DESCRIPTION_MAX) errors.short_description = "Short description must be 240 characters or fewer.";
  if (form.city.trim().length > 80) errors.city = "City must be 80 characters or fewer.";
  if (form.country.trim().length > 80) errors.country = "Country must be 80 characters or fewer.";
  const logo = form.logo_url.trim();
  if (logo && !safeHttpsUrl(logo)) errors.logo_url = "Logo URL must start with https:// and have a valid domain.";
  const pay = form.pay_link_slug.trim();
  if (pay && !safePayLinkHref(pay)) errors.pay_link_slug = "Pay Link slug may only use lowercase letters, numbers and hyphens.";
  return errors;
}

/** Builds the PUT body from the form, dropping empty optional fields as null. */
export function showcaseFormToBody(form: ShowcaseFormInput): Record<string, unknown> {
  const opt = (v: string) => (v.trim() ? v.trim() : null);
  return {
    opted_in: form.opted_in === true,
    business_name: form.business_name.trim(),
    channel_type: normalizeSlug(form.channel_type),
    website_url: form.website_url.trim(),
    category: normalizeSlug(form.category),
    short_description: form.short_description.trim(),
    city: opt(form.city),
    country: opt(form.country),
    logo_url: opt(form.logo_url),
    pay_link_slug: opt(form.pay_link_slug)?.toLowerCase() ?? null,
  };
}

export const PROFILE_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;
